"""Phase 3: review events, overrides, merges and escaped defects, the audit, calibration and relaxations.
GitHub is a fake; git runs against throwaway repos. Nothing here touches a real PR."""
import datetime
import json
import os
import subprocess
from unittest import mock

from helpers import FactoryTestCase

from agent_factory import events, lessons, review, review_calibrate as rc, review_packet as rpk
from agent_factory.util import AFError
from test_review_record import DOCS_DIFF, SHA, URL, FakeGH, packet

NOW = datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc)


def all_events():
    out = []
    for b in events.buckets():
        out += events.read_bucket(b)
    return out


def kinds():
    return [e["kind"] for e in all_events()]


def stored(repo="o/r", number=12, tier="low", head=SHA, **extra):
    """Write a store doc directly, as `review record` would leave it, plus extra top-level keys."""
    from agent_factory import paths
    from agent_factory.util import write_json
    entry = {"pr": {"repo": repo, "number": number, "head_sha": head, "base": extra.pop("base", "main")},
             "risk": {"tier": tier, "floor": extra.pop("floor", "low"), "confidence": extra.pop("confidence", "high"),
                      "categories": [{"id": c} for c in extra.pop("cats", [])],
                      **({"experimental": extra.pop("experimental")} if "experimental" in extra else {})},
             "recorded_at": "2026-12-10T00:00:00Z"}
    doc = {"repo": repo, "number": number, "url": f"https://github.com/{repo}/pull/{number}", "latest": head,
           "heads": {head: entry}, "history": [{"head_sha": head, "tier": tier}], **extra}
    paths.ensure_layout()
    f = review.store_file(repo, number)
    f.parent.mkdir(parents=True, exist_ok=True)
    write_json(f, doc)
    return f


def doc(repo="o/r", number=12):
    return json.loads(review.store_file(repo, number).read_text())


class EventKindsTest(FactoryTestCase):
    def test_vcs_kinds_are_exactly_the_version_control_signals(self):
        self.assertEqual(events.VCS_KINDS, ("user_commit", "post_merge_fix", "check_failure",
                                            "third_party_comment", "user_review", "issue_outcome"))
        self.assertEqual(events.REVIEW_KINDS, ("review_classified", "review_override", "review_audit"))
        self.assertEqual(events.KINDS, events.CORE_KINDS + events.VCS_KINDS + events.REVIEW_KINDS)
        self.assertFalse(set(events.REVIEW_KINDS) & set(events.VCS_KINDS))

    def test_records_are_not_pending_for_the_brain_but_overrides_are(self):
        events.add_event("review_classified", "x")
        events.add_event("review_audit", "x")
        self.assertEqual(events.count_pending(events.buckets()), 0)
        events.add_event("review_override", "x")
        self.assertEqual([e["kind"] for e in events.pending(events.buckets())], ["review_override"])

    def test_event_add_cannot_write_review_kinds(self):
        r = self.cli("event", "add", "--kind", "review_audit", "--text", "fake", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(all_events(), [])


class RecordPhase3Test(FactoryTestCase):
    def test_real_record_logs_review_classified_once(self):
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        evs = [e for e in all_events() if e["kind"] == "review_classified"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["meta"]["tier"], "medium")
        self.assertEqual(evs[0]["meta"]["claimed_tier"], "low")
        self.assertEqual(evs[0]["meta"]["head_sha"], SHA)

    def test_dry_run_logs_nothing(self):
        review.record(packet(), URL, dry_run=True, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(all_events(), [])

    def test_label_changed_by_a_person_is_an_override_before_it_is_replaced(self):
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))  # medium (rule 5: no vcs level)
        gh = FakeGH(DOCS_DIFF, labels=["risk:high"])
        r = review.record(packet(), URL, gh=gh)
        ov = doc()["overrides"]
        self.assertEqual(len(ov), 1)
        self.assertEqual((ov[0]["from"], ov[0]["to"], ov[0]["direction"], ov[0]["source"]),
                         ("medium", "high", "up", "record"))
        self.assertTrue(any("override" in w for w in r["warnings"]))
        self.assertIn("review_override", kinds())
        # The label read for the override is the one set_label used: still one GET of the labels.
        gets = [c for c in gh.calls if c[0].startswith("repos/o/r/issues/12/labels?")]
        self.assertEqual(len(gets), 1)
        # The same override is not recorded twice.
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF, labels=["risk:high"]))
        self.assertEqual(len(doc()["overrides"]), 1)

    def test_no_override_on_first_record_or_unclear_labels(self):
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF, labels=["risk:high"]))
        self.assertNotIn("overrides", doc())
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF, labels=["risk:high", "risk:low"]))
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF, labels=[]))
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF, labels=["risk:urgent"]))
        self.assertNotIn("overrides", doc())

    def test_low_tier_is_sampled_for_audit_once(self):
        root = self.make_repo("r", remote="https://github.com/o/r.git")
        self.register(root, vcs_level="local")
        with mock.patch.object(rc, "audit_pick", return_value=True):
            r = review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
            self.assertEqual(r["tier"], "low")
            self.assertTrue(r["audit_sampled"])
            first = doc()["audit"]
            self.assertTrue(first["sampled"])
            self.assertTrue(doc()["heads"][SHA]["audit"]["sampled"])
            review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(doc()["audit"], first)
        self.assertEqual(kinds().count("review_audit"), 1)

    def test_medium_tier_is_never_sampled(self):
        with mock.patch.object(rc, "audit_pick", return_value=True):
            r = review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(r["tier"], "medium")
        self.assertFalse(r["audit_sampled"])
        self.assertNotIn("audit", doc())

    def test_audit_pick_is_deterministic_and_about_one_in_ten(self):
        picks = [n for n in range(1, 2001) if rc.audit_pick("o/r", n)]
        self.assertEqual(picks, [n for n in range(1, 2001) if rc.audit_pick("O/R", n)])
        self.assertTrue(150 <= len(picks) <= 250, len(picks))
        self.assertNotEqual(picks, [n for n in range(1, 2001) if rc.audit_pick("o/r", n, seed="other")])

    def test_experimental_tag_validates_and_never_changes_the_tier(self):
        p = packet()
        p["risk"]["experimental"] = "dependency_update"
        rpk.validate(p)
        report = {"floor": "low", "low_eligible": True, "warnings": [], "categories": [],
                  "policy": {"global_version": 1, "repo_policy": None}}
        self.assertEqual(rpk.apply_rules(p, report, "local", ci_green=True)["risk"]["tier"], "low")
        p["risk"]["experimental"] = "vibes"
        with self.assertRaisesRegex(AFError, "risk.experimental"):
            rpk.validate(p)


