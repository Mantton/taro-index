"""Tests for drain.py with a fake GitHub. Run: python3 -m unittest discover .github/scripts"""

import unittest

import drain
from drain import MARKER, Repo, Result, Transient


class FakeGitHub(drain.GitHub):
    def __init__(self, issues, repos=None, results=None, publish_error=None):
        self.issues = issues
        self.repos = repos or {}
        self.results = results or {}
        self.publish_error = publish_error
        self.published = []
        self.comments = []
        self.closed = []

    def open_issues(self):
        return self.issues

    def repo(self, owner_repo):
        repo = self.repos.get(owner_repo, Repo(1, owner_repo))
        if isinstance(repo, Exception):
            raise repo
        return repo

    def sync(self, package, repo):
        result = self.results.get(package, Result("noop", ["the index is up to date"]))
        if isinstance(result, Exception):
            raise result
        return result

    def head(self):
        return "base"

    def publish(self, base, packages):
        if self.publish_error:
            raise Transient(self.publish_error)
        self.published.append((base, packages))

    def comment(self, number, body):
        self.comments.append((number, body))

    def close(self, number, body, completed):
        self.closed.append((number, body, completed))


def issue(number, title, comments=()):
    return {"number": number, "title": title, "comments": list(comments)}


def bot_comment(body):
    return {"body": body, "author": {"login": "github-actions"}}


class DrainTests(unittest.TestCase):
    def test_other_issues_are_left_alone(self):
        github = FakeGitHub([issue(1, "Question about the index"), issue(2, "Sync is slow")])
        drain.drain(github)
        self.assertEqual(github.closed, [])
        self.assertEqual(github.comments, [])

    def test_malformed_sync_titles_are_rejected(self):
        github = FakeGitHub([
            issue(1, "sync: github.com/Acme/http"),
            issue(2, "sync: github.com/acme/http; rm -rf /"),
            issue(3, "sync: gitlab.com/acme/http"),
            issue(4, "sync: github.com/acme/.."),
            issue(5, "sync: github.com/acme/http.git"),
        ])
        drain.drain(github)
        self.assertEqual([number for number, _, completed in github.closed if not completed],
                         [1, 2, 3, 4, 5])

    def test_changes_are_pushed_once_and_every_request_closed(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/http"), issue(2, "sync: github.com/acme/io"),
             issue(3, "sync: github.com/acme/http")],
            results={
                "github.com/acme/http": Result("changed", ["added 1.0.0 (`v1.0.0`)"]),
                "github.com/acme/io": Result("changed", ["added 0.3.0 (`v0.3.0`)"]),
            },
        )
        drain.drain(github)
        self.assertEqual(github.published, [("base", ["github.com/acme/http", "github.com/acme/io"])])
        self.assertEqual(sorted(number for number, _, completed in github.closed if completed), [1, 2, 3])

    def test_private_or_missing_repositories_are_rejected(self):
        github = FakeGitHub([issue(1, "sync: github.com/acme/secret")], repos={"acme/secret": None})
        drain.drain(github)
        [(number, body, completed)] = github.closed
        self.assertFalse(completed)
        self.assertIn("is not a public repository", body)

    def test_noops_and_rejections_close_with_the_reason(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")],
            results={"github.com/acme/b": Result("rejected", ["`v1.0.0` is not indexed: bad"])},
        )
        drain.drain(github)
        self.assertEqual(github.published, [])
        closed = {number: (body, completed) for number, body, completed in github.closed}
        self.assertTrue(closed[1][1])
        self.assertIn("up to date", closed[1][0])
        self.assertFalse(closed[2][1])
        self.assertIn("is not indexed: bad", closed[2][0])

    def test_transient_failures_retry_up_to_the_cap(self):
        failing = {"github.com/acme/http": Transient("network down")}
        fresh = FakeGitHub([issue(1, "sync: github.com/acme/http")], results=failing)
        drain.drain(fresh)
        self.assertEqual(fresh.closed, [])
        [(_, comment)] = fresh.comments
        self.assertIn(MARKER, comment)
        self.assertIn("attempt 1 of 3", comment)

        # Only the bot's own markers count.
        spoofed = [{"body": MARKER, "author": {"login": "someone"}}] * 5
        retried = FakeGitHub([issue(1, "sync: github.com/acme/http",
                                    [bot_comment(MARKER)] + spoofed)], results=failing)
        drain.drain(retried)
        self.assertIn("attempt 2 of 3", retried.comments[0][1])

        last = FakeGitHub([issue(1, "sync: github.com/acme/http",
                                 [bot_comment(MARKER), bot_comment(MARKER)])], results=failing)
        drain.drain(last)
        [(_, body, completed)] = last.closed
        self.assertFalse(completed)
        self.assertIn("Gave up", body)

    def test_failed_pushes_leave_changed_requests_open(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/http"), issue(2, "sync: github.com/acme/io")],
            results={"github.com/acme/http": Result("changed", ["added 1.0.0"])},
            publish_error="pushing the index failed: rejected",
        )
        drain.drain(github)
        self.assertEqual([number for number, _ in github.comments], [1])
        self.assertEqual([number for number, _, _ in github.closed], [2])

    def test_messages_cannot_mention_people(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/http")],
            results={"github.com/acme/http": Result("rejected", ["`@octocat` is not indexed"])},
        )
        drain.drain(github)
        self.assertNotIn("@octocat", github.closed[0][1])

    def test_one_failing_issue_does_not_stop_the_rest(self):
        class Flaky(FakeGitHub):
            def close(self, number, body, completed):
                if number == 1:
                    raise RuntimeError("GitHub is down")
                super().close(number, body, completed)

        github = Flaky([issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")])
        with self.assertRaises(SystemExit):
            drain.main(github)
        self.assertEqual([number for number, _, _ in github.closed], [2])


if __name__ == "__main__":
    unittest.main()
