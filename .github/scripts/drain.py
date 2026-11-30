#!/usr/bin/env python3
"""Drains every open sync issue.

Each `sync: github.com/<owner>/<repo>` issue names a package. Packages are
handled one at a time, each from the current `origin/main`:

1. Apply and push the maintainers' blocks (`taro-index-sync block`), which
   need nothing from the package's repository.
2. Ask GitHub which repository the name resolves to (its ID and name), and
   list its tags by that ID. Renaming a repository needs different
   permissions from pushing tags to it, so the tags must come from the pinned
   repository however the name resolves meanwhile.
3. Run `taro-index-sync sync` with that listing; it decides everything about
   the package's index file, fetching objects by name and checking each
   against the listing.
4. Ask GitHub again, by ID, that the repository still has that name.
5. Commit, check the commit against the base, and push.
6. Close the package's issues with the result.

A failure worth retrying leaves the issue open with a marker comment, and a
scheduled drain retries it, up to MAX_ATTEMPTS, so every issue ends closed.
Packages left when the time budget runs out are untouched and wait for the
next drain.

Issue titles and bodies are untrusted. Titles are matched against a strict
pattern, nothing else from an issue reaches a command line, and text the bot
reports back is posted inside a code block.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field

TITLE = re.compile(r"sync: (github\.com/[a-z0-9][a-z0-9-]{0,38}/[a-z0-9._-]{1,100})")
MAX_ATTEMPTS = 3
TRANSIENT_EXIT = 75
MARKER = "<!-- taro-sync-transient -->"
BOT_LOGIN = "github-actions[bot]"
# Seconds one package's sync may take, and seconds after which a drain
# starts no new package (the job's timeout is 30 minutes).
SYNC_TIMEOUT = 300
BUDGET = 18 * 60
# Seconds one GitHub API call may take.
GH_TIMEOUT = 60
# The tag listing: pages of 100 (one GraphQL point each, from the
# workflow token's 1,000 an hour) and seconds in all.
MAX_TAG_PAGES = 50
TAGS_TIME = 120
# Limits on what one comment reports.
MAX_MESSAGES = 40
MAX_MESSAGE_CHARS = 400
# The environment the sync bot runs in: no tokens.
BOT_ENVIRONMENT = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "RUNNER_TEMP")


class Transient(Exception):
    """A failure worth retrying."""


class Rejected(Exception):
    """A request that can never succeed as it stands."""


class RateLimited(Exception):
    """GitHub's API budget ran out: the bot's shortage, not the package's,
    so the drain stops without counting an attempt."""


def failed(done: subprocess.CompletedProcess[str], what: str) -> Exception:
    if re.search(r"rate limit|HTTP 429", done.stderr, re.IGNORECASE):
        return RateLimited(f"GitHub's API rate limit ran out ({what})")
    return Transient(f"GitHub did not answer {what}: {done.stderr.strip()[:200]}")


@dataclass
class Repo:
    id: int
    full_name: str
    node_id: str = ""


@dataclass
class Result:
    outcome: str  # changed, noop, rejected or transient
    messages: list[str] = field(default_factory=list)


def run(args: list[str], check: bool = True, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, text=True, capture_output=True, **kwargs)


def same_name(a: str, b: str) -> bool:
    return a.lower() == b.lower()


class GitHub:
    """The GitHub and Git operations a drain needs; tests replace it."""

    def __init__(self) -> None:
        self.repository = os.environ["GITHUB_REPOSITORY"]

    def api(self, path: str) -> list | dict:
        """A GitHub API GET, following every page of a list."""
        done = run(["gh", "api", "--paginate", "--slurp", path], check=False,
                   timeout=GH_TIMEOUT)
        if done.returncode != 0:
            raise failed(done, path)
        pages = json.loads(done.stdout)
        if pages and isinstance(pages[0], list):
            return [item for page in pages for item in page]
        return pages[0] if pages else {}

    def open_issues(self) -> list[dict]:
        issues = self.api(f"repos/{self.repository}/issues?state=open&per_page=100")
        return [issue for issue in issues if "pull_request" not in issue]

    def comments(self, number: int) -> list[dict]:
        return self.api(f"repos/{self.repository}/issues/{number}/comments?per_page=100")

    def repo(self, owner_repo: str) -> Repo | None:
        """The public repository `owner_repo` resolves to, or None."""
        return self._repo(f"repos/{owner_repo}")

    def repo_by_id(self, repo_id: int) -> Repo | None:
        return self._repo(f"repositories/{repo_id}")

    def _repo(self, path: str) -> Repo | None:
        done = run(["gh", "api", path], check=False, timeout=GH_TIMEOUT)
        if done.returncode != 0:
            if "HTTP 404" in done.stderr or "Not Found" in done.stderr:
                return None
            raise failed(done, path)
        data = json.loads(done.stdout)
        if data.get("private") or data.get("visibility", "public") != "public":
            return None
        return Repo(id=int(data["id"]), full_name=str(data["full_name"]),
                    node_id=str(data.get("node_id", "")))

    def tags(self, repo: Repo, clock=time.monotonic) -> dict[str, str | None]:
        """The repository's complete tag listing by its ID: each name maps to
        the commit it peels to, or None when it points at anything else."""
        if not repo.node_id:
            raise Transient("GitHub did not give the repository's node ID")
        deadline = clock() + TAGS_TIME
        slow = Transient(f"listing the tags took longer than {TAGS_TIME} seconds")
        tags: dict[str, str | None] = {}
        cursor = None
        seen: set[str] = set()
        for _ in range(MAX_TAG_PAGES):
            left = deadline - clock()
            if left <= 0:
                raise slow
            args = ["gh", "api", "graphql", "-f", f"query={TAGS_QUERY}",
                    "-f", f"id={repo.node_id}"]
            if cursor:
                args += ["-f", f"endCursor={cursor}"]
            try:
                done = run(args, check=False, timeout=min(GH_TIMEOUT, left))
            except subprocess.TimeoutExpired as error:
                if left > GH_TIMEOUT:
                    raise Transient(
                        f"GitHub took longer than {GH_TIMEOUT} seconds to list a page of tags"
                    ) from error
                raise slow from error
            if done.returncode != 0:
                # gh exits nonzero on GraphQL errors; the body says which.
                try:
                    errors = json.loads(done.stdout).get("errors")
                except (ValueError, AttributeError):
                    errors = None
                if rate_limited(errors):
                    raise RateLimited("GitHub's API rate limit ran out (the tag listing)")
                raise failed(done, "the tag listing")
            if clock() > deadline:
                raise slow
            cursor = tag_page(json.loads(done.stdout), repo.id, tags)
            if cursor is None:
                return tags
            if cursor in seen:
                raise Transient("GitHub's tag listing repeated a page")
            seen.add(cursor)
        raise Rejected(f"the repository has more than {MAX_TAG_PAGES * 100} tags; "
                       "delete tags that are not releases and request another sync")

    def refresh(self) -> str:
        """Resets the checkout to the current `origin/main` and returns it."""
        run(["git", "fetch", "--quiet", "origin", "main"])
        run(["git", "reset", "--quiet", "--hard", "FETCH_HEAD"])
        run(["git", "clean", "--quiet", "-fdx", "--", "github.com"])
        return run(["git", "rev-parse", "HEAD"]).stdout.strip()

    def main_moved(self, base: str) -> bool:
        """Whether `origin/main` is no longer `base`."""
        listed = run(["git", "ls-remote", "origin", "refs/heads/main"]).stdout.split()
        return not listed or listed[0] != base

    def sync(self, package: str, repo: Repo, tags: dict[str, str]) -> Result:
        return self.bot(["sync", "--index", ".", "--package", package,
                         "--repo-id", str(repo.id), "--repo-name", repo.full_name,
                         "--tags", "{scratch}/tags.json"],
                        files={"tags.json": json.dumps(tags)})

    def block(self, package: str) -> Result:
        """Applies only the maintainers' blocks, for a repository that is gone."""
        return self.bot(["block", "--index", ".", "--package", package])

    def bot(self, args: list[str], files: dict[str, str] | None = None) -> Result:
        # No tokens, and a temporary directory of its own: a killed bot
        # cannot clean up its scratch repositories, so they go with it.
        scratch = tempfile.mkdtemp(prefix="taro-index-sync-", dir=os.environ.get("RUNNER_TEMP"))
        environment = {k: v for k, v in os.environ.items() if k in BOT_ENVIRONMENT}
        environment["TMPDIR"] = scratch
        try:
            for name, text in (files or {}).items():
                with open(os.path.join(scratch, name), "w", encoding="utf-8") as file:
                    file.write(text)
            args = [arg.replace("{scratch}", scratch) for arg in args]
            done = run(["taro-index-sync", *args], check=False, timeout=SYNC_TIMEOUT,
                       env=environment)
        except subprocess.TimeoutExpired as error:
            raise Transient(f"the sync took longer than {SYNC_TIMEOUT} seconds") from error
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        if done.returncode == 0:
            report = json.loads(done.stdout)
            return Result(str(report["outcome"]), [str(m) for m in report["messages"]])
        if done.returncode == TRANSIENT_EXIT:
            raise Transient(done.stderr.strip()[:1000] or "the sync failed")
        raise Transient(f"the sync bot exited with {done.returncode}: {done.stderr.strip()[:1000]}")

    def publish(self, base: str, package: str) -> None:
        """Commits the package's index file, checks the commit against `base`
        and pushes it. Raises Transient if anything fails."""
        try:
            run(["git", "add", "--", "github.com"])
            run(["git", "-c", "user.name=taro-index-sync",
                 "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "commit", "--quiet", "-m", f"sync: {package}"])
        except subprocess.CalledProcessError as error:
            raise Transient(f"committing the index failed: {error.stderr.strip()[:500]}") from error
        check = run(["taro-index-sync", "check", "--index", ".", "--base", base], check=False)
        if check.returncode != 0:
            raise Transient("the index check failed: " + (check.stdout + check.stderr).strip()[:1000])
        push = run(["git", "push", "--quiet", "origin", "HEAD:main"], check=False)
        if push.returncode != 0:
            raise Transient("pushing the index failed: " + push.stderr.strip()[:500])

    def comment(self, number: int, body: str) -> None:
        self.write(["gh", "issue", "comment", str(number), "--repo", self.repository,
                    "--body", body], f"issue #{number}")

    def close(self, number: int, body: str, completed: bool) -> None:
        reason = "completed" if completed else "not planned"
        self.write(["gh", "issue", "close", str(number), "--repo", self.repository,
                    "--comment", body, "--reason", reason], f"issue #{number}")

    def write(self, args: list[str], what: str) -> None:
        done = run(args, check=False, timeout=GH_TIMEOUT)
        if done.returncode != 0:
            raise failed(done, what)


TAGS_QUERY = """
query($id: ID!, $endCursor: String) {
  node(id: $id) {
    ... on Repository {
      databaseId
      refs(refPrefix: "refs/tags/", first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          name
          target {
            __typename oid
            ... on Tag { target { __typename oid
              ... on Tag { target { __typename oid
                ... on Tag { target { __typename oid } } } } } }
          }
        }
      }
    }
  }
}
"""


def rate_limited(errors) -> bool:
    """Whether GraphQL `errors` include an exhausted rate limit."""
    return isinstance(errors, list) and any(
        isinstance(e, dict) and e.get("type") == "RATE_LIMITED" for e in errors)


def tag_page(page: dict, repo_id: int, tags: dict[str, str | None]) -> str | None:
    """Adds one page of the tag listing to `tags`; returns the cursor of
    the next page, if any. Anything unexpected is transient, so a
    partial listing never decides a yank."""
    errors = page.get("errors")
    if errors:
        if rate_limited(errors):
            raise RateLimited("GitHub's API rate limit ran out (the tag listing)")
        raise Transient(f"GitHub's tag listing failed: {str(errors)[:200]}")
    node = (page.get("data") or {}).get("node") or {}
    if node.get("databaseId") != repo_id:
        raise Transient("GitHub listed tags for a different repository")
    refs = node.get("refs")
    if not isinstance(refs, dict) or not isinstance(refs.get("nodes"), list):
        raise Transient("GitHub's tag listing was incomplete")
    for ref in refs["nodes"]:
        # A tag counts by name whatever it points at: a yank tag on a tree
        # still yanks, and a release tag on one is refused by the bot.
        tags[str(ref["name"])] = peel(ref.get("target"))
    # A listing that ends early would read missing yank tags as deleted,
    # so pagination must say plainly whether more follows.
    info = refs.get("pageInfo")
    if not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool):
        raise Transient("GitHub's tag listing did not say whether more pages follow")
    if not info["hasNextPage"]:
        return None
    cursor = info.get("endCursor")
    if not isinstance(cursor, str) or not cursor:
        raise Transient("GitHub's tag listing has more pages but no cursor")
    return cursor


def peel(target: dict | None) -> str | None:
    """The commit a tag target finally names, or None (a tree, a blob, or
    tags nested deeper than the query reads)."""
    while target:
        if target.get("__typename") == "Commit":
            return str(target["oid"])
        if target.get("__typename") != "Tag":
            return None
        target = target.get("target")
    return None


def body(headline: str, messages: list[str]) -> str:
    """A comment: the headline, then the bot's messages, which quote tags and
    manifests, as plain text in a code block."""
    shown = [message[:MAX_MESSAGE_CHARS] + ("..." if len(message) > MAX_MESSAGE_CHARS else "")
             for message in messages[:MAX_MESSAGES]]
    if len(messages) > MAX_MESSAGES:
        shown.append(f"... and {len(messages) - MAX_MESSAGES} more")
    if not shown:
        return headline
    text = "\n".join(f"- {message}" for message in shown)
    longest = max((len(ticks) for ticks in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{headline}\n\n{fence}text\n{text}\n{fence}"


def attempts(github: GitHub, number: int) -> int:
    """Transient attempts the bot has recorded on an issue. Only the bot's own
    comments count, so nobody else can exhaust or reset them."""
    return sum(
        1 for comment in github.comments(number)
        if MARKER in (comment.get("body") or "")
        and (comment.get("user") or {}).get("login") == BOT_LOGIN
    )


def requests(github: GitHub, errors: list[str]) -> dict[str, list[int]]:
    """Open sync requests by package, oldest first. Malformed ones are closed."""
    found: dict[str, list[int]] = {}
    # Requests nothing has commented on yet (never attempted) go first, so
    # slow retries cannot hold up new requests.
    order = lambda issue: (issue.get("comments", 0) > 0, issue["number"])  # noqa: E731
    for issue in sorted(github.open_issues(), key=order):
        title = (issue.get("title") or "").strip()
        if not title.lower().startswith("sync:"):
            continue  # not a sync request; left for people
        match = TITLE.fullmatch(title)
        repo_name = match[1].rsplit("/", 1)[1] if match else ""
        if not match or repo_name in (".", "..") or repo_name.endswith(".git"):
            try:
                github.close(
                    issue["number"],
                    "The title must be `sync: github.com/<owner>/<repo>`, in lowercase.",
                    completed=False,
                )
            except RateLimited:
                raise
            except Exception as error:  # noqa: BLE001 - keep draining
                errors.append(f"#{issue['number']}: {error}")
            continue
        found.setdefault(match[1], []).append(issue["number"])
    return found


def sync_one(github: GitHub, package: str) -> Result:
    """Syncs and publishes one package. Anything unexpected is transient."""
    try:
        for _ in range(3):
            result, base = sync_at(github, package)
            # A result that changed nothing was decided against `base`; if
            # main moved meanwhile (say, a maintainer repair), decide again.
            if result.outcome == "changed" or not github.main_moved(base):
                return result
        raise Transient("the index kept changing during the sync")
    except RateLimited:
        raise
    except Transient as error:
        return Result("transient", [str(error)])
    except Exception as error:  # noqa: BLE001 - one package never stops the drain
        return Result("transient", [f"unexpected error: {type(error).__name__}: {error}"])


def sync_at(github: GitHub, package: str) -> tuple[Result, str]:
    """One attempt from a fresh `origin/main`: the result and its base."""
    base = github.refresh()
    # Maintainer blocks first: they need nothing upstream, so no failure
    # there can hold up a takedown.
    blocks = github.block(package)
    if blocks.outcome == "rejected":
        return blocks, base
    blocked: list[str] = []
    if blocks.outcome == "changed":
        github.publish(base, package)
        blocked = blocks.messages
        base = github.refresh()

    def with_blocks(result: Result) -> Result:
        if not blocked:
            return result
        # The takedown was published whatever happens to the request itself.
        outcome = "changed" if result.outcome == "noop" else result.outcome
        return Result(outcome, [*blocked, *result.messages])

    owner_repo = package.removeprefix("github.com/")
    repo = github.repo(owner_repo)
    if repo is None:
        return with_blocks(Result(
            "rejected", [f"github.com/{owner_repo} is not a public repository"])), base
    try:
        tags = github.tags(repo)
    except Rejected as error:
        return with_blocks(Result("rejected", [str(error)])), base
    result = github.sync(package, repo, tags)
    if result.outcome != "changed":
        return with_blocks(result), base
    now = github.repo_by_id(repo.id)
    if now is None or not same_name(now.full_name, repo.full_name):
        raise Transient("the repository was renamed, replaced or made private during the sync")
    github.publish(base, package)
    return with_blocks(result), base


def resolve(github: GitHub, package: str, result: Result, number: int) -> None:
    if result.outcome == "transient":
        attempt = attempts(github, number) + 1
        if attempt >= MAX_ATTEMPTS:
            github.close(number, body(
                f"Gave up on `{package}` after {attempt} attempts:", result.messages),
                completed=False)
        else:
            github.comment(number, MARKER + "\n" + body(
                f"Could not sync `{package}` yet (attempt {attempt} of {MAX_ATTEMPTS}); "
                "a later sync retries:", result.messages))
    elif result.outcome == "changed":
        github.close(number, body(f"Synced `{package}`:", result.messages), completed=True)
    elif result.outcome == "noop":
        github.close(number, body(f"Nothing to change for `{package}`:", result.messages),
                     completed=True)
    else:
        github.close(number, body(f"Could not sync `{package}`:", result.messages),
                     completed=False)


def drain(github: GitHub, errors: list[str], clock=time.monotonic) -> dict[str, Result]:
    """Syncs requested packages until the budget runs out. Failures to comment
    on or close an issue are appended to `errors`; the next drain resolves it."""
    start = clock()
    results: dict[str, Result] = {}
    try:
        for package, numbers in requests(github, errors).items():
            if clock() - start > BUDGET:
                break  # left open, untouched, for the next drain
            result = sync_one(github, package)
            results[package] = result
            for number in numbers:
                try:
                    resolve(github, package, result, number)
                except RateLimited:
                    raise
                except Exception as error:  # noqa: BLE001 - keep draining
                    errors.append(f"#{number}: {error}")
    except RateLimited as error:
        # Nothing more is counted against any request until it recovers.
        errors.append(f"{error}; the remaining requests wait for the next drain")
    return results


def main(github: GitHub) -> None:
    errors: list[str] = []
    try:
        drain(github, errors)
    except Exception as error:  # noqa: BLE001 - listing the issues failed
        errors.append(f"draining failed: {error}")
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main(GitHub())