class SyncGH:
    def __init__(self, prs):
        self.prs, self.calls = prs, []

    def __call__(self, args, paginate=False):
        self.calls.append(list(args))
        assert "-X" not in args and "-f" not in args, args
        key = args[0]
        if key not in self.prs:
            raise AFError("gh api failed: HTTP 404")
        return json.dumps(self.prs[key])


def pr(state="open", labels=(), merged_at=None, merge_sha=None, head=SHA):
    return {"state": state, "labels": [{"name": n} for n in labels], "merged_at": merged_at,
            "merge_commit_sha": merge_sha, "head": {"sha": head}, "base": {"ref": "main"},
            "closed_at": merged_at if state == "closed" else None}


class SyncTest(FactoryTestCase):
    def test_override_merge_and_close_are_recorded_once(self):
        stored(number=12, tier="low")
        stored(number=13, tier="high")
        stored(number=14, tier="medium")
        gh = SyncGH({"repos/o/r/pulls/12": pr(labels=["risk:medium", "bug"]),
                     "repos/o/r/pulls/13": pr(state="closed", merged_at="2026-12-11T00:00:00Z", merge_sha="f" * 40),
                     "repos/o/r/pulls/14": pr(state="closed")})
        r = rc.sync(gh=gh, now=NOW)
        self.assertEqual(doc(number=12)["overrides"][0]["direction"], "up")
        self.assertEqual(doc(number=13)["merge"]["tier_at_merge"], "high")
        self.assertIn("closed", doc(number=14))
        self.assertTrue(any("override recorded" in l for l in r["lines"]), r["lines"])
        self.assertEqual(kinds().count("review_override"), 1)
        n = len(gh.calls)
        rc.sync(gh=gh, now=NOW)
        self.assertEqual(len(doc(number=12)["overrides"]), 1)
        self.assertEqual(len(gh.calls) - n, 2)  # merged PRs are not read again; closed ones are

    def test_reopened_pr_loses_its_closed_mark_and_can_merge(self):
        stored(number=12)
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(state="closed")}), now=NOW)
        self.assertIn("closed", doc())
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(state="closed", merged_at="2026-12-11T00:00:00Z",
                                                     merge_sha="f" * 40)}), now=NOW)
        self.assertIn("merge", doc())

    def test_own_unfinished_label_write_is_not_an_override(self):
        stored(number=12, tier="high", label_pending="high")
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(labels=["risk:low"])}), now=NOW)
        self.assertNotIn("overrides", doc())

    def test_sync_confirms_a_pending_label_then_reads_overrides_again(self):
        stored(number=12, tier="high", label_pending="high")
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(labels=["risk:high"])}), now=NOW)
        self.assertNotIn("label_pending", doc())
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(labels=["risk:low"])}), now=NOW)
        self.assertEqual(doc()["overrides"][0]["to"], "low")

    def test_closed_pr_is_not_read_after_30_days(self):
        stored(number=12, closed={"closed_at": "2026-10-01T00:00:00Z"})
        gh = SyncGH({})
        rc.sync(gh=gh, now=NOW)
        self.assertEqual(gh.calls, [])

    def test_failed_label_write_is_not_an_override_at_the_next_record(self):
        class Failing(FakeGH):
            def __call__(self, args, paginate=False):
                if "-X" in args and "labels" in args[0]:
                    raise AFError("gh api failed: HTTP 500")
                return super().__call__(args, paginate)
        with self.assertRaises(AFError):
            review.record(packet(), URL, gh=Failing(DOCS_DIFF, labels=["risk:high"]))
        self.assertEqual(doc()["label_pending"], "medium")
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF, labels=["risk:high"]))
        self.assertNotIn("overrides", doc())
        self.assertNotIn("label_pending", doc())

    def test_merge_at_an_unclassified_head_is_not_a_low_merge(self):
        stored(number=12, tier="low")
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(state="closed", merged_at="2026-12-11T00:00:00Z",
                                                     merge_sha="f" * 40, head="b" * 40)}), now=NOW)
        self.assertIsNone(doc()["merge"]["tier_at_merge"])
        self.assertEqual(rc.calibrate(now=NOW)["low_tier"]["merges"], 0)

    def test_read_failure_is_reported_and_others_continue(self):
        stored(number=12)
        stored(number=13)
        r = rc.sync(gh=SyncGH({"repos/o/r/pulls/13": pr(labels=["risk:high"])}), now=NOW)
        self.assertTrue(r["failed"])
        self.assertIn("overrides", doc(number=13))

    def test_untracked_repo_leaves_the_scan_open(self):
        stored(number=12)
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(state="closed", merged_at="2026-12-11T00:00:00Z",
                                                     merge_sha="f" * 40)}), now=NOW)
        scan = doc()["escape_scan"]
        self.assertFalse(scan["tracked"])
        self.assertFalse(scan["done"])
        self.assertEqual(rc.calibrate(now=NOW)["low_tier"]["untracked"], 1)


