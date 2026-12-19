"""Drive both merge gates against the same read-only GitHub fixture and CI artifact."""
import json
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_review_gate import GateCase, GateGH, OTHER, SHA, URL, stored
from test_review_policy import diff_for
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
        self.base = "stable"
        self.count = None
        self.moved = self.move_on_read = False
        self.events = []
        self.event_on_read = None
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
                return "".join(diff_for(f["filename"], ["fixed"]) for f in self.files)
            return json.dumps({"state": "open", "mergeable_state": "clean", "created_at": OPENED,
                               "head": {"sha": OTHER if self.moved else SHA, "ref": BRANCH,
                                        "repo": {"full_name": "o/r"}},
                               "base": {"ref": self.base, "sha": OTHER, "repo": {"default_branch": self.base}},
                               "changed_files": len(self.files) if self.count is None else self.count})
        if path == "repos/o/r/contents/.agents/review-policy.json":
            if query == {"ref": [BRANCH]}:
                return "{}"
            assert query == {"ref": [self.base]}
            if isinstance(self.policy, Exception):
                raise self.policy
            return self.policy
        if path in ("repos/o/r/pulls", "repos/o/r/issues/12/events", "repos/o/r/pulls/12/files"):
            assert paginate and "--slurp" in args and query["per_page"] == ["100"]
            if path.endswith("/events"):
                return json.dumps([self.events[:1], self.events[1:]])
            if path.endswith("/pulls"):
                assert query["state"] == ["all"] and query["head"] == ["o:" + BRANCH]
                return json.dumps([[{"number": 12}], self.others_on_branch])
            self.moved = self.move_on_read
            if self.event_on_read:
                self.events.append(self.event_on_read)
            return json.dumps([self.files[:1], self.files[1:]])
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
        stored(tier="low")
        self.artifact = {"schema": 1, "repo": "o/r", "number": 12, "head_sha": SHA,
                         "packet": packet(), "coverage": {"complete": True}}
        self.artifact["packet"]["risk"]["experimental"] = "bug_fix"

    def hosted(self, gh):
        (self.tmp / "review.json").write_text(json.dumps(self.artifact))
        return review_ci.gate("o/r", 12, "review.yml", mode="low", dry_run=True, gh=gh,
                              workdir=self.tmp, artifact=self.tmp, not_validation=["app:scanner"])

    def local(self, gh):
        return review_gate.gate(URL, gh=gh, fetch=lambda root: None)

    def both(self, gh, *blocked):
        ci = self.hosted(gh)
        local = self.local(gh)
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
                self.assertFalse(any("/files?" in c[0] for c in gh.calls))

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

    def test_mixed_pr_and_rename_out_match_previous_name_on_second_page(self):
        gh = ChecksGH(RULE, WORKER)
        gh.files = [{"filename": "worker/main.js", "status": "added"},
                    {"filename": "archive/App.swift", "previous_filename": APP, "status": "renamed"}]
        gh.workflows = [dict(workflow(), path=WORKER["check"].split(":")[1])]
        gh.checks.append(run(name="Worker", check_suite={"id": 2}))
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

    def test_file_and_base_evidence_even_outside_covered_paths(self):
        gh = ChecksGH(RULE)
        gh.files = [{"filename": "ios/one\ntwo.swift", "status": "added"}]
        self.both(gh, CHECK, "ios/one\\ntwo.swift", "missing")
        for hosted in (True, False):
            with self.subTest(hosted=hosted):
                gh = ChecksGH(RULE)
                gh.files = [{"filename": "README.md", "status": "modified"}]
                gh.event_on_read = {"id": 7, "event": "base_ref_changed", "created_at": OPENED}
                result = self.hosted(gh) if hosted else self.local(gh)
                self.assertIn("base changed", str(result["reasons"]))
                self.assertFalse(result.get("allowed") or result.get("action") == "merge")

    def test_latest_job_attempts_and_live_ticket(self):
        for rerun in (False, True):
            with self.subTest(rerun=rerun):
                gh = ChecksGH(RULE)
                gh.workflows = [dict(workflow(), run_attempt=2 if rerun else 1)]
                if rerun:
                    gh.old_jobs = [job("failure")]
                self.both(gh)
                with mock.patch.object(prs, "_gh", gh):
                    self.assertIsNone(review_gate.check_ticket("o/r", 12, SHA))
                self.assertTrue(gh.timeouts)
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
            self.assertEqual(gh.timeouts, [7, 5, 3, 1])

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
        for endpoint in ("repos/o/r/pulls", "repos/o/r/issues/12/events", "repos/o/r/pulls/12/files"):
            with self.subTest(endpoint=endpoint):
                gh = ChecksGH(RULE)
                gh.workflows = [workflow()]
                gh.responses[endpoint] = AFError("HTTP 503")
                self.both(gh, "HTTP 503")
        for field, value in (("count", 2), ("move_on_read", True), ("files", [{"filename": "x"}]),
                             ("files", [{"filename": "x", "status": "unknown"}]),
                             ("files", [{"filename": "x", "status": "renamed"}])):
            with self.subTest(field=field):
                for hosted in (True, False):
                    gh = ChecksGH(RULE)
                    setattr(gh, field, value)
                    result = self.hosted(gh) if hosted else self.local(gh)
                    self.assertIn("changed files", str(result["reasons"]))
                    self.assertFalse(result.get("allowed") or result.get("action") == "merge")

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
