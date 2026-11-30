#!/usr/bin/env python3
"""Drains every open sync issue.

Each `sync: github.com/<owner>/<repo>` issue names a package. For each package
this asks GitHub which repository the name resolves to, runs
`taro-index-sync sync`, which decides everything about the package's index
file, then commits and pushes the index once, and closes each issue with its
result. A failure worth retrying leaves the issue open for the next drain, up
to MAX_ATTEMPTS, so every issue ends in a terminal state.

Issue titles and bodies are untrusted. Titles are matched against a strict
pattern and nothing else from an issue reaches a command line.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field

TITLE = re.compile(r"sync: (github\.com/([a-z0-9][a-z0-9-]{0,38}/[a-z0-9._-]{1,100}))")
MAX_ATTEMPTS = 3
TRANSIENT_EXIT = 75
MARKER = "<!-- taro-sync-transient -->"
BOT_LOGIN = "github-actions"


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


def run(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, text=True, capture_output=True)


class GitHub:
    """The GitHub and Git operations a drain needs; tests replace it."""

    def open_issues(self) -> list[dict]:
        out = run(
            ["gh", "issue", "list", "--state", "open", "--limit", "500",
             "--json", "number,title,comments"]
        ).stdout
        return json.loads(out)

    def repo(self, owner_repo: str) -> Repo | None:
        """The public repository `owner_repo` resolves to, or None."""
        done = run(["gh", "api", f"repos/{owner_repo}"], check=False)
        if done.returncode != 0:
            if "Not Found" in done.stderr or "HTTP 404" in done.stderr:
                return None
            raise Transient(f"GitHub did not answer for {owner_repo}")
        data = json.loads(done.stdout)
        if data.get("private") or data.get("visibility", "public") != "public":
            return None
        return Repo(id=int(data["id"]), full_name=str(data["full_name"]))

    def sync(self, package: str, repo: Repo) -> Result:
        done = run(
            ["taro-index-sync", "sync", "--index", ".", "--package", package,
             "--repo-id", str(repo.id), "--repo-name", repo.full_name],
            check=False,
        )
        if done.returncode == 0:
            report = json.loads(done.stdout)
            return Result(report["outcome"], list(report["messages"]))
        if done.returncode == TRANSIENT_EXIT:
            raise Transient(done.stderr.strip() or "the sync failed")
        raise Transient(f"the sync bot exited with {done.returncode}: {done.stderr.strip()}")

    def head(self) -> str:
        return run(["git", "rev-parse", "HEAD"]).stdout.strip()

    def publish(self, base: str, packages: list[str]) -> None:
        """Commits the changed index files, checks them against `base` and
        pushes. Raises Transient if anything fails, leaving the index as it was."""
        try:
            run(["git", "add", "--", "github.com"])
            run(["git", "-c", "user.name=taro-index-sync",
                 "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "commit", "-m", "sync: " + ", ".join(packages)])
            check = run(["taro-index-sync", "check", "--index", ".", "--base", base], check=False)
            if check.returncode != 0:
                raise Transient("the index check failed: " + (check.stdout + check.stderr).strip())
            push = run(["git", "push", "origin", "HEAD:main"], check=False)
            if push.returncode != 0:
                raise Transient("pushing the index failed: " + push.stderr.strip())
        except subprocess.CalledProcessError as error:
            run(["git", "reset", "--hard", base], check=False)
            raise Transient(f"committing the index failed: {error.stderr.strip()}") from error
        except Transient:
            run(["git", "reset", "--hard", base], check=False)
            raise

    def comment(self, number: int, body: str) -> None:
        run(["gh", "issue", "comment", str(number), "--body", body])

    def close(self, number: int, body: str, completed: bool) -> None:
        reason = "completed" if completed else "not planned"
        run(["gh", "issue", "close", str(number), "--comment", body, "--reason", reason])


def quiet(message: str) -> str:
    """Keeps text from tags and names from mentioning anyone."""
    return message.replace("@", "@​")


def body(headline: str, messages: list[str]) -> str:
    lines = [headline] + [f"- {quiet(message)}" for message in messages]
    return "\n".join(lines)


def attempts(issue: dict) -> int:
    return sum(
        1 for comment in issue.get("comments", [])
        if MARKER in comment.get("body", "")
        and (comment.get("author") or {}).get("login") == BOT_LOGIN
    )


def drain(github: GitHub, errors: list[str] | None = None) -> dict[str, Result]:
    """Syncs every requested package. Failures to comment on or close an
    issue are appended to `errors`; that issue is resolved by the next drain."""
    errors = [] if errors is None else errors
    requests: dict[str, list[dict]] = {}
    for issue in sorted(github.open_issues(), key=lambda issue: issue["number"]):
        title = issue["title"].strip()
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
        requests.setdefault(match[1], []).append(issue)

    base = github.head() if requests else ""
    results: dict[str, Result] = {}
    for package, issues in requests.items():
        owner_repo = package.removeprefix("github.com/")
        try:
            repo = github.repo(owner_repo)
            if repo is None:
                results[package] = Result(
                    "rejected", [f"github.com/{owner_repo} is not a public repository"])
            else:
                results[package] = github.sync(package, repo)
        except Transient as error:
            results[package] = Result("transient", [str(error)])

    changed = [package for package, result in results.items() if result.outcome == "changed"]
    if changed:
        try:
            github.publish(base, changed)
        except Transient as error:
            for package in changed:
                results[package] = Result("transient", [str(error)])

    for package, issues in requests.items():
        result = results[package]
        for issue in issues:
            try:
                resolve(github, package, result, issue)
            except Exception as error:  # noqa: BLE001 - keep draining
                errors.append(f"#{issue['number']}: {error}")
    return results


def resolve(github: GitHub, package: str, result: Result, issue: dict) -> None:
    number = issue["number"]
    if result.outcome == "transient":
        attempt = attempts(issue) + 1
        if attempt >= MAX_ATTEMPTS:
            github.close(number, body(
                f"Gave up on `{package}` after {attempt} attempts:", result.messages),
                completed=False)
        else:
            github.comment(number, MARKER + "\n" + body(
                f"Could not sync `{package}` yet (attempt {attempt} of {MAX_ATTEMPTS}); "
                "the next sync retries:", result.messages))
    elif result.outcome == "changed":
        github.close(number, body(f"Synced `{package}`:", result.messages), completed=True)
    elif result.outcome == "noop":
        github.close(number, body(f"Nothing to change for `{package}`:", result.messages),
                     completed=True)
    else:
        github.close(number, body(f"Could not sync `{package}`:", result.messages),
                     completed=False)


def main(github: GitHub) -> None:
    errors: list[str] = []
    drain(github, errors)
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main(GitHub())