class EscapeScanTest(FactoryTestCase):
    """Reverts and quick fixes of a merged classified PR, found on main in the local clone."""

    T0 = int(datetime.datetime(2026, 12, 10, tzinfo=datetime.timezone.utc).timestamp())

    def git(self, *args, t=None):
        env = dict(os.environ)
        if t is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{t} +0000"
        env.update(GIT_AUTHOR_NAME="u", GIT_AUTHOR_EMAIL="u@x", GIT_COMMITTER_NAME="u", GIT_COMMITTER_EMAIL="u@x")
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def commit(self, path, text, msg, t):
        (self.root / path).write_text(text)
        self.git("add", path)
        self.git("commit", "-q", "-m", msg, t=t)
        return self.git("rev-parse", "HEAD")

    def setUp(self):
        super().setUp()
        self.root = self.make_repo("r", remote="https://github.com/o/r.git")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.commit("a.py", "1\n", "init", self.T0 - 86400)
        self.register(self.root, vcs_level="local")
        self.merge = self.commit("a.py", "2\n", "Add feature (#12)", self.T0)

    def merged_doc(self, tier="low"):
        stored(number=12, tier=tier, merge={"merged_at": "2026-12-10T00:00:00Z", "merge_commit_sha": self.merge,
                                            "head_sha": SHA, "tier_at_merge": tier})
        return doc()

    def test_quick_fix_and_revert_found_and_window_respected(self):
        self.commit("b.py", "x\n", "fix typo in docs", self.T0 + 3600)          # fix word, other file: not ours
        self.git("revert", "--no-edit", self.merge, t=self.T0 + 86400)
        fix = self.commit("a.py", "3\n", "fix crash in a", self.T0 + 2 * 86400)  # shares a.py
        self.commit("a.py", "9\n", "fix again", self.T0 + 9 * 86400)            # after the 7-day window
        res = rc.scan_escapes(self.merged_doc(), NOW)
        got = [(e["type"], e["sha"]) for e in res["escapes"]]
        self.assertEqual(got[0][0], "revert")
        self.assertEqual(got[1], ("fix", fix))
        self.assertEqual(len(got), 2)
        self.assertTrue(res["done"])

    def test_github_squashed_revert_is_a_revert(self):
        (self.root / "a.py").write_text("1\n")
        self.git("add", "a.py")
        self.git("commit", "-q", "-m", 'Revert "Add feature (#12)" (#13)', "-m", "Reverts o/r#12",
                 t=self.T0 + 86400)
        res = rc.scan_escapes(self.merged_doc(), NOW)
        self.assertEqual([e["type"] for e in res["escapes"]], ["revert"])

    def test_revert_merged_with_a_merge_commit_is_a_revert(self):
        self.git("checkout", "-q", "-b", "revert-12")
        self.git("revert", "--no-edit", self.merge, t=self.T0 + 3600)
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-q", "-m", "Merge pull request #13 from o/revert-12", "revert-12",
                 t=self.T0 + 7200)
        res = rc.scan_escapes(self.merged_doc(), NOW)
        self.assertEqual([e["type"] for e in res["escapes"]], ["revert"])

    def test_shared_lockfile_alone_is_not_a_fix(self):
        self.commit("package.json", "{}\n", "add deps", self.T0 - 100)
        self.merge = self.commit("package.json", '{"a": 1}\n', "Add dep (#12)", self.T0)
        self.commit("package.json", '{"a": 2}\n', "fix unrelated bug", self.T0 + 86400)
        self.commit("x.py", "x\n", 'Revert "something else"', self.T0 + 2 * 86400)
        res = rc.scan_escapes(self.merged_doc(), NOW)
        self.assertEqual(res["escapes"], [])

    def test_corrective_commit_naming_the_pr(self):
        self.commit("c.py", "x\n", "Fix regression from #12", self.T0 + 86400)
        res = rc.scan_escapes(self.merged_doc(), NOW)
        self.assertEqual([e["type"] for e in res["escapes"]], ["fix"])

    def test_window_still_open_is_not_done(self):
        res = rc.scan_escapes(self.merged_doc(), datetime.datetime(2026, 12, 12, tzinfo=datetime.timezone.utc))
        self.assertEqual(res["escapes"], [])
        self.assertFalse(res["done"])

    def test_sync_stores_escapes_and_calibrate_counts_them(self):
        self.git("revert", "--no-edit", self.merge, t=self.T0 + 86400)
        self.commit("z.py", "x\n", "later", self.T0 + 8 * 86400)
        stored(number=12, tier="low")
        rc.sync(gh=SyncGH({"repos/o/r/pulls/12": pr(state="closed", merged_at="2026-12-10T00:00:00Z",
                                                     merge_sha=self.merge)}), now=NOW)
        d = doc()
        self.assertEqual([e["type"] for e in d["escapes"]], ["revert"])
        self.assertTrue(d["escape_scan"]["done"])
        c = rc.calibrate(now=NOW)
        self.assertEqual((c["low_tier"]["merges"], c["low_tier"]["reverts"]), (1, 1))
        self.assertTrue(any("reverted" in t for t in c["tighten"]))
        rc.sync(gh=SyncGH({}), now=NOW)  # done: neither read nor scanned again
        self.assertEqual(len(doc()["escapes"]), 1)

    def test_vcs_level_off_is_not_tracked(self):
        self.cli("project", "set", "vcs.level=off", cwd=self.root)
        res = rc.scan_escapes(self.merged_doc(), NOW)
        self.assertFalse(res["tracked"])
        self.assertIn("vcs.level off", res["note"])


