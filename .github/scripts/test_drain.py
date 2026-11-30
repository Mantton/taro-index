"""Tests for drain.py with a fake GitHub. Run: python3 -m unittest discover -s .github/scripts"""

import unittest

import drain
from drain import MARKER, RateLimited, Rejected, Repo, Result, Transient


class FakeGitHub(drain.GitHub):
    def __init__(self, issues, repos=None, results=None, publish_errors=None, comments=None,
                 renamed=(), blocks=None, moves=0, listings=None):
        self.issues = issues
        self.repos = repos or {}
        self.results = results or {}
        self.publish_errors = publish_errors or {}
        self.issue_comments = comments or {}
        self.renamed = set(renamed)
        self.names = {}
        self.synced = []
        self.published = []
        self.comments_posted = []
        self.closed = []
        self.refreshes = 0
        self.blocks = blocks or {}
        self.moves = moves
        self.listings = listings or {}

    def open_issues(self):
        return self.issues

    def comments(self, number):
        return self.issue_comments.get(number, [])

    def repo(self, owner_repo):
        if owner_repo in self.repos:
            return self.repos[owner_repo]
        repo_id = 1000 + len(self.names)
        self.names[repo_id] = owner_repo
        return Repo(repo_id, owner_repo)

    def repo_by_id(self, repo_id):
        name = self.names[repo_id]
        return Repo(repo_id, "someone/else" if name in self.renamed else name)

    def main_moved(self, base):
        if self.moves:
            self.moves -= 1
            return True
        return False

    def block(self, package):
        return self.blocks.get(package, Result("noop", ["no maintainer blocks to apply"]))

    def refresh(self):
        self.refreshes += 1
        return f"base{self.refreshes}"

    def tags(self, repo):
        listed = self.listings.get(repo.full_name, {"v1.0.0": "1" * 40})
        if isinstance(listed, Exception):
            raise listed
        return listed

    def sync(self, package, repo, tags):
        self.synced.append(package)
        result = self.results.get(package, Result("noop", ["the index is up to date"]))
        if isinstance(result, Exception):
            raise result
        return result

    def publish(self, base, package):
        error = self.publish_errors.get(package)
        if error:
            raise Transient(error)
        self.published.append((base, package))

    def comment(self, number, body):
        self.comments_posted.append((number, body))

    def close(self, number, body, completed):
        self.closed.append((number, body, completed))


def issue(number, title, comments=0):
    return {"number": number, "title": title, "comments": comments}


def marker(login="github-actions[bot]"):
    return {"body": MARKER + "\nretrying", "user": {"login": login}}


def run(github, clock=None):
    errors = []
    if clock:
        drain.drain(github, errors, clock=clock)
    else:
        drain.drain(github, errors)
    return errors


