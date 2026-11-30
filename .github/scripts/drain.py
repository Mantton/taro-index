#!/usr/bin/env python3
"""Drains every open sync issue.

Each `sync: github.com/<owner>/<repo>` issue names a package. Packages are
handled one at a time, each from the current `origin/main`:

1. Ask GitHub which repository the name resolves to (its ID and name).
2. Run `taro-index-sync sync`, which decides everything about the package's
   index file.
3. Ask GitHub again, by ID, that the repository still has that name, so a
   name reassigned during the sync cannot be credited to the checked ID.
4. Commit, check the commit against the base, and push.
5. Close the package's issues with the result.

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
# Limits on what one comment reports.
MAX_MESSAGES = 40
MAX_MESSAGE_CHARS = 400
# The environment the sync bot runs in: no tokens.
BOT_ENVIRONMENT = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "RUNNER_TEMP")


class Transient(Exception):
    """A failure worth retrying."""


@dataclass
class Repo:
    id: int
    full_name: str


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
        done = run(["gh", "api", "--paginate", "--slurp", path], check=False)
        if done.returncode != 0:
            raise Transient(f"GitHub did not answer {path}: {done.stderr.strip()[:200]}")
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
        done = run(["gh", "api", path], check=False)
        if done.returncode != 0:
            if "HTTP 404" in done.stderr or "Not Found" in done.stderr:
                return None
            raise Transient(f"GitHub did not answer {path}")
        data = json.loads(done.stdout)
        if data.get("private") or data.get("visibility", "public") != "public":
            return None
        return Repo(id=int(data["id"]), full_name=str(data["full_name"]))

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

    def sync(self, package: str, repo: Repo) -> Result:
        return self.bot(["sync", "--index", ".", "--package", package,
                         "--repo-id", str(repo.id), "--repo-name", repo.full_name])

    def block(self, package: str) -> Result:
        """Applies only the maintainers' blocks, for a repository that is gone."""
        return self.bot(["block", "--index", ".", "--package", package])

    def bot(self, args: list[str]) -> Result:
        # No tokens, and a temporary directory of its own: a killed bot
        # cannot clean up its scratch repositories, so they go with it.
        scratch = tempfile.mkdtemp(prefix="taro-index-sync-", dir=os.environ.get("RUNNER_TEMP"))
        environment = {k: v for k, v in os.environ.items() if k in BOT_ENVIRONMENT}
        environment["TMPDIR"] = scratch
        try:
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
        run(["gh", "issue", "comment", str(number), "--repo", self.repository, "--body", body])

    def close(self, number: int, body: str, completed: bool) -> None:
        reason = "completed" if completed else "not planned"
        run(["gh", "issue", "close", str(number), "--repo", self.repository,
             "--comment", body, "--reason", reason])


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
            except Exception as error:  # noqa: BLE001 - keep draining
                errors.append(f"#{issue['number']}: {error}")
            continue
        found.setdefault(match[1], []).append(issue["number"])
    return found


def sync_one(github: GitHub, package: str) -> Result:
    """Syncs and publishes one package. Anything unexpected is transient."""
    try:
        for _ in range(3):
            base = github.refresh()
            result = sync_at(github, package, base)
            # A result that changed nothing was decided against `base`; if
            # main moved meanwhile (say, a maintainer repair), decide again.
            if result.outcome == "changed" or not github.main_moved(base):
                return result
        raise Transient("the index kept changing during the sync")
    except Transient as error:
        return Result("transient", [str(error)])
    except Exception as error:  # noqa: BLE001 - one package never stops the drain
        return Result("transient", [f"unexpected error: {type(error).__name__}: {error}"])


def sync_at(github: GitHub, package: str, base: str) -> Result:
    owner_repo = package.removeprefix("github.com/")
    repo = github.repo(owner_repo)
    if repo is None:
        reason = f"github.com/{owner_repo} is not a public repository"
        # The maintainers' blocks still apply to what is already indexed.
        blocks = github.block(package)
        if blocks.outcome == "changed":
            github.publish(base, package)
            return Result("changed", [reason, *blocks.messages])
        return Result("rejected", [reason])
    result = github.sync(package, repo)
    if result.outcome != "changed":
        return result
    now = github.repo_by_id(repo.id)
    if now is None or not same_name(now.full_name, repo.full_name):
        raise Transient("the repository was renamed, replaced or made private during the sync")
    github.publish(base, package)
    return result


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
    for package, numbers in requests(github, errors).items():
        if clock() - start > BUDGET:
            break  # left open, untouched, for the next drain
        result = sync_one(github, package)
        results[package] = result
        for number in numbers:
            try:
                resolve(github, package, result, number)
            except Exception as error:  # noqa: BLE001 - keep draining
                errors.append(f"#{number}: {error}")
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