class AuditTest(FactoryTestCase):
    def test_only_sampled_prs_can_be_audited(self):
        stored(number=12)
        with self.assertRaisesRegex(AFError, "not in the audit sample"):
            rc.audit_record(URL, tier="low", max_finding="none")
        with self.assertRaisesRegex(AFError, "no stored classification"):
            rc.audit_record("https://github.com/o/r/pull/99", tier="low", max_finding="none")

    def test_result_from_a_fresh_packet(self):
        stored(number=12, audit={"sampled": True, "head_sha": SHA})
        self.assertEqual([i["status"] for i in rc.audit_list()], ["pending"])
        p = packet()
        p["risk"]["tier"] = "medium"
        p["concerns"] = [{"severity": "low", "text": "a"}, {"severity": "high", "text": "b"}]
        r = rc.audit_record(URL, packet=p)
        self.assertEqual((r["result"]["tier"], r["result"]["max_finding"], r["result"]["by"]),
                         ("medium", "high", "worker-risk"))
        self.assertTrue(r["result"]["high_finding"])
        self.assertEqual([i["status"] for i in rc.audit_list()], ["done"])
        self.assertIn("review_audit", kinds())
        c = rc.calibrate(now=NOW)
        self.assertEqual((c["audit"]["done"], c["audit"]["high_findings"]), (1, 1))
        self.assertFalse(c["audit"]["met"])

    def test_packet_for_an_older_head_is_refused_a_newer_one_warned(self):
        f = stored(number=12, audit={"sampled": True, "head_sha": SHA})
        d = json.loads(f.read_text())
        d["heads"]["e" * 40] = d["heads"][SHA]
        f.write_text(json.dumps(d))
        p = packet()
        p["pr"]["head_sha"] = "e" * 40
        with self.assertRaisesRegex(AFError, "older classified head"):
            rc.audit_record(URL, packet=p)
        p["pr"]["head_sha"] = "9" * 40
        r = rc.audit_record(URL, packet=p)
        self.assertTrue(any("newer than the classification" in w for w in r["warnings"]))

    def test_cli_lists_and_records(self):
        stored(number=12, audit={"sampled": True, "head_sha": SHA})
        out = self.cli("review", "audit").stdout
        self.assertIn("pending", out)
        out = self.cli("review", "audit", "--pr", URL, "--tier", "low", "--max-finding", "none").stdout
        self.assertIn("audit recorded", out)
        self.assertEqual(doc()["audit"]["result"]["by"], "user")


