"""Drive both merge gates against the same read-only GitHub fixture and CI artifact."""
import json
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_review_gate import GateCase, GateGH, OTHER, SHA, TIP, URL, stored
from test_review_policy import diff_for, git_diff_for_paths
from test_review_record import packet

from agent_factory import prs, review_ci, review_gate
from agent_factory.util import AFError

APP = "ios/App.swift"
IOS = ".github/workflows/ios-tests.yml"
CHECK = "workflow:" + IOS
RULE = {"check": CHECK, "paths": ["ios/**", "templates/states.yml"]}
WORKER = {"check": "workflow:.github/workflows/worker.yml", "paths": ["worker/**"]}
OPENED = "2026-12-18T10:00:00Z"
CREATED = "2026-12-18T10:30:00Z"
LATER = "2026-12-18T11:00:00Z"
BRANCH = "feature/fix+ui&more"
BASE = "stable/v1+ui"
REF = "repos/o/r/git/ref/heads/stable/v1%2Bui"
COMPARE = f"repos/o/r/compare/{TIP}...{SHA}"


def run(result="success", **fields):
    return {"status": "completed" if result else "in_progress", "conclusion": result, **fields}


def job(result="success"):
    return run(result, name="Tests", head_sha=SHA, check_suite={"id": 2})


def workflow(result="success", suite=2):
    return run(result, id=suite * 10, check_suite_id=suite, head_sha=SHA, event="pull_request",
               head_branch=BRANCH, head_repository={"full_name": "o/r"}, created_at=CREATED,
               path=IOS + "@refs/pull/12/merge")


class ChecksGH(GateGH):
    def __init__(self, *rules):
        super().__init__()
        self.policy = json.dumps({"required_checks": list(rules)})
        self.files = [{"filename": APP, "status": "modified"}]
        self.base = BASE
        self.tip = TIP
        self.moved = False
        self.diff = None
        self.events = []
        self.others_on_branch = []
        self.workflows = []
        self.jobs = [job()]
        self.old_jobs = []
        self.checks = [run(name="Secrets", app={"slug": "scanner"})]
        self.responses = {}
        self.tripwire = False
        self.timeouts = []

    def __call__(self, args, paginate=False, timeout=None):
        if timeout is not None:
            self.timeouts.append(timeout)
        url = urlsplit(args[-1] if args[0] == "-H" else args[0])
        path, query = url.path, parse_qs(url.query)
        if path in ("graphql", "repos/o/r"):
            return super().__call__(args, paginate)
        self.calls.append(list(args))
        if path in self.responses:
            response = self.responses[path]
            if isinstance(response, Exception):
                raise response
            return json.dumps(response)
        if path == "repos/o/r/pulls/12":
            if "-H" in args:
                if isinstance(self.diff, Exception):
                    raise self.diff
                if self.diff is not None:
                    return self.diff
                return "".join(diff_for(f["filename"], ["fixed"]) for f in self.files)
            return json.dumps({"state": "open", "mergeable_state": "clean", "created_at": OPENED,
                               "head": {"sha": OTHER if self.moved else SHA, "ref": BRANCH,
                                        "repo": {"full_name": "o/r"}},
                               "base": {"ref": self.base, "sha": OTHER, "repo": {"default_branch": self.base}}})
        if path == REF:
            return json.dumps({"ref": f"refs/heads/{self.base}", "object": {"type": "commit", "sha": self.tip}})
        if path == f"repos/o/r/compare/{self.tip}...{SHA}":
            assert query == {"page": ["1"], "per_page": ["1"]} and not paginate
            return json.dumps({"base_commit": {"sha": self.tip}, "merge_base_commit": {"sha": OTHER},
                               "files": self.files})
        if path == "repos/o/r/contents/.agents/review-policy.json":
            if query == {"ref": [BRANCH]}:
                return "{}"
            assert query == {"ref": [self.tip]}
            if isinstance(self.policy, Exception):
                raise self.policy
            return self.policy
        if path == "repos/o/r/pulls/12/commits":
            return ""
        if path in ("repos/o/r/pulls", "repos/o/r/issues/12/events"):
            assert paginate and "--slurp" in args and query["per_page"] == ["100"]
            if path.endswith("/events"):
                return json.dumps([self.events[:1], self.events[1:]])
            assert query["state"] == ["all"] and query["head"] == ["o:" + BRANCH]
            return json.dumps([[{"number": 12}], self.others_on_branch])
        if path == "repos/o/r/issues" and "labels" in query:
            if self.tripwire:
                raise AFError("unreadable revert history")
            return "[]"
        if path == "repos/o/r/issues/12/comments":
            return ""
        if path == "repos/o/r/actions/runs" and query["head_sha"] == [SHA]:
            assert query.get("event", ["pull_request"]) == ["pull_request"]
            return json.dumps({"workflow_runs": self.workflows, "total_count": len(self.workflows)})
        if path == "repos/o/r/check-suites/2/check-runs":
            jobs = self.jobs if query.get("filter") == ["latest"] else self.old_jobs + self.jobs
            return json.dumps({"check_runs": jobs, "total_count": len(jobs)})
        if path == f"repos/o/r/commits/{SHA}/check-runs":
            return json.dumps({"check_runs": self.checks, "total_count": len(self.checks)})
        if path == f"repos/o/r/commits/{SHA}/status":
            return json.dumps({"state": "success", "statuses": [], "total_count": 0})
        raise AssertionError(f"unexpected gh call: {args}")


