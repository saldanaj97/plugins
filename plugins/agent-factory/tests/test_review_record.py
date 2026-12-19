"""Phase 1b: packet validation, tier rules, and `review record` against a fake gh (no real GitHub calls)."""
import copy
import json

from helpers import FactoryTestCase

from agent_factory import review, review_packet as rpk
from agent_factory.util import AFError
from test_review_policy import diff_for

SHA = "a" * 40
URL = "https://github.com/o/r/pull/12"


def packet(**over):
    p = {
        "schema": 1,
        "pr": {"repo": "o/r", "number": 12, "head_sha": SHA},
        "risk": {
            "tier": "low", "confidence": "high", "rationale": "Docs only.",
            "factors": {f: {"rating": "low", "why": "small"} for f in rpk.FACTORS},
        },
        "intent": {"objective": "Fix a typo in the README."},
        "validation": {"independent": True,
                       "checks": [{"name": "unit", "source": "classifier", "result": "pass"}]},
    }
    for k, v in over.items():
        p[k] = v
    return p


def report(floor="low", eligible=True, cats=()):
    return {"floor": floor, "low_eligible": eligible, "warnings": [],
            "categories": [{"id": c, "label": c, "floor": floor, "evidence": [], "evidence_count": 0} for c in cats],
            "policy": {"global_version": 1, "repo_policy": None}}


class FakeGH:
    """Answers gh api calls from routes; records every call. Writes are calls with -X or -f."""

    def __init__(self, diff, head=SHA, labels=(), comments=(), viewer="me", ci="green", policy=None):
        self.calls = []
        self.diff, self.head, self.viewer, self.ci, self.policy = diff, head, viewer, ci, policy
        self.labels = list(labels)
        self.comments = list(comments)

    @staticmethod
    def _path(args):
        skip = False
        for a in args:
            if skip:
                skip = False
                continue
            if a in ("-H", "-X", "-f", "--jq"):
                skip = True
                continue
            return a
        return ""

    def writes(self):
        return [c for c in self.calls if "-X" in c or "-f" in c]

    def __call__(self, args, paginate=False):
        self.calls.append(list(args))
        path = self._path(args)
        if path == "user":
            return json.dumps({"login": self.viewer})
        if path == "repos/o/r/pulls/12":
            if "Accept: application/vnd.github.v3.diff" in args:
                return self.diff
            return json.dumps({"title": "Fix typo", "state": "open", "base": {"ref": "main"},
                               "head": {"sha": self.head}, "user": {"login": "me"}})
        if path == "repos/o/r/git/ref/heads/main":
            return json.dumps({"ref": "refs/heads/main", "object": {"type": "commit", "sha": "c" * 40}})
        if path.startswith("repos/o/r/contents/"):
            assert path.endswith("?ref=" + "c" * 40)
            if self.policy is None:
                raise AFError("gh api failed: HTTP 404: Not Found")
            return self.policy
        if path.startswith(f"repos/o/r/commits/{self.head}/check-runs"):
            ok = self.ci == "green"
            return json.dumps({"check_runs": [{"status": "completed", "conclusion": "success" if ok else "failure"}]})
        if path == f"repos/o/r/commits/{self.head}/status":
            return json.dumps({"total_count": 0, "state": "pending"})
        if path.startswith("repos/o/r/issues/12/labels"):
            if "-X" not in args:
                return json.dumps([{"name": n} for n in self.labels])
            return "[]"
        if path.startswith("repos/o/r/issues/12/comments"):
            if "-X" in args:
                return json.dumps({"id": 999})
            return "\n".join(json.dumps(c) for c in self.comments)
        if path.startswith("repos/o/r/issues/comments/"):
            return "{}"
        raise AssertionError(f"unexpected gh call {args}")


DOCS_DIFF = diff_for("README.md", added=["fixed"], removed=1)
AUTH_DIFF = diff_for("src/auth/session.ts", added=["export const x = 1"], removed=1)