class CalibrateTest(FactoryTestCase):
    def test_empty_store_says_nothing_is_measured(self):
        c = rc.calibrate(now=NOW)
        self.assertEqual(c["classified"], 0)
        text = rc.format_calibrate(c)
        self.assertIn("nothing is measured", text)
        self.assertIn("0 of 30, too small to judge", text)
        self.assertNotRegex(text, r"(?<![0-9])0%")

    def test_small_sample_is_never_judged(self):
        stored(number=1, tier="low", overrides=[{"head_sha": SHA, "from": "low", "to": "high", "direction": "up"}])
        c = rc.calibrate(now=NOW)
        self.assertEqual(c["overrides"]["overridden"], 1)
        self.assertNotIn("met", c["overrides"])
        self.assertIn("1 of 30, too small to judge", rc.format_calibrate(c))

    def test_thirty_prs_are_judged(self):
        for n in range(1, 31):
            stored(number=n, tier="medium", cats=["auth"], confidence="low", floor="high",
                   **({"overrides": [{"head_sha": SHA, "from": "medium", "to": "low", "direction": "down"}]}
                      if n <= 4 else {}))
        c = rc.calibrate(now=NOW)
        self.assertAlmostEqual(c["overrides"]["rate"], 4 / 30)
        self.assertFalse(c["overrides"]["met"])
        self.assertEqual(c["overrides"]["by_category"]["auth"], {"up": 0, "down": 4})
        self.assertEqual(len(c["confidence"]["protected_low_confidence"]), 30)

    def low_merge(self, n, done=True, escapes=None):
        stored(number=n, tier="low", merge={"merged_at": "2026-12-01T00:00:00Z", "tier_at_merge": "low"},
               escape_scan={"done": done, "tracked": True}, **({"escapes": escapes} if escapes else {}))

    def test_unscanned_low_merges_are_not_evidence(self):
        for n in range(1, 31):
            self.low_merge(n, done=False)
        low = rc.calibrate(now=NOW)["low_tier"]
        self.assertEqual(low["too_small"], "0 of 30, too small to judge")
        self.assertNotIn("met", low)
        for n in range(1, 31):
            self.low_merge(n)
        self.assertTrue(rc.calibrate(now=NOW)["low_tier"]["met"])

    def test_one_escape_fails_the_low_criterion_at_any_n(self):
        self.low_merge(1, escapes=[{"type": "fix", "sha": "1" * 40}])
        low = rc.calibrate(now=NOW)["low_tier"]
        self.assertFalse(low["met"])
        self.assertIn("NOT met", rc.format_calibrate(rc.calibrate(now=NOW)))

    def test_experimental_classes_and_repeated_failures(self):
        for n in (1, 2):
            stored(number=n, tier="low", experimental="dependency_update",
                   overrides=[{"head_sha": SHA, "from": "low", "to": "medium", "direction": "up"}])
        c = rc.calibrate(now=NOW)
        self.assertEqual(c["experimental"]["dependency_update"]["prs"], 2)
        self.assertTrue(any(t.startswith("experimental:dependency_update: 2 repeated") for t in c["tighten"]))

    def test_cli_is_read_only(self):
        stored(number=12)
        before = sorted(p.name for p in (self.data / "reviews").iterdir())
        out = self.cli("review", "calibrate").stdout
        self.assertIn("classified: 1", out)
        self.assertEqual(sorted(p.name for p in (self.data / "reviews").iterdir()), before)
        self.assertEqual(all_events(), [])