class RequiredChecksTest(GateCase):
    def setUp(self):
        super().setUp()
        stored(tier="low", base=BASE)
        self.artifact = {"schema": 1, "repo": "o/r", "number": 12, "head_sha": SHA,
                         "packet": packet(), "coverage": {"complete": True}}
        self.artifact["packet"]["pr"]["base"] = BASE
        self.artifact["packet"]["risk"]["experimental"] = "bug_fix"

    def hosted(self, gh):
        (self.tmp / "review.json").write_text(json.dumps(self.artifact))
        return review_ci.gate("o/r", 12, "review.yml", mode="low", dry_run=True, gh=gh,
                              workdir=self.tmp, artifact=self.tmp, not_validation=["app:scanner"])

    def local(self, gh):
        return review_gate.gate(URL, gh=gh, fetch=lambda root: None)

    def both(self, gh, *blocked):
        start = len(gh.calls)
        ci = self.hosted(gh)
        middle = len(gh.calls)
        local = self.local(gh)
        for calls in (gh.calls[start:middle], gh.calls[middle:]):
            self.assertEqual(sum(c[0] == REF for c in calls), 1)
            self.assertLessEqual(sum("/events?" in c[0] for c in calls), 1)
        self.assertEqual(ci["action"], "none" if blocked else "merge", ci["reasons"])
        self.assertEqual(local["allowed"], not blocked, local["reasons"])
        for result in (ci, local):
            self.assertEqual(result["head_sha"], SHA)
            if blocked:
                self.assertTrue(any(all(x in reason for x in blocked) for reason in result["reasons"]),
                                result["reasons"])
        self.assertFalse(gh.writes())
        return ci

    def test_only_scanner_passed_base_policy_decides_even_if_head_removed_it(self):
        gh = ChecksGH(RULE)
        result = self.both(gh, CHECK, APP, "missing")
        self.assertEqual((result["tier"], result["ci"]), ("low", "none"))
        self.assertFalse(review_gate.ticket_file("o/r", 12).exists())
        for policy in ('{}', '{"required_checks":[]}', AFError("Not Found (HTTP 404)")):
            with self.subTest(policy=policy):
                gh = ChecksGH()
                gh.policy = policy
                self.both(gh)
                for args in gh.calls:
                    url = urlsplit(args[0])
                    self.assertNotIn(url.path, (COMPARE, "repos/o/r/issues/12/events", "repos/o/r/pulls"))
                    self.assertNotIn("event", parse_qs(url.query))

    def test_workflow_and_every_job_must_finish_successfully(self):
        for result, state in (("skipped", "skipped"), ("cancelled", "cancelled"), (None, "still running"),
                              ("failure", "failed"), ("neutral", "neutral")):
            for is_job in (False, True):
                with self.subTest(result=result, job=is_job):
                    gh = ChecksGH(RULE)
                    gh.workflows = [workflow("success" if is_job else result), workflow(suite=1)]
                    if is_job:
                        gh.jobs.append(job(result))
                    self.both(gh, CHECK, APP, state)
        gh = ChecksGH(RULE)
        gh.workflows = [workflow("skipped", suite=1), workflow()]
        gh.jobs = []
        self.both(gh, CHECK, APP, "missing")
        gh.jobs = [job()]
        self.both(gh)

    def test_only_a_pr_run_on_this_head_counts(self):
        gh = ChecksGH(RULE)
        gh.workflows = [dict(workflow(), event="push"), dict(workflow(), head_sha=OTHER),
                        dict(workflow(), head_branch="other"), dict(workflow(), head_repository={"full_name": "x/r"}),
                        dict(workflow(), path=IOS + "@other.yml")]
        self.both(gh, CHECK, "missing")

    def test_mixed_pr_matches_old_name_in_comparison(self):
        gh = ChecksGH(RULE, WORKER)
        gh.files = [{"filename": "worker/main.js", "status": "added"},
                    {"filename": "archive/App.swift", "previous_filename": APP, "status": "renamed"}]
        gh.workflows = [dict(workflow(), path=WORKER["check"].split(":")[1])]
        gh.checks.append(run(name="Worker", check_suite={"id": 2}))
        for status in ("renamed", "copied"):
            with self.subTest(status=status):
                gh.files[1]["status"] = status
                ci = self.both(gh, CHECK, APP, "missing")
                self.assertEqual(ci["ci"], "green")
                self.assertEqual(len(ci["reasons"]), 1)

    def test_retarget_and_ambiguous_pr_history(self):
        for event in ("base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"):
            with self.subTest(event=event):
                gh = ChecksGH(RULE)
                gh.events = [{"event": "labeled"}, {"event": event, "created_at": CREATED, "id": 8}]
                gh.workflows = [dict(workflow(), run_started_at=LATER, pull_requests=[{"number": 12}])]
                self.both(gh, CHECK, "base change", "push a new commit")
                gh.workflows[0]["created_at"] = OPENED
                self.both(gh, CHECK, "base change", "push a new commit")
                gh.workflows[0]["created_at"] = LATER
                self.both(gh)
        for closed in (None, CREATED, LATER):
            with self.subTest(closed=closed):
                gh = ChecksGH(RULE)
                gh.others_on_branch = [{"number": 13, "created_at": CREATED, "closed_at": closed}]
                gh.workflows = [dict(workflow(suite=1), created_at=OPENED), workflow()]
                self.both(gh, CHECK, "another PR", "push a new commit")
        gh = ChecksGH(RULE)
        gh.workflows = [dict(workflow(), created_at="2026-12-17T00:00:00Z")]
        self.both(gh, CHECK, "before this PR")
        gh.workflows = [dict(workflow(), path=IOS)]
        gh.others_on_branch = [{"number": 13, "created_at": OPENED, "closed_at": OPENED},
                               {"number": 14, "created_at": LATER, "closed_at": None}]
        self.both(gh)

    def test_comparison_limit_and_identity(self):
        gh = ChecksGH(RULE)
        gh.checks.append(run(name="Docs"))  # the no-CI path caps changes at seven files
        gh.files = [{"filename": f"docs/{i}.md", "status": "added"} for i in range(299)]
        self.both(gh)
        gh.files.append({"filename": "extra.md", "status": "modified"})
        self.both(gh, "too many changed files to verify")
        valid = {"base_commit": {"sha": TIP}, "merge_base_commit": {"sha": OTHER}, "files": []}
        for invalid in ({"base_commit": {"sha": OTHER}}, {"merge_base_commit": {"sha": "abc"}},
                        {"files": None}, {"files": [gh.files[0]] * 2}):
            with self.subTest(invalid=invalid):
                gh.responses[COMPARE] = {**valid, **invalid}
                self.both(gh, "changed files")

    def test_bad_base_ref_never_means_no_policy(self):
        for response in (AFError("HTTP 404"), None, {"ref": "refs/heads/other", "object": {"type": "commit", "sha": TIP}},
                         {"ref": f"refs/heads/{BASE}", "object": {"type": "tag", "sha": TIP}},
                         {"ref": f"refs/heads/{BASE}", "object": {"type": "commit", "sha": "g" * 40}}):
            with self.subTest(response=response):
                gh = ChecksGH()
                gh.responses[REF] = response
                with self.assertRaisesRegex(AFError, "resolve base branch"):
                    self.hosted(gh)
                local = self.local(gh)
                self.assertFalse(local["allowed"])
                self.assertIn("resolve base branch", str(local["reasons"]))

    def test_review_base_required_for_merges_and_fixes(self):
        gh = ChecksGH()
        for old in (None, "side"):
            with self.subTest(old=old):
                stored(base=old)
                self.artifact["packet"]["pr"]["base"] = old
                local = self.local(gh)
                self.assertFalse(local["allowed"])
                self.assertIn("classified against base", str(local["reasons"]))
                ci = self.hosted(gh)
                self.assertEqual(ci["action"], "none")
                self.assertIn("reviewed against base", str(ci["reasons"]))
        (self.tmp / "fix.patch").write_text(diff_for(APP, ["fixed"], removed=1))
        self.assertEqual(self.hosted(gh)["action"], "none")
        self.artifact["packet"]["pr"]["base"] = BASE
        self.assertEqual(self.hosted(gh)["action"], "fix")

    def test_old_low_tier_is_refused_for_control_character_paths(self):
        for name in ("auth/a\nb.ts", "docs/x\ny/z.png", "tests/a\nb.py", "ios/one\ntwo.swift"):
            with self.subTest(name=name):
                gh = ChecksGH(RULE)
                gh.files = [{"filename": name, "status": "added"}]
                gh.diff = git_diff_for_paths(self.tmp, name)
                ci = self.hosted(gh)
                self.assertEqual((ci["action"], ci["floor"]), ("none", "high"))
                self.assertIn("control_character_path", ci["comment"])
                self.assertIn("control_character_path", str(ci["escalations"]))
                local = self.local(gh)
                self.assertFalse(local["allowed"])
                self.assertIn("classified low, but the current floor is high", str(local["reasons"]))
                self.assertIn("control_character_path", str(local["reasons"]))
                if name.startswith("ios/"):
                    for result in (ci, local):
                        self.assertTrue(any(CHECK in r and "missing" in r and repr(name) in r for r in result["reasons"]))
        gh = ChecksGH()
        gh.diff = AFError("diff unavailable")
        self.assertIn("diff unavailable", str(self.local(gh)["reasons"]))

    def test_header_like_hunk_text_still_exceeds_the_no_ci_limit(self):
        # Git adds 150 lines. The original parser counts another addition after U+0085.
        gh = ChecksGH()
        content = "++ x\x85+extra\n" + "ordinary\n" * 149
        gh.diff = git_diff_for_paths(self.tmp, APP, content=content)
        self.assertIn("+1,150 @@", gh.diff)
        ci = self.hosted(gh)
        self.assertEqual((ci["floor"], ci["tier"], ci["action"]), ("low", "medium", "none"))
        self.assertIn("151 lines", str(ci["escalations"]))

    def test_ticket_base_tip_change_depends_on_current_policy(self):
        gh = ChecksGH()
        self.assertTrue(self.local(gh)["allowed"])
        gh.tip = "d" * 40
        with mock.patch.object(prs, "_gh", gh):
            self.assertIsNone(review_gate.check_ticket("o/r", 12, SHA))
            gh.policy = json.dumps({"required_checks": [RULE]})
            self.assertIn("base branch moved", review_gate.check_ticket("o/r", 12, SHA))

    def test_latest_job_attempts_and_live_ticket(self):
        for rerun in (False, True):
            with self.subTest(rerun=rerun):
                gh = ChecksGH(RULE)
                gh.workflows = [dict(workflow(), run_attempt=2 if rerun else 1)]
                if rerun:
                    gh.old_jobs = [job("failure")]
                self.both(gh)
                start = len(gh.calls)
                with mock.patch.object(prs, "_gh", gh):
                    self.assertIsNone(review_gate.check_ticket("o/r", 12, SHA))
                self.assertIn("repos/o/r/check-suites/2/check-runs",
                              [urlsplit(args[0]).path for args in gh.calls[start:]])
        gh.jobs.append(job("failure"))  # distinct job, same name
        self.both(gh, CHECK, "failed")
        self.assertFalse(review_gate.ticket_file("o/r", 12).exists())

    def test_ticket_rechecks_the_live_head_base_policy_and_jobs_with_one_deadline(self):
        gh = ChecksGH(RULE)
        gh.workflows = [workflow()]
        self.assertTrue(self.local(gh)["allowed"])
        with mock.patch.object(prs, "_gh", gh):
            for field, value, reason in (("base", "other", "base changed"), ("moved", True, "head"),
                                         ("policy", "", "review-policy.json"), ("jobs", [job(None)], "still running"),
                                         ("workflows", [workflow(None)], "still running")):
                with self.subTest(field=field), mock.patch.object(gh, field, value):
                    self.assertIn(reason, review_gate.check_ticket("o/r", 12, SHA))
            gh.timeouts.clear()
            with mock.patch.object(review_gate, "monotonic", side_effect=lambda: 2 * len(gh.timeouts)):
                self.assertIn("deadline", review_gate.check_ticket("o/r", 12, SHA))
            self.assertGreater(len(gh.timeouts), 1)
            self.assertLessEqual(gh.timeouts[0], review_gate.RECHECK_SECONDS)
            self.assertTrue(all(a > b > 0 for a, b in zip(gh.timeouts, gh.timeouts[1:])))

    def test_bad_policy_or_read_error_cannot_issue_ticket_or_merge(self):
        for policy in ("", '{"required_checks":null}', '{"required_checks":[{}]}',
                       '{"required_checks":[{}],"required_checks":[]}', AFError("Not Found (HTTP 403)"),
                       json.dumps({"required_checks": [dict(RULE, check="Build")]})):
            with self.subTest(policy=policy):
                gh = ChecksGH()
                gh.policy = policy
                with self.assertRaisesRegex(AFError, "review-policy.json"):
                    self.hosted(gh)
                local = self.local(gh)
                self.assertFalse(local["allowed"])
                self.assertIn("review-policy.json", str(local["reasons"]))
                self.assertFalse(review_gate.ticket_file("o/r", 12).exists())

    def test_incomplete_or_unreadable_evidence_blocks(self):
        for response in (AFError("HTTP 503"), None, {"total_count": 2, "check_runs": [job()]},
                         {"total_count": 1, "check_runs": [{}]},
                         {"total_count": 1, "check_runs": [dict(job(), head_sha=OTHER)]},
                         {"total_count": 1, "check_runs": [dict(job(), check_suite={"id": 3})]},
                         {"total_count": 1, "check_runs": [run(check_suite={"id": 2})]},
                         {"total_count": 1, "check_runs": [run(head_sha=SHA)]}):
            with self.subTest(response=response):
                gh = ChecksGH(RULE)
                gh.workflows = [workflow()]
                gh.responses["repos/o/r/check-suites/2/check-runs"] = response
                self.both(gh, CHECK, APP, "could not verify")
        for endpoint in ("repos/o/r/pulls", "repos/o/r/issues/12/events", COMPARE):
            with self.subTest(endpoint=endpoint):
                gh = ChecksGH(RULE)
                gh.workflows = [workflow()]
                gh.responses[endpoint] = AFError("HTTP 503")
                self.both(gh, "HTTP 503")
        for row in ({"filename": "x"}, {"filename": "x", "status": "unknown"},
                    {"filename": "x", "status": "renamed"}):
            with self.subTest(row=row):
                gh = ChecksGH(RULE)
                gh.files = [row]
                self.both(gh, "changed files")

    def test_docs_and_existing_no_ci_limits_still_apply(self):
        gh = ChecksGH(RULE)
        gh.files = [{"filename": "README.md", "status": "modified"}]
        gh.checks = []
        self.assertEqual(self.hosted(gh)["action"], "merge")
        self.assertIn("CI is not green", str(self.local(gh)["reasons"]))
        gh.files = [{"filename": f"docs/{i}.md", "status": "modified"} for i in range(8)]
        self.assertEqual(self.hosted(gh)["action"], "none")
        gh.files = [{"filename": APP, "status": "modified"}]
        gh.workflows = [workflow()]
        for section, key, value in (("coverage", "complete", False), ("risk", "confidence", "medium"),
                                    ("risk", "tier", "high")):
            with self.subTest(key=key):
                obj = self.artifact["coverage"] if section == "coverage" else self.artifact["packet"]["risk"]
                old, obj[key] = obj[key], value
                self.assertEqual(self.hosted(gh)["action"], "none")
                obj[key] = old
        gh.tripwire = True
        self.assertIn("tripwire", str(self.hosted(gh)["reasons"]))