class DrainTests(unittest.TestCase):
    def test_other_issues_are_left_alone(self):
        github = FakeGitHub([issue(1, "Question about the index"), issue(2, "Sync is slow")])
        run(github)
        self.assertEqual(github.closed, [])
        self.assertEqual(github.comments_posted, [])

    def test_malformed_sync_titles_are_rejected(self):
        github = FakeGitHub([
            issue(1, "sync: github.com/Acme/http"),
            issue(2, "sync: github.com/acme/http; rm -rf /"),
            issue(3, "sync: gitlab.com/acme/http"),
            issue(4, "sync: github.com/acme/.."),
            issue(5, "sync: github.com/acme/http.git"),
        ])
        run(github)
        self.assertEqual([number for number, _, completed in github.closed if not completed],
                         [1, 2, 3, 4, 5])
        self.assertEqual(github.synced, [])

    def test_each_package_is_published_from_a_fresh_base_and_closed(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/http"), issue(2, "sync: github.com/acme/io"),
             issue(3, "sync: github.com/acme/http")],
            results={
                "github.com/acme/http": Result("changed", ["added 1.0.0 (`v1.0.0`)"]),
                "github.com/acme/io": Result("changed", ["added 0.3.0 (`v0.3.0`)"]),
            },
        )
        run(github)
        self.assertEqual(github.published,
                         [("base1", "github.com/acme/http"), ("base2", "github.com/acme/io")])
        self.assertEqual(sorted(number for number, _, completed in github.closed if completed),
                         [1, 2, 3])

    def test_private_or_missing_repositories_are_rejected(self):
        github = FakeGitHub([issue(1, "sync: github.com/acme/secret")], repos={"acme/secret": None})
        run(github)
        [(number, body, completed)] = github.closed
        self.assertFalse(completed)
        self.assertIn("is not a public repository", body)

    def test_blocks_are_pushed_before_anything_upstream(self):
        blocked = {"github.com/acme/gone": Result("changed", ["yanked 1.0.0: blocked"])}
        gone = FakeGitHub([issue(1, "sync: github.com/acme/gone")], repos={"acme/gone": None},
                          blocks=blocked)
        run(gone)
        self.assertEqual(gone.published, [("base1", "github.com/acme/gone")])
        [(_, body, completed)] = gone.closed
        self.assertFalse(completed)
        self.assertIn("is not a public repository", body)
        self.assertIn("yanked 1.0.0", body)

        # An upstream failure afterwards still leaves the takedown pushed.
        failing = FakeGitHub([issue(1, "sync: github.com/acme/gone")], blocks=blocked,
                             results={"github.com/acme/gone": Transient("network down")})
        run(failing)
        self.assertEqual(failing.published, [("base1", "github.com/acme/gone")])
        self.assertIn("network down", failing.comments_posted[0][1])

    def test_block_list_faults_are_reported(self):
        github = FakeGitHub([issue(1, "sync: github.com/acme/gone")], repos={"acme/gone": None},
                            blocks={"github.com/acme/gone": Result(
                                "rejected", ["blocked.txt:2: bad; a maintainer must repair"])})
        run(github)
        [(_, body, completed)] = github.closed
        self.assertFalse(completed)
        self.assertIn("blocked.txt:2", body)

    def test_tags_are_peeled_to_commits(self):
        commit = {"__typename": "Commit", "oid": "c" * 40}
        self.assertEqual(drain.peel(commit), "c" * 40)
        self.assertEqual(drain.peel({"__typename": "Tag", "oid": "t", "target": commit}), "c" * 40)
        self.assertIsNone(drain.peel({"__typename": "Tree", "oid": "x"}))
        self.assertIsNone(drain.peel({"__typename": "Tag", "oid": "t", "target": None}))

    def test_tag_pages_keep_every_name_and_reject_anything_partial(self):
        commit = {"__typename": "Commit", "oid": "c" * 40}
        page = {"data": {"node": {"databaseId": 7, "refs": {
            "pageInfo": {"hasNextPage": True, "endCursor": "next"},
            "nodes": [{"name": "v1.0.0", "target": commit},
                      {"name": "yank/v1.0.0", "target": {"__typename": "Tree", "oid": "t"}}]}}}}
        tags = {}
        cursor = drain.tag_page(page, 7, tags)
        self.assertEqual(cursor, "next")
        self.assertEqual(tags, {"v1.0.0": "c" * 40, "yank/v1.0.0": None})
        def page_with(info):
            return {"data": {"node": {"databaseId": 7, "refs": {"pageInfo": info, "nodes": []}}}}

        self.assertIsNone(drain.tag_page(page_with({"hasNextPage": False}), 7, {}))
        for bad in ({"data": {"node": None}}, {"errors": [{"type": "INTERNAL"}]},
                    {"data": {"node": {"databaseId": 7, "refs": None}}},
                    {"data": {"node": {"databaseId": 8, "refs": {"nodes": []}}}},
                    {"data": {"node": {"databaseId": 7, "refs": {"nodes": []}}}},
                    page_with({}), page_with({"hasNextPage": "yes"}),
                    page_with({"hasNextPage": True, "endCursor": None}),
                    page_with({"hasNextPage": True, "endCursor": ""})):
            with self.assertRaises(Transient):
                drain.tag_page(bad, 7, {})
        with self.assertRaises(RateLimited):
            drain.tag_page({"errors": [{"type": "RATE_LIMITED"}]}, 7, {})

    def test_the_tag_listing_is_complete_or_not_used(self):
        import json
        import subprocess
        from unittest import mock

        def pages(*cursors):
            replies = iter(cursors)

            def fake_run(args, check=True, **kwargs):
                cursor = next(replies)
                info = {"hasNextPage": cursor is not None, "endCursor": cursor}
                page = {"data": {"node": {"databaseId": 7, "refs": {
                    "pageInfo": info, "nodes": [{"name": f"t{cursor}", "target": None}]}}}}
                return subprocess.CompletedProcess(args, 0, json.dumps(page), "")
            return fake_run

        github = drain.GitHub.__new__(drain.GitHub)
        repo = Repo(7, "acme/a", node_id="N")
        with mock.patch.object(drain, "run", pages("a", "b", None)):
            self.assertEqual(len(github.tags(repo)), 3)
        with mock.patch.object(drain, "run", pages("a", "a")):
            with self.assertRaises(Transient):
                github.tags(repo)
        with mock.patch.object(drain, "run", pages(*[str(i) for i in range(60)])):
            with self.assertRaises(Rejected):
                github.tags(repo)
        # A structured rate limit on a failed call is still a rate limit.
        limited = json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "x"}]})
        with mock.patch.object(drain, "run", lambda args, check=True, **kwargs:
                               subprocess.CompletedProcess(args, 1, limited, "gh: exit 1")):
            with self.assertRaises(RateLimited):
                github.tags(repo)

        # A page that arrives after the deadline is not used.
        ticks = iter([0, 0, drain.TAGS_TIME + 1])
        with mock.patch.object(drain, "run", pages(None)):
            with self.assertRaises(Transient):
                github.tags(repo, clock=lambda: next(ticks))

    def test_too_many_tags_is_a_rejection(self):
        github = FakeGitHub([issue(1, "sync: github.com/acme/huge")],
                            listings={"acme/huge": Rejected("more than 5000 tags")})
        run(github)
        [(_, body, completed)] = github.closed
        self.assertFalse(completed)
        self.assertIn("more than 5000 tags", body)

    def test_rate_limits_stop_the_drain_without_counting_attempts(self):
        github = FakeGitHub([issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")],
                            listings={"acme/a": RateLimited("GitHub's API rate limit ran out")})
        errors = run(github)
        self.assertEqual(github.comments_posted, [])
        self.assertEqual(github.closed, [])
        self.assertEqual(github.synced, [])
        self.assertIn("rate limit", errors[0])

        class LimitedWrites(FakeGitHub):
            def close(self, number, body, completed):
                raise RateLimited("GitHub's API rate limit ran out (issue)")

        writes = LimitedWrites([issue(1, "sync: github.com/acme/a"),
                                issue(2, "sync: github.com/acme/b")])
        errors = run(writes)
        self.assertEqual(writes.synced, ["github.com/acme/a"])
        self.assertEqual(len(errors), 1)
        self.assertIn("rate limit", errors[0])

    def test_results_decided_against_a_stale_main_are_redone(self):
        github = FakeGitHub([issue(1, "sync: github.com/acme/a")], moves=1)
        run(github)
        self.assertEqual(github.synced, ["github.com/acme/a", "github.com/acme/a"])
        self.assertEqual(len(github.closed), 1)

        churn = FakeGitHub([issue(1, "sync: github.com/acme/a")], moves=10)
        run(churn)
        self.assertIn("kept changing", churn.comments_posted[0][1])

    def test_new_requests_go_before_retries(self):
        ticks = iter([0, 0, drain.BUDGET + 1])
        github = FakeGitHub([issue(1, "sync: github.com/acme/slow", comments=2),
                             issue(2, "sync: github.com/acme/new")])
        run(github, clock=lambda: next(ticks))
        self.assertEqual(github.synced, ["github.com/acme/new"])

    def test_renames_during_a_sync_are_not_published(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/http")],
            results={"github.com/acme/http": Result("changed", ["added 1.0.0"])},
            renamed={"acme/http"},
        )
        run(github)
        self.assertEqual(github.published, [])
        [(number, comment)] = github.comments_posted
        self.assertIn("renamed, replaced or made private", comment)

    def test_noops_and_rejections_close_with_the_reason(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")],
            results={"github.com/acme/b": Result("rejected", ["`v1.0.0` is not indexed: bad"])},
        )
        run(github)
        self.assertEqual(github.published, [])
        closed = {number: (body, completed) for number, body, completed in github.closed}
        self.assertTrue(closed[1][1])
        self.assertIn("up to date", closed[1][0])
        self.assertFalse(closed[2][1])
        self.assertIn("is not indexed: bad", closed[2][0])

    def test_transient_failures_retry_up_to_the_cap(self):
        failing = {"github.com/acme/http": Transient("network down")}
        fresh = FakeGitHub([issue(1, "sync: github.com/acme/http")], results=failing)
        run(fresh)
        self.assertEqual(fresh.closed, [])
        [(_, comment)] = fresh.comments_posted
        self.assertIn(MARKER, comment)
        self.assertIn("attempt 1 of 3", comment)

        # Only the bot's own markers count.
        retried = FakeGitHub([issue(1, "sync: github.com/acme/http")], results=failing,
                             comments={1: [marker()] + [marker("someone")] * 5})
        run(retried)
        self.assertIn("attempt 2 of 3", retried.comments_posted[0][1])

        last = FakeGitHub([issue(1, "sync: github.com/acme/http")], results=failing,
                          comments={1: [marker(), marker()]})
        run(last)
        [(_, body, completed)] = last.closed
        self.assertFalse(completed)
        self.assertIn("Gave up", body)

    def test_unexpected_errors_are_transient_for_that_package_only(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")],
            results={"github.com/acme/a": ValueError("bad JSON"),
                     "github.com/acme/b": Result("changed", ["added 1.0.0"])},
        )
        run(github)
        self.assertEqual([number for number, _ in github.comments_posted], [1])
        self.assertIn("ValueError", github.comments_posted[0][1])
        self.assertEqual(github.published, [("base2", "github.com/acme/b")])

    def test_one_failed_push_does_not_fail_other_packages(self):
        github = FakeGitHub(
            [issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")],
            results={"github.com/acme/a": Result("changed", ["added 1.0.0"]),
                     "github.com/acme/b": Result("changed", ["added 2.0.0"])},
            publish_errors={"github.com/acme/a": "the index check failed"},
        )
        run(github)
        self.assertEqual([number for number, _ in github.comments_posted], [1])
        self.assertEqual([(number, completed) for number, _, completed in github.closed],
                         [(2, True)])

    def test_the_budget_leaves_later_packages_untouched(self):
        ticks = iter([0, 0, drain.BUDGET + 1])
        github = FakeGitHub([issue(1, "sync: github.com/acme/a"),
                             issue(2, "sync: github.com/acme/b")])
        run(github, clock=lambda: next(ticks))
        self.assertEqual(github.synced, ["github.com/acme/a"])
        self.assertEqual([number for number, _, _ in github.closed], [1])

    def test_reports_are_bounded_and_rendered_as_text(self):
        messages = ["[click](https://example.com) @octocat acme/http#1 ```"] + ["x" * 5000] * 100
        text = drain.body("Could not sync:", messages)
        self.assertLess(len(text), 20_000)
        self.assertIn("... and 61 more", text)
        fence = text.split("\n")[2].removesuffix("text")
        self.assertEqual(fence, "````", "the fence is longer than any backtick run inside")
        self.assertTrue(text.endswith("\n" + fence))

    def test_one_failing_issue_does_not_stop_the_rest(self):
        class Flaky(FakeGitHub):
            def close(self, number, body, completed):
                if number == 1:
                    raise RuntimeError("GitHub is down")
                super().close(number, body, completed)

        github = Flaky([issue(1, "sync: github.com/acme/a"), issue(2, "sync: github.com/acme/b")])
        with self.assertRaises(SystemExit) as exit:
            drain.main(github)
        self.assertEqual(exit.exception.code, 1)
        self.assertEqual([number for number, _, _ in github.closed], [2])


if __name__ == "__main__":
    unittest.main()