class RelaxTest(FactoryTestCase):
    def evidence(self, n=30, **extra):
        for i in range(1, n + 1):
            stored(number=i, tier="low", experimental="refactor",
                   merge={"merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": "f" * 40, "head_sha": SHA,
                          "tier_at_merge": "low"},
                   escape_scan={"done": True, "tracked": True}, **extra)

    def test_global_floor_category_is_refused(self):
        with self.assertRaisesRegex(AFError, "global floor"):
            rc.relax("auth", "skip it")

    def test_unknown_scope_is_refused_by_name(self):
        with self.assertRaisesRegex(AFError, "unknown scope 'refactr'"):
            rc.relax("refactr", "x")

    def test_medium_tier_scope(self):
        for i in range(1, 31):
            stored(number=i, tier="medium",
                   merge={"merged_at": "2026-12-01T00:00:00Z", "tier_at_merge": "medium"},
                   escape_scan={"done": True, "tracked": True})
        r = rc.relax("medium", "merge medium without asking")
        self.assertEqual(lessons.get_lesson(r["lesson"])["loosens"], "skip-review")

    def test_merges_at_unclassified_heads_are_not_evidence(self):
        for i in range(1, 31):
            stored(number=i, tier="low", experimental="refactor",
                   merge={"merged_at": "2026-12-01T00:00:00Z", "tier_at_merge": None},
                   escape_scan={"done": True, "tracked": True})
        with self.assertRaisesRegex(AFError, "0 merges"):
            rc.relax("refactor", "x")

    def test_too_little_evidence_is_refused(self):
        self.evidence(n=5)
        with self.assertRaisesRegex(AFError, "5 classified PRs in refactor, need 30"):
            rc.relax("refactor", "a human skims refactors")
        self.assertEqual(lessons.list_lessons(all_projects=True), [])

    def test_an_escape_blocks_it(self):
        self.evidence()
        stored(number=31, tier="low", experimental="refactor", escapes=[{"type": "fix", "sha": "1" * 40}],
               merge={"merged_at": "2026-12-01T00:00:00Z", "tier_at_merge": "low"},
               escape_scan={"done": True, "tracked": True})
        with self.assertRaisesRegex(AFError, "escaped defect"):
            rc.relax("refactor", "a human skims refactors")

    def test_filed_as_proposed_skip_review_lesson_once(self):
        self.evidence()
        r = rc.relax("refactor", "a human skims refactors")
        l = lessons.get_lesson(r["lesson"])
        self.assertEqual((l["status"], l["loosens"], l["source"]), ("proposed", "skip-review", "inferred"))
        with self.assertRaisesRegex(AFError, "already filed"):
            rc.relax("refactor", "again")
        lessons.forget(r["lesson"])
        with self.assertRaisesRegex(AFError, "already filed"):
            rc.relax("refactor", "again")

    def test_loosens_forces_proposed_even_with_a_status(self):
        with self.assertRaisesRegex(AFError, "starts as proposed"):
            lessons.add_lesson("x", loosens="skip-review", status="active")


class RecordAuditAndLogTest(FactoryTestCase):
    """Dry run hides the audit pick (worker-risk runs it); a re-record of a head logs once."""

    def register_o_r(self):
        root = self.make_repo("r", remote="https://github.com/o/r.git")
        self.register(root, vcs_level="local")

    def test_dry_run_shows_no_audit_pick_but_the_real_record_does(self):
        self.register_o_r()
        with mock.patch.object(rc, "audit_pick", return_value=True):
            dry = review.record(packet(), URL, dry_run=True, gh=FakeGH(DOCS_DIFF))
            self.assertEqual(dry["tier"], "low")
            self.assertNotIn("audit_sampled", dry)
            self.assertNotIn("audit", review.format_record(dry).lower())
            self.assertNotIn("audit", json.dumps(dry).lower())
            self.assertNotIn("audit", dry["comment"].lower())
            self.assertFalse((self.data / "reviews").exists())
            self.assertEqual(kinds(), [])
            real = review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        self.assertTrue(real["audit_sampled"])
        self.assertIn("audit:", review.format_record(real))
        self.assertTrue(doc()["audit"]["sampled"])
        self.assertTrue(doc()["heads"][SHA]["audit"]["sampled"])
        self.assertEqual(kinds().count("review_audit"), 1)
        meta = [e for e in all_events() if e["kind"] == "review_classified"][0]["meta"]
        self.assertTrue(meta["audit_sampled"])

    def test_same_head_logs_review_classified_once_and_a_new_head_logs_again(self):
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(kinds().count("review_classified"), 1)
        # The store is unchanged by this: the same head is replaced and the history still grows.
        self.assertEqual([h["head_sha"] for h in doc()["history"]], [SHA, SHA])
        self.assertEqual(list(doc()["heads"]), [SHA])
        p2 = packet()
        p2["pr"]["head_sha"] = "c" * 40
        review.record(p2, URL, gh=FakeGH(DOCS_DIFF, head="c" * 40))
        self.assertEqual(kinds().count("review_classified"), 2)
        self.assertEqual([h["head_sha"] for h in doc()["history"]], [SHA, SHA, "c" * 40])
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))  # back to the first head: already held
        self.assertEqual(kinds().count("review_classified"), 2)


def merged_doc(n, tier, created, merged, repo="o/r", **extra):
    merge = {"merged_at": merged, "tier_at_merge": tier, **({"created_at": created} if created else {})}
    return stored(repo=repo, number=n, tier=tier or "low", merge=merge, **extra)