class ValidateTest(FactoryTestCase):
    def test_valid_packet_passes(self):
        rpk.validate(packet())

    def test_missing_required_fields_all_listed(self):
        p = packet()
        del p["schema"]
        del p["pr"]["head_sha"]
        del p["risk"]["factors"]["complexity"]
        p["intent"] = {}
        p["validation"] = {}
        with self.assertRaises(AFError) as e:
            rpk.validate(p)
        msg = str(e.exception)
        for part in ("schema must be 1", "pr.head_sha", "missing ['complexity']", "intent.objective is required",
                     "validation.independent is required"):
            self.assertIn(part, msg)

    def test_unknown_top_level_key_rejected(self):
        with self.assertRaisesRegex(AFError, "unknown top-level keys \\['tier'\\]"):
            rpk.validate(packet(tier="low"))

    def test_strict_types_on_rule_inputs(self):
        cases = [
            (lambda p: p["validation"].__setitem__("independent", "false"), "independent must be true or false"),
            (lambda p: p.__setitem__("concerns", [{"severity": "High", "text": "x"}]), "concerns[0].severity"),
            (lambda p: p["risk"].__setitem__("confidence", "certain"), "risk.confidence"),
            (lambda p: p["risk"]["factors"].__setitem__("vibes", {"rating": "low", "why": "x"}), "unknown ['vibes']"),
            (lambda p: p["risk"]["factors"]["complexity"].__setitem__("why", ""), "complexity.why must not be empty"),
            (lambda p: p["pr"].__setitem__("number", "12"), "pr.number"),
            (lambda p: p.__setitem__("schema", True), "schema must be 1"),
        ]
        for mutate, expect in cases:
            p = packet()
            mutate(p)
            with self.subTest(expect=expect), self.assertRaises(AFError) as e:
                rpk.validate(p)
            self.assertIn(expect, str(e.exception))


class RulesTest(FactoryTestCase):
    def test_low_passes_when_every_rule_holds(self):
        out = rpk.apply_rules(packet(), report(), "local", ci_green=False)
        self.assertEqual(out["risk"]["tier"], "low")
        self.assertEqual(out["risk"]["escalations"], [])

    def test_tier_below_floor_is_raised(self):
        p = packet()
        p["risk"]["tier"] = "medium"
        out = rpk.apply_rules(p, report("high", False, ["auth"]), "local")
        self.assertEqual(out["risk"]["tier"], "high")
        self.assertEqual(out["risk"]["claimed_tier"], "medium")
        self.assertIn("floor high (auth): medium -> high", out["risk"]["escalations"])

    def test_confidence_low_raises_one_step_after_the_floor(self):
        p = packet()
        p["risk"].update(tier="medium", confidence="low")
        self.assertEqual(rpk.apply_rules(p, report(), "local")["risk"]["tier"], "high")
        out = rpk.apply_rules(p, report("high", False, ["auth"]), "local")
        self.assertEqual(out["risk"]["tier"], "critical")
        p["risk"]["tier"] = "critical"
        self.assertEqual(rpk.apply_rules(p, report(), "local")["risk"]["tier"], "critical")

    def test_confidence_medium_turns_low_into_medium(self):
        p = packet()
        p["risk"]["confidence"] = "medium"
        out = rpk.apply_rules(p, report(), "local")
        self.assertEqual(out["risk"]["tier"], "medium")
        self.assertEqual(out["risk"]["escalations"], ["confidence medium: low -> medium"])
        p["risk"]["tier"] = "high"
        self.assertEqual(rpk.apply_rules(p, report(), "local")["risk"]["tier"], "high")

    def test_low_eligibility_failures_raise_to_medium(self):
        no_checks = packet()
        no_checks["validation"] = {"independent": False, "checks": []}
        failed = packet()
        failed["validation"]["checks"].append({"name": "ci", "source": "ci", "result": "fail"})
        cases = [
            ("rule 1", packet(), report(eligible=False), "local", False),
            ("rule 2: no independent", no_checks, report(), "local", False),
            ("rule 2: a check failed", failed, report(), "local", True),
            ("rule 3", packet(concerns=[{"severity": "high", "text": "race"}]), report(), "local", False),
            ("rule 5", packet(), report(), "off", False),
        ]
        for rule, p, rep, level, green in cases:
            with self.subTest(rule=rule):
                out = rpk.apply_rules(p, rep, level, ci_green=green)
                self.assertEqual(out["risk"]["tier"], "medium")
                self.assertTrue(any(rule in e for e in out["risk"]["escalations"]), out["risk"]["escalations"])

    def test_ci_green_counts_as_independent_validation(self):
        p = packet()
        p["validation"] = {"independent": False, "checks": []}
        self.assertEqual(rpk.apply_rules(p, report(), "local", ci_green=lambda: True)["risk"]["tier"], "low")

    def test_ci_only_asked_when_low_is_still_possible(self):
        def boom():
            raise AssertionError("should not ask GitHub")
        p = packet()
        p["risk"]["tier"] = "medium"
        rpk.apply_rules(p, report(), "local", ci_green=boom)

    def test_packet_floor_and_evidence_are_replaced(self):
        p = packet()
        p["risk"]["floor"] = "low"
        p["risk"]["categories"] = [{"id": "x", "evidence": [{"text": "sk-live-SECRET"}]}]
        rep = report("high", False, ["auth"])
        out = rpk.apply_rules(p, rep, "local")
        self.assertEqual(out["risk"]["floor"], "high")
        self.assertEqual(out["risk"]["categories"], rep["categories"])
        self.assertNotIn("SECRET", json.dumps(out))


