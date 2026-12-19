"""Drive both merge gates against the same read-only GitHub fixture and CI artifact."""
import json

from test_review_gate import GateCase, GateGH, OTHER, SHA, URL, stored
from test_review_policy import diff_for
from test_review_record import packet

from agent_factory import review_ci, review_gate
from agent_factory.util import AFError

APP = "ios/App.swift"
IOS = ".github/workflows/ios-tests.yml"
CHECK = "workflow:" + IOS
RULE = {"check": CHECK, "paths": ["ios/**", "templates/states.yml"]}
WORKER = {"check": "workflow:.github/workflows/worker.yml", "paths": ["worker/**"]}


def run(result="success", **fields):
    return {"status": "completed" if result else "in_progress", "conclusion": result, **fields}


def workflow(result="success", suite=2):
    return run(result, id=suite * 10, check_suite_id=suite, head_sha=SHA, event="pull_request",
               path=IOS + "@refs/pull/12/merge")


class ChecksGH(GateGH):
    def __init__(self, *rules):
        super().__init__()
        self.policy = json.dumps({"required_checks": list(rules)})
        self.files = [{"filename": APP}]
        self.count = None
        self.moved = self.move_on_read = False
        self.workflows = []
        self.jobs = [run()]
        self.checks = [run(name="Secrets", app={"slug": "scanner"})]
        self.statuses = []
        self.responses = {}
        self.tripwire = False

    def __call__(self, args, paginate=False):
        path = args[-1] if args[0] == "-H" else args[0]
        if path == "graphql" or path == "repos/o/r":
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
            return json.dumps({"state": "open", "mergeable_state": "clean",
                               "head": {"sha": OTHER if self.moved else SHA, "ref": "feature",
                                        "repo": {"full_name": "o/r"}},
                               "base": {"ref": "stable", "repo": {"default_branch": "stable"}},
                               "changed_files": len(self.files) if self.count is None else self.count})
        if path == "repos/o/r/contents/.agents/review-policy.json?ref=stable":
            if isinstance(self.policy, Exception):
                raise self.policy
            return self.policy
        if path == "repos/o/r/contents/.agents/review-policy.json?ref=feature":
            return "{}"
        if path == "repos/o/r/pulls/12/files?per_page=100":
            assert paginate and "--slurp" in args
            self.moved = self.move_on_read
            return json.dumps([self.files[:1], self.files[1:]])
        if path.startswith("repos/o/r/issues?labels="):
            if self.tripwire:
                raise AFError("unreadable revert history")
            return "[]"
        if path.startswith("repos/o/r/issues/12/comments"):
            return ""
        if path.startswith(f"repos/o/r/actions/runs?head_sha={SHA}&"):
            return json.dumps({"workflow_runs": self.workflows, "total_count": len(self.workflows)})
        if path == "repos/o/r/check-suites/2/check-runs?filter=all&per_page=100":
            return json.dumps({"check_runs": self.jobs, "total_count": len(self.jobs)})
        if path.startswith(f"repos/o/r/commits/{SHA}/check-runs?"):
            return json.dumps({"check_runs": self.checks, "total_count": len(self.checks)})
        if path.startswith(f"repos/o/r/commits/{SHA}/status"):
            return json.dumps({"state": "success", "statuses": self.statuses, "total_count": len(self.statuses)})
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
            for job in (False, True):
                with self.subTest(result=result, job=job):
                    gh = ChecksGH(RULE)
                    gh.workflows = [workflow("success" if job else result), workflow(suite=1)]
                    if job:
                        gh.jobs.append(run(result))
                    self.both(gh, CHECK, APP, state)
        gh = ChecksGH(RULE)
        gh.workflows = [workflow("skipped", suite=1), workflow()]
        gh.jobs = []
        self.both(gh, CHECK, APP, "missing")
        gh.jobs = [run()]
        self.both(gh)

    def test_only_a_pr_run_on_this_head_counts(self):
        gh = ChecksGH(RULE)
        gh.workflows = [dict(workflow(), event="push"), dict(workflow(), head_sha=OTHER)]
        self.both(gh, CHECK, "missing")

    def test_mixed_pr_and_rename_out_match_previous_name_on_second_page(self):
        gh = ChecksGH(RULE, WORKER)
        gh.files = [{"filename": "worker/main.js"}, {"filename": "archive/App.swift", "previous_filename": APP,
                                                    "status": "renamed"}]
        gh.workflows = [dict(workflow(), path=WORKER["check"].split(":")[1])]
        gh.checks.append(run(name="Worker", check_suite={"id": 2}))
        ci = self.both(gh, CHECK, APP, "missing")
        self.assertEqual(ci["ci"], "green")
        self.assertEqual(len(ci["reasons"]), 1)

    def test_name_app_and_latest_status(self):
        for check in ("Build", "app:builder", "status:external"):
            with self.subTest(check=check):
                gh = ChecksGH(dict(RULE, check=check))
                self.both(gh, check, "missing")
                if check.startswith("status:"):
                    gh.statuses = [{"context": "external", "state": "pending"}]
                    self.both(gh, check, "pending")
                    gh.statuses[0]["state"] = "success"
                else:
                    gh.checks += [run(name="Build", app={"slug": "builder"}),
                                  run("skipped", name="Build", app={"slug": "builder"})]
                    self.both(gh, check, "skipped")
                    gh.checks.pop()
                self.both(gh)

    def test_bad_policy_or_read_error_cannot_issue_ticket_or_merge(self):
        for policy in ("", '{"required_checks":null}', '{"required_checks":[{}]}',
                       '{"required_checks":[{}],"required_checks":[]}', AFError("Not Found (HTTP 403)")):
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
        for response in (AFError("HTTP 503"), None, {"total_count": 2, "check_runs": [run()]},
                         {"total_count": 1, "check_runs": [{}]},
                         {"total_count": 1, "check_runs": [run(head_sha=OTHER)]}):
            with self.subTest(response=response):
                gh = ChecksGH(RULE)
                gh.workflows = [workflow()]
                gh.responses["repos/o/r/check-suites/2/check-runs?filter=all&per_page=100"] = response
                self.both(gh, CHECK, APP, "could not verify")
        for field, value in (("count", 2), ("move_on_read", True), ("files", [{"filename": "x", "status": "renamed"}])):
            with self.subTest(field=field):
                for hosted in (True, False):
                    gh = ChecksGH(RULE)
                    setattr(gh, field, value)
                    result = self.hosted(gh) if hosted else self.local(gh)
                    self.assertIn("changed files", str(result["reasons"]))
                    self.assertFalse(result.get("allowed") or result.get("action") == "merge")

    def test_docs_and_existing_no_ci_limits_still_apply(self):
        gh = ChecksGH(RULE)
        gh.files = [{"filename": "README.md"}]
        gh.checks = []
        self.assertEqual(self.hosted(gh)["action"], "merge")
        self.assertIn("CI is not green", str(self.local(gh)["reasons"]))
        gh.files = [{"filename": f"docs/{i}.md"} for i in range(8)]
        self.assertEqual(self.hosted(gh)["action"], "none")
        gh.files = [{"filename": APP}]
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