class LatencyTest(FactoryTestCase):
    def write_cache(self, entries):
        from agent_factory import review_backtest as rb
        from agent_factory.util import write_json
        for i, e in enumerate(entries, 1):
            write_json(rb.cache_file("x/y", i), {"repo": "x/y", "number": i, **e})

    def test_sync_stores_created_at_from_the_read_it_already_makes(self):
        stored(number=12, tier="low")
        body = pr(state="closed", merged_at="2026-12-11T00:00:00Z", merge_sha="f" * 40)
        body["created_at"] = "2026-12-10T00:00:00Z"
        gh = SyncGH({"repos/o/r/pulls/12": body})
        rc.sync(gh=gh, now=NOW)
        self.assertEqual(doc()["merge"]["created_at"], "2026-12-10T00:00:00Z")
        self.assertEqual(gh.calls, [["repos/o/r/pulls/12"]])

    def test_median_per_tier_from_creation_with_first_classification_fallback(self):
        merged_doc(1, "low", "2026-12-10T00:00:00Z", "2026-12-10T02:00:00Z")  # 2h from creation
        merged_doc(2, "low", "2026-12-10T00:00:00Z", "2026-12-10T10:00:00Z")  # 10h
        merged_doc(3, "low", None, "2026-12-10T10:00:00Z")  # classified 2026-12-10T00:00:00Z: 10h, fallback
        merged_doc(4, "high", "2026-12-08T00:00:00Z", "2026-12-10T00:00:00Z")  # 48h
        merged_doc(5, None, "2026-12-09T00:00:00Z", "2026-12-10T00:00:00Z")  # unclassified head: 24h
        c = rc.calibrate(now=NOW)
        low = c["latency"]["by_tier"]["low"]
        self.assertEqual((low["prs"], low["median_hours"]), (3, 10.0))
        self.assertEqual(low["sources"], {"created": 2, "first_classification": 1})
        self.assertEqual(c["latency"]["by_tier"]["high"]["median_hours"], 48.0)
        self.assertEqual(c["latency"]["by_tier"]["unclassified"]["median_hours"], 24.0)
        self.assertEqual(c["latency"]["by_tier"]["medium"]["prs"], 0)
        text = rc.format_calibrate(c)
        self.assertIn("low: 3 of 30, too small to judge (median so far 10.0h) [2 from creation, 1 from first "
                      "classification]", text)
        self.assertIn("unclassified: 1 of 30, too small to judge", text)
        json.dumps(c)

    def test_thirty_merges_in_a_tier_are_judged_against_the_baseline(self):
        entries = [{"merged": True, "created_at": "2026-11-01T00:00:00Z", "closed_at": "2026-11-01T20:00:00Z"},
                   {"merged": True, "created_at": "2026-11-01T00:00:00Z", "closed_at": "2026-11-02T04:00:00Z"},
                   {"merged": False, "created_at": "2026-11-01T00:00:00Z", "closed_at": "2026-11-05T00:00:00Z"}]
        self.write_cache(entries)  # merged ones took 20h and 28h: median 24h
        for n in range(1, 31):
            merged_doc(n, "low", "2026-12-10T00:00:00Z", "2026-12-10T05:00:00Z")
        c = rc.calibrate(now=NOW)
        self.assertEqual(c["latency"]["baseline"]["median_hours"], 24.0)
        self.assertEqual(c["latency"]["baseline"]["prs"], 2)
        low = c["latency"]["by_tier"]["low"]
        self.assertIsNone(low["too_small"])
        self.assertTrue(low["lower_than_baseline"])
        text = rc.format_calibrate(c)
        self.assertIn("low: median 5.0h over 30 PRs", text)
        self.assertIn("lower than baseline", text)
        self.assertIn("baseline: median 24.0h over 2 merged PRs", text)

    def test_baseline_is_unavailable_without_creation_times_in_the_cache(self):
        merged_doc(1, "low", "2026-12-10T00:00:00Z", "2026-12-10T05:00:00Z")
        c = rc.calibrate(now=NOW)
        self.assertFalse(c["latency"]["baseline"]["available"])
        self.assertIn("baseline not available: no offline backtest cache", rc.format_calibrate(c))
        self.write_cache([{"merged": True, "closed_at": "2026-11-01T20:00:00Z"}])  # an older cache entry
        text = rc.format_calibrate(rc.calibrate(now=NOW))
        self.assertIn("baseline not available: the offline backtest cache holds 1 PRs but none with a creation "
                      "time", text)
        self.assertNotIn("than baseline", text)

    def test_no_merges_says_so(self):
        text = rc.format_calibrate(rc.calibrate(now=NOW))
        self.assertIn("no merges recorded yet", text)