class RenderTest(FactoryTestCase):
    def test_low_hides_decisions_high_shows_them(self):
        p = packet(decisions=[{"decision": "Use a cache", "rationale": "speed"}],
                   changes=[{"behavior": "Adds cache", "consequential": True}])
        low = rpk.render(rpk.apply_rules(p, report(), "local"), URL + "/files")
        self.assertNotIn("Use a cache", low)
        self.assertIn(URL + "/files", low)
        p["risk"]["tier"] = "high"
        high = rpk.render(rpk.apply_rules(p, report(), "local"), URL + "/files")
        self.assertIn("Use a cache", high)
        self.assertIn("**consequential** Adds cache", high)

    def test_markers_and_neutralized_text(self):
        p = packet(intent={"objective": "ping @octocat -@hubot /@mona (@x <!-- agent-factory:review --> <b>x</b> "
                                        "see o/r@main and a@b.dev"})
        body = rpk.render(rpk.apply_rules(p, report(), "local"), URL + "/files")
        self.assertTrue(body.startswith(rpk.REVIEW_MARKER))
        self.assertEqual(body.count(rpk.REVIEW_MARKER), 1)
        self.assertTrue(body.rstrip().endswith(rpk.FACTORY_MARKER))
        for handle in ("@octocat", "@hubot", "@mona", "@x"):
            self.assertNotIn(handle, body)
        self.assertIn("o/r@main", body)
        self.assertIn("a@b.dev", body)
        self.assertNotIn("<b>", body)


class CiGreenTest(FactoryTestCase):
    def gh(self, runs, status=None, total=None):
        def call(args, paginate=False):
            if "check-runs" in args[0]:
                return json.dumps({"total_count": len(runs) if total is None else total, "check_runs": runs})
            return json.dumps(status or {"total_count": 0, "state": "pending"})
        return call

    def test_cases(self):
        ok = {"status": "completed", "conclusion": "success"}
        skipped = {"status": "completed", "conclusion": "skipped"}
        cases = [
            ("one success", self.gh([ok, skipped]), True),
            ("all skipped", self.gh([skipped, skipped]), False),
            ("nothing ran", self.gh([]), False),
            ("a failure", self.gh([ok, {"status": "completed", "conclusion": "failure"}]), False),
            ("in progress", self.gh([ok, {"status": "in_progress", "conclusion": None}]), False),
            ("more than one page", self.gh([ok], total=150), False),
            ("status success only", self.gh([], {"total_count": 1, "state": "success"}), True),
            ("status pending", self.gh([ok], {"total_count": 1, "state": "pending"}), False),
        ]
        for name, gh, want in cases:
            with self.subTest(name):
                self.assertIs(review.ci_green(gh, "o/r", SHA), want)

    def test_errors_read_as_not_green(self):
        def broken(args, paginate=False):
            raise AFError("gh api failed: HTTP 500")
        self.assertFalse(review.ci_green(broken, "o/r", SHA))


class RecordTest(FactoryTestCase):
    def store_doc(self):
        return json.loads((self.data / "reviews" / "o-r-12.json").read_text())

    def test_stale_head_rejected_and_nothing_written(self):
        gh = FakeGH(DOCS_DIFF, head="b" * 40)
        with self.assertRaisesRegex(AFError, "stale packet"):
            review.record(packet(), URL, gh=gh)
        self.assertEqual(gh.writes(), [])
        self.assertFalse((self.data / "reviews").exists())

    def test_packet_for_another_pr_rejected(self):
        p = packet()
        p["pr"]["number"] = 13
        gh = FakeGH(DOCS_DIFF)
        with self.assertRaisesRegex(AFError, "o/r#13, not o/r#12"):
            review.record(p, URL, gh=gh)
        self.assertEqual(gh.calls, [])

    def test_short_sha_accepted_and_stored_in_full(self):
        p = packet()
        p["pr"]["head_sha"] = SHA[:9]
        r = review.record(p, URL, gh=FakeGH(DOCS_DIFF))
        self.assertIn(SHA, self.store_doc()["heads"])
        self.assertEqual(r["pr"]["head_sha"], SHA)

    def test_dry_run_posts_and_stores_nothing(self):
        gh = FakeGH(AUTH_DIFF)
        r = review.record(packet(), URL, dry_run=True, gh=gh)
        self.assertEqual(gh.writes(), [])
        self.assertFalse((self.data / "reviews").exists())
        self.assertEqual(r["tier"], "high")
        self.assertIn(rpk.REVIEW_MARKER, r["comment"])
        self.assertIn("src/auth/session.ts", r["comment"])
        self.assertIn("(path `**/auth/**`)", r["comment"])

    def test_floor_recomputed_from_the_pr_not_the_packet(self):
        p = packet()
        p["risk"]["floor"] = "low"
        r = review.record(p, URL, gh=FakeGH(AUTH_DIFF))
        self.assertEqual(r["tier"], "high")
        self.assertTrue(any(e.startswith("floor high") for e in r["escalations"]))

    def test_store_keeps_one_entry_per_head_sha(self):
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        p2 = packet()
        p2["pr"]["head_sha"] = "c" * 40
        review.record(p2, URL, gh=FakeGH(DOCS_DIFF, head="c" * 40))
        doc = self.store_doc()
        self.assertEqual(sorted(doc["heads"]), [SHA, "c" * 40])
        self.assertEqual(doc["latest"], "c" * 40)
        self.assertEqual([h["head_sha"] for h in doc["history"]], [SHA, SHA, "c" * 40])

    def test_stored_entry_is_not_valid_input(self):
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        stored = self.store_doc()["heads"][SHA]
        with self.assertRaisesRegex(AFError, "claimed_tier|recorded_at"):
            review.record(stored, URL, gh=FakeGH(DOCS_DIFF))

    def test_format_record(self):
        r = review.record(packet(), URL, gh=FakeGH(AUTH_DIFF, labels=["risk:low"]))
        text = review.format_record(r)
        self.assertIn(f"o/r#12 at {SHA[:12]}: risk high (floor high, judge said low, vcs.level off)", text)
        self.assertIn("raised: floor high", text)
        self.assertIn("stored: ", text)
        self.assertIn("label added: risk:high", text)
        self.assertIn("comment created: 999", text)
        dry = review.format_record(review.record(packet(), URL, dry_run=True, gh=FakeGH(AUTH_DIFF)))
        self.assertIn("dry run: nothing stored or posted", dry)
        self.assertIn(rpk.REVIEW_MARKER, dry)

    def test_label_swap(self):
        gh = FakeGH(AUTH_DIFF, labels=["risk:low", "bug", "risk:medium"])
        r = review.record(packet(), URL, gh=gh)
        writes = gh.writes()
        self.assertIn(["repos/o/r/issues/12/labels", "-X", "POST", "-f", "labels[]=risk:high"], writes)
        self.assertIn(["repos/o/r/issues/12/labels/risk%3Alow", "-X", "DELETE"], writes)
        self.assertIn(["repos/o/r/issues/12/labels/risk%3Amedium", "-X", "DELETE"], writes)
        self.assertFalse(any("bug" in " ".join(c) for c in writes))
        add_at = writes.index(["repos/o/r/issues/12/labels", "-X", "POST", "-f", "labels[]=risk:high"])
        self.assertEqual(add_at, 0, "add the new label before removing the old ones")
        self.assertIn("label added: risk:high", r["actions"])

    def test_label_kept_when_already_right(self):
        gh = FakeGH(AUTH_DIFF, labels=["risk:high"])
        r = review.record(packet(), URL, gh=gh)
        self.assertFalse(any("labels" in c[0] for c in gh.writes()))
        self.assertIn("label kept: risk:high", r["actions"])

    def test_comment_upsert_updates_own_marked_comment(self):
        comments = [{"id": 1, "u": "someone", "b": rpk.REVIEW_MARKER + " fake"},
                     {"id": 2, "u": "me", "b": "plain comment"},
                     {"id": 3, "u": "me", "b": rpk.REVIEW_MARKER + " old"}]
        gh = FakeGH(DOCS_DIFF, comments=comments)
        r = review.record(packet(), URL, gh=gh)
        patches = [c for c in gh.writes() if "PATCH" in c]
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][0], "repos/o/r/issues/comments/3")
        self.assertIn("comment updated: 3", r["actions"])
        self.assertFalse(any(c[0].endswith("/comments") and "POST" in c for c in gh.writes()))

    def test_comment_created_when_none_is_ours(self):
        gh = FakeGH(DOCS_DIFF, comments=[{"id": 1, "u": "someone", "b": rpk.REVIEW_MARKER}])
        r = review.record(packet(), URL, gh=gh)
        posts = [c for c in gh.writes() if c[0] == "repos/o/r/issues/12/comments"]
        self.assertEqual(len(posts), 1)
        body = posts[0][posts[0].index("-f") + 1]
        self.assertTrue(body.startswith("body=" + rpk.REVIEW_MARKER))
        self.assertIn("comment created: 999", r["actions"])

    def test_evidence_never_copies_matched_text(self):
        diff = diff_for("src/config.ts", added=['const api_key = "abcdefghijklmnop1234"'], removed=1)
        r = review.record(packet(), URL, dry_run=True, gh=FakeGH(diff))
        self.assertEqual(r["tier"], "high")
        self.assertNotIn("abcdefghijklmnop1234", r["comment"])
        self.assertIn("src/config.ts:1 (pattern #0)", r["comment"])

    def test_secret_in_packet_text_refused(self):
        p = packet()
        p["risk"]["rationale"] = "token is ghp_" + "a" * 36
        gh = FakeGH(DOCS_DIFF)
        with self.assertRaisesRegex(AFError, "secret pattern"):
            review.record(p, URL, gh=gh)
        self.assertEqual(gh.writes(), [])
        self.assertFalse((self.data / "reviews").exists())

    def test_low_needs_a_registered_repo_with_vcs_level(self):
        r = review.record(packet(), URL, dry_run=True, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(r["tier"], "medium")
        self.assertTrue(any("rule 5" in e for e in r["escalations"]))
        root = self.make_repo("r", remote="https://github.com/o/r.git")
        self.register(root, vcs_level="local")
        r = review.record(packet(), URL, dry_run=True, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(r["vcs_level"], "local")
        self.assertEqual(r["tier"], "low")

    def test_repo_policy_read_from_base_side(self):
        pol = json.dumps({"categories": {"docs-api": {"floor": "high", "paths": ["README.md"]}}})
        r = review.record(packet(), URL, dry_run=True, gh=FakeGH(DOCS_DIFF, policy=pol))
        self.assertEqual(r["floor"], "high")
        self.assertIn("o/r@main:.agents/review-policy.json", r["comment"])


class CliTest(FactoryTestCase):
    def test_help_lists_record(self):
        out = self.cli("review", "--help").stdout
        self.assertIn("record", out)
        out = self.cli("review", "record", "--help").stdout
        for flag in ("--packet", "--pr", "--dry-run"):
            self.assertIn(flag, out)

    def test_invalid_packet_fails_before_github(self):
        f = self.tmp / "p.json"
        f.write_text(json.dumps({"schema": 1}))
        r = self.cli("review", "record", "--packet", str(f), "--pr", URL, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("packet is not valid", r.stderr)