class BreakdownTest(FactoryTestCase):
    def test_overrides_low_merges_and_escapes_by_project_and_category(self):
        root = self.make_repo("r", remote="https://github.com/o/r.git")
        key = self.register(root, vcs_level="local")
        self.assertEqual(rc.project_for("o/r"), key)
        up = [{"head_sha": SHA, "from": "low", "to": "high", "direction": "up"}]
        down = [{"head_sha": SHA, "from": "high", "to": "low", "direction": "down"}]
        stored(repo="o/r", number=1, tier="low", cats=["auth"], overrides=up)
        stored(repo="o/r", number=2, tier="high", cats=["auth", "secrets"], overrides=down)
        merged_doc(3, "low", None, "2026-12-10T00:00:00Z", repo="o/r",
                   escapes=[{"type": "revert", "sha": "1" * 40}, {"type": "fix", "sha": "2" * 40}])
        merged_doc(4, "low", None, "2026-12-10T00:00:00Z", repo="p/q", cats=["auth"])
        c = rc.calibrate(now=NOW)
        bp, bc = c["breakdown"]["by_project"], c["breakdown"]["by_category"]
        self.assertEqual(sorted(bp), sorted([key, "p/q"]))  # an unregistered repo is shown as itself
        self.assertEqual(bp[key]["prs"], 3)
        self.assertEqual(bp[key]["overrides"], {"up": 1, "down": 1})
        self.assertEqual(bp[key]["low_merges"], 1)
        self.assertEqual(bp[key]["escapes"], {"prs": 1, "reverts": 1, "fixes": 1})
        self.assertEqual(bp[key]["low_escapes"], 1)
        self.assertEqual(bp["p/q"]["low_merges"], 1)
        self.assertEqual(bc["auth"]["prs"], 3)
        self.assertEqual(bc["auth"]["overrides"], {"up": 1, "down": 1})
        self.assertEqual(bc["secrets"]["overrides"], {"up": 0, "down": 1})
        self.assertEqual(bc["none"]["low_merges"], 1)  # PR 3 has no category
        self.assertEqual(bc["none"]["escapes"]["prs"], 1)
        # The existing override-by-category key keeps its shape.
        self.assertEqual(c["overrides"]["by_category"]["auth"], {"up": 1, "down": 1})
        text = rc.format_calibrate(c)
        self.assertIn(f"project {key}: 3 PRs, overrides up 1/down 1, low merges 1, escapes 1 (1 low)", text)
        self.assertIn("category none: 1 PRs", text)
        self.assertIn("category secrets: 1 PRs", text)
        json.dumps(c)


class RetryAndCacheTest(FactoryTestCase):
    def test_failed_label_write_then_retry_logs_review_classified_once_in_total(self):
        class Failing(FakeGH):
            def __call__(self, args, paginate=False):
                if "-X" in args and self._path(args).startswith("repos/o/r/issues/12/labels"):
                    raise AFError("gh api failed: HTTP 502")
                return super().__call__(args, paginate)
        with self.assertRaises(AFError):
            review.record(packet(), URL, gh=Failing(DOCS_DIFF))
        self.assertEqual(kinds().count("review_classified"), 1)  # the head was stored, so it was logged
        review.record(packet(), URL, gh=FakeGH(DOCS_DIFF))
        self.assertEqual(kinds().count("review_classified"), 1)

    def test_fetch_pr_caches_created_at_without_an_extra_call(self):
        from agent_factory import review_backtest as rb
        calls = []

        def gh(args, paginate=False):
            calls.append(list(args))
            if any("contents/" in a for a in args):
                raise AFError("gh api failed: HTTP 404: Not Found")
            return "diff --git a/x b/x\n"
        entry = rb.fetch_pr(gh, "o/r", {"number": 5, "created_at": "2026-11-01T00:00:00Z",
                                         "closed_at": "2026-11-02T00:00:00Z", "merged_at": "2026-11-02T00:00:00Z",
                                         "base": {"ref": "main", "sha": "b" * 40}, "head": {"sha": "c" * 40}})
        self.assertEqual(entry["created_at"], "2026-11-01T00:00:00Z")
        self.assertEqual(len(calls), 2)  # the diff and the repo policy, as before

    def test_empty_breakdown_says_none(self):
        text = rc.format_calibrate(rc.calibrate(now=NOW))
        self.assertIn("overrides up/down; low merges; PRs with escaped defects, of which low merges):\n  none", text)

    def test_merges_with_no_start_or_end_time_are_counted_and_printed(self):
        merged_doc(1, "low", None, None)
        c = rc.calibrate(now=NOW)
        self.assertEqual(c["latency"]["skipped"], 1)
        self.assertIn("1 merges have no creation or classification time and are left out", rc.format_calibrate(c))
