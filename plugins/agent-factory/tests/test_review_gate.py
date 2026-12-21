"""Phase 4: the merge gate, its ticket and the guard's ticketed lead merge.
GitHub is a fake; nothing here touches a real PR or merges anything."""
import datetime
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from helpers import FactoryTestCase
from test_guard import GuardTestCase
from test_review_calibrate import stored
from test_review_policy import diff_for
from test_review_record import AUTH_DIFF, DOCS_DIFF, FakeGH, packet

from agent_factory import lessons, paths, prs, projects, review, review_calibrate as rc, review_ci, review_gate as rg
from agent_factory.util import AFError, write_json

SHA = "a" * 40
OTHER = "b" * 40
TIP = "c" * 40
URL = "https://github.com/o/r/pull/12"
MERGE = f"gh pr merge {URL} --match-head-commit {SHA} --merge"


class GateGH:
    """Answers the gate's read-only calls."""

    def __init__(self, head=SHA, state="open", draft=False, mergeable="clean", ci="green", unresolved=0,
                 others=None):
        self.head, self.state, self.draft, self.mergeable, self.ci, self.unresolved = (
            head, state, draft, mergeable, ci, unresolved)
        self.others = others or {}  # number -> pull request JSON, for the other stored PRs the sync reads
        self.calls = []

    def __call__(self, args, paginate=False):
        self.calls.append(list(args))
        path = args[0]
        if path == "repos/o/r/pulls/12":
            return json.dumps({"state": self.state, "draft": self.draft, "merged": False,
                               "mergeable_state": self.mergeable, "head": {"sha": self.head},
                               "base": {"ref": "main"}})
        if path == "repos/o/r/git/ref/heads/main":
            return json.dumps({"ref": "refs/heads/main", "object": {"type": "commit", "sha": TIP}})
        if path == "-H" and args[-1] == "repos/o/r/pulls/12":
            return diff_for("README.md", ["hi"])
        url = urlsplit(args[-1])
        if (path == "-H" and url.path == "repos/o/r/contents/.agents/review-policy.json"
                and parse_qs(url.query) == {"ref": [TIP]}):
            raise AFError("gh api failed: HTTP 404")
        m = re.fullmatch(r"repos/o/r/pulls/(\d+)", path)
        if m:  # the repo-scoped sync reads every stored PR that isn't merged yet
            if int(m.group(1)) not in self.others:
                raise AFError("gh api failed: HTTP 404")
            return json.dumps(self.others[int(m.group(1))])
        if path == "repos/o/r":
            return json.dumps({"allow_merge_commit": True, "allow_squash_merge": True})
        if path.startswith(f"repos/o/r/commits/{self.head}/check-runs"):
            ok = self.ci == "green"
            return json.dumps({"total_count": 1, "check_runs": [
                {"status": "completed", "conclusion": "success" if ok else "failure"}]})
        if path == f"repos/o/r/commits/{self.head}/status":
            return json.dumps({"total_count": 0, "state": "pending"})
        if path == "graphql":
            nodes = [{"isResolved": False}] * self.unresolved + [{"isResolved": True}]
            return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {
                "totalCount": len(nodes), "nodes": nodes}}}}})
        raise AssertionError(f"unexpected gh call: {args}")

    def writes(self):
        return [c for c in self.calls if "-X" in c or "--method" in c]


def track(url=URL):
    paths.ensure_layout()
    write_json(prs.store_path(), {"tracked": {"o/r#12": {"url": url}}})


class GateCase(FactoryTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.make_repo(remote="git@github.com:o/r.git")
        self.key = self.register(self.root)
        track()

    def gate(self, fetch=lambda root: None, now="2026-12-20T00:00:00Z", **gh):
        g = GateGH(**gh)
        r = rg.gate(URL, gh=g, now=now, fetch=fetch)
        self.assertEqual(g.writes(), [], "the gate never writes to GitHub")
        return r


class GateTest(GateCase):
    def test_low_tier_with_everything_green_gets_a_ticket(self):
        stored(tier="low")
        r = self.gate()
        self.assertTrue(r["allowed"], r["reasons"])
        self.assertEqual(r["command"], MERGE)
        self.assertEqual(r["ticket"]["base"], "main")
        self.assertEqual(r["ticket"]["base_sha"], TIP)
        t = json.loads(rg.ticket_file("o/r", 12).read_text())
        self.assertEqual((t["head_sha"], t["number"], t["expires_at"]), (SHA, 12, "2026-12-20T00:15:00Z"))
        doc = json.loads(review.store_file("o/r", 12).read_text())
        self.assertEqual(doc["agent_merge"]["head_sha"], SHA)

    def test_ticket_write_failure_restores_record_and_leaves_no_ticket(self):
        record = stored(tier="low", agent_merge={"head_sha": OTHER, "tier": "medium"})
        previous = record.read_bytes()
        target = rg.ticket_file("o/r", 12)

        def fail_after_write(path, data):
            write_json(path, data)
            if path == target:
                self.assertEqual(json.loads(record.read_text())["agent_merge"]["head_sha"], SHA)
                raise OSError("ticket write failed")

        with mock.patch.object(rg, "write_json", fail_after_write), self.assertRaisesRegex(OSError, "ticket write"):
            self.gate()
        self.assertFalse(target.exists())
        self.assertEqual(record.read_bytes(), previous)

    def test_untracked_pr_waits_for_the_user(self):
        write_json(prs.store_path(), {"tracked": {}})
        stored(tier="low")
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertTrue(any("not a factory pull request" in x for x in r["reasons"]))
        self.assertFalse(rg.ticket_file("o/r", 12).exists())

    def test_medium_waits_by_default(self):
        stored(tier="medium")
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertIn("Juan", rg.format_gate(r))
        self.assertNotIn("command", r)

    def test_legacy_medium_setting_still_allows_only_low(self):
        projects.set_field(self.key, "auto_merge", "medium")
        stored(tier="medium")
        r = self.gate()
        self.assertEqual(r["allowed_tiers"], ["low"])
        self.assertFalse(r["allowed"])
        self.assertFalse(rg.ticket_file("o/r", 12).exists())
        stored(tier="low")
        self.assertTrue(self.gate()["allowed"])

    def test_even_an_accepted_relaxation_cannot_authorize_medium(self):
        stored(tier="medium")
        lid = lessons.add_lesson(f"{rc.RELAX_PREFIX} (medium): merge medium", why="evidence", scope="user",
                                 roles=("lead-eng",), source="inferred", loosens="skip-review")
        self.assertFalse(self.gate()["allowed"], "a proposed relaxation is not authority")
        lessons.accept(lid)
        self.assertFalse(self.gate()["allowed"])
        self.assertFalse(rg.ticket_file("o/r", 12).exists())

    def test_a_lesson_a_role_could_add_is_not_a_relaxation(self):
        stored(tier="medium")
        lessons.add_lesson(f"{rc.RELAX_PREFIX} (medium): merge medium", why="x", scope="user",
                           roles=("lead-eng",), source="stated")  # active, but loosens nothing
        self.assertFalse(self.gate()["allowed"])

    def test_protected_or_missing_classification_never_gets_a_low_ticket(self):
        for extra in ({"cats": ["review-policy"]}, {"floor": "high"}, {"heads": {}}):
            with self.subTest(extra=extra):
                stored(tier="low", **extra)
                self.assertFalse(self.gate()["allowed"])
                self.assertFalse(rg.ticket_file("o/r", 12).exists())

    def test_reverted_agent_merge_at_medium_trips(self):
        stored(repo="o/r", number=7, tier="medium", merge={"tier_at_merge": "medium", "by_agent": True},
               escapes=[{"type": "revert", "sha": "c" * 40, "detected_at": "2000-01-01T00:00:00Z"}])
        self.assertTrue(rg.tripwires("o/r", None))

    def test_high_and_critical_always_wait(self):
        projects.set_field(self.key, "auto_merge", "medium")
        for tier in ("high", "critical"):
            with self.subTest(tier=tier):
                stored(tier=tier)
                self.assertFalse(self.gate()["allowed"])

    def test_off_blocks_everything(self):
        projects.set_field(self.key, "auto_merge", "off")
        stored(tier="low")
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertTrue(any("auto-merge is off" in x for x in r["reasons"]))

    def test_classification_must_be_for_the_current_head(self):
        stored(tier="low", head=OTHER)
        self.assertFalse(self.gate()["allowed"])
        stored(tier="low", stale={"head_sha": SHA})
        self.assertFalse(self.gate()["allowed"])

    def test_unclassified_pr_waits(self):
        r = self.gate()
        self.assertTrue(any("no stored classification" in x for x in r["reasons"]))

    def test_each_failed_condition_is_reported(self):
        stored(tier="low")
        cases = {"draft": {"draft": True}, "closed": {"state": "closed"}, "merge state": {"mergeable": "blocked"},
                 "CI is not green": {"ci": "red"}, "unresolved": {"unresolved": 2}}
        for want, gh in cases.items():
            with self.subTest(want=want):
                r = self.gate(**gh)
                self.assertFalse(r["allowed"])
                self.assertTrue(any(want in x for x in r["reasons"]), r["reasons"])

    def test_high_concern_blocks(self):
        f = stored(tier="low")
        doc = json.loads(f.read_text())
        doc["heads"][SHA]["concerns"] = [{"severity": "high", "text": "x"}]
        write_json(f, doc)
        self.assertFalse(self.gate()["allowed"])

    def test_pending_audit_blocks_until_recorded(self):
        stored(tier="low", audit={"sampled": True, "head_sha": SHA})
        r = self.gate()
        self.assertTrue(any("10% audit" in x for x in r["reasons"]))

    def test_tripwire_stops_agent_merges_until_the_user_sets_auto_merge_again(self):
        stored(repo="o/r", number=7, tier="low", merge={"tier_at_merge": "low", "head_sha": SHA},
               escapes=[{"type": "revert", "sha": "c" * 40, "detected_at": "2000-01-01T00:00:00Z"}])
        stored(tier="low")
        r = self.gate()
        self.assertTrue(any("tripwire" in x for x in r["reasons"]), r["reasons"])
        projects.set_field(self.key, "auto_merge", "low")  # set_at is now, after the revert was detected
        self.assertTrue(self.gate()["allowed"])


def merged_pr(sha, head, at):
    return {"state": "closed", "merged": True, "merged_at": at, "merge_commit_sha": sha, "labels": [],
            "head": {"sha": head}, "base": {"ref": "main"}, "closed_at": at}


class GateRefreshTest(GateCase):
    """The gate fetches the clone and runs the repo-scoped sync before it reads tripwires, and fails closed."""

    def agent_merge_doc(self, merge=None, **extra):
        # What the gate leaves for a merged PR before any sync: agent_merge only, no merge, no escapes.
        return stored(number=7, tier="low", head=OTHER, agent_merge={"head_sha": OTHER, "tier": "low"},
                      **({"merge": merge} if merge else {}), **extra)

    def test_failed_fetch_waits_with_the_reason(self):
        stored(tier="low")
        r = self.gate(fetch=lambda root: "could not resolve host")
        self.assertFalse(r["allowed"])
        self.assertTrue(any("could not fetch the project's clone (could not resolve host)" in x
                            and "can't be seen" in x for x in r["reasons"]), r["reasons"])
        self.assertFalse(rg.ticket_file("o/r", 12).exists())

    def test_the_real_fetch_fails_closed_without_an_origin_remote(self):
        subprocess.run(["git", "-C", str(self.root), "remote", "remove", "origin"], check=True)
        stored(tier="low")
        r = self.gate(fetch=rg._fetch_clone)
        self.assertTrue(any("no origin remote" in x for x in r["reasons"]), r["reasons"])

    def test_failed_sync_waits_with_the_reason(self):
        stored(tier="low")
        self.agent_merge_doc()  # GitHub (the fake) can't answer for PR 7
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertTrue(any("review sync failed" in x and "o/r#7" in x for x in r["reasons"]), r["reasons"])

    def test_sync_crash_waits(self):
        stored(tier="low")
        with mock.patch.object(rc, "sync", side_effect=OSError("disk full")):
            r = self.gate()
        self.assertTrue(any("could not refresh" in x and "disk full" in x for x in r["reasons"]), r["reasons"])

    def test_missing_clone_waits(self):
        stored(tier="low")
        shutil.rmtree(self.root)
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertTrue(any("clone is missing" in x for x in r["reasons"]), r["reasons"])

    def test_no_registered_project_waits(self):
        def down(args, paginate=False):
            raise AFError("gh api failed: HTTP 404")
        url = "https://github.com/p/q/pull/3"
        write_json(prs.store_path(), {"tracked": {"p/q#3": {"url": url}}})
        r = rg.gate(url, gh=down, now="2026-12-20T00:00:00Z", fetch=lambda root: None)
        self.assertFalse(r["allowed"])
        self.assertTrue(any("no registered project for p/q" in x for x in r["reasons"]), r["reasons"])

    def merged_in_window(self, merged_at):
        return self.agent_merge_doc(merge={"merged_at": merged_at, "merge_commit_sha": "d" * 40,
                                           "head_sha": OTHER, "tier_at_merge": "low", "by_agent": True})

    def test_untracked_agent_merge_inside_its_window_waits(self):
        projects.set_field(self.key, "vcs.level", "off")
        stored(tier="low")
        self.merged_in_window("2026-12-18T00:00:00Z")
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertTrue(any("escaped defects aren't tracked for o/r#7" in x and "vcs.level off" in x
                            for x in r["reasons"]), r["reasons"])

    def test_a_finished_but_untracked_scan_inside_the_window_waits(self):
        # No merge commit recorded: scan_escapes says done and not tracked, which must not pass silently.
        stored(tier="low")
        self.agent_merge_doc(merge={"merged_at": "2026-12-18T00:00:00Z", "head_sha": OTHER,
                                    "tier_at_merge": "low", "by_agent": True})
        r = self.gate()
        self.assertTrue(any("aren't tracked for o/r#7" in x and "no merge commit" in x
                            for x in r["reasons"]), r["reasons"])

    def test_merge_commit_missing_from_the_clone_inside_the_window_waits(self):
        projects.set_field(self.key, "vcs.level", "local")
        stored(tier="low")
        self.merged_in_window("2026-12-18T00:00:00Z")  # its merge commit isn't in the clone
        r = self.gate()
        self.assertFalse(r["allowed"])
        self.assertEqual(sum("o/r#7" in x for x in r["reasons"]), 1, r["reasons"])
        self.assertTrue(any("isn't on the clone's default branch" in x for x in r["reasons"]), r["reasons"])

    def test_the_same_merge_past_its_window_does_not_block(self):
        projects.set_field(self.key, "vcs.level", "local")
        stored(tier="low")
        self.merged_in_window("2026-12-01T00:00:00Z")
        r = self.gate()
        self.assertTrue(r["allowed"], r["reasons"])

    def fetch_env(self, **env):
        """The environment _fetch_clone hands to git fetch, with the user's ssh settings cleared first."""
        seen = {}
        real = subprocess.run

        def fake_run(cmd, **kw):
            if "fetch" not in cmd:
                return real(cmd, **kw)
            seen.update(cmd=cmd, env=kw["env"])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **env}):
            for k in ("GIT_SSH_COMMAND", "GIT_SSH"):
                if k not in env:
                    os.environ.pop(k, None)
            with mock.patch.object(rg.subprocess, "run", fake_run):
                self.assertIsNone(rg._fetch_clone(self.root))
        self.assertEqual(seen["cmd"][-2:], ["fetch", "--quiet"])
        self.assertEqual(seen["env"]["GIT_TERMINAL_PROMPT"], "0")
        return seen["env"]

    def test_the_fetch_is_non_interactive_and_ssh_is_batch_mode_by_default(self):
        self.assertEqual(self.fetch_env()["GIT_SSH_COMMAND"], "ssh -o BatchMode=yes")

    def test_the_fetch_leaves_a_users_ssh_settings_alone(self):
        self.assertEqual(self.fetch_env(GIT_SSH_COMMAND="my-ssh")["GIT_SSH_COMMAND"], "my-ssh")
        self.assertNotIn("GIT_SSH_COMMAND", self.fetch_env(GIT_SSH="/bin/my-ssh"))
        subprocess.run(["git", "-C", str(self.root), "config", "core.sshCommand", "my-ssh -i key"], check=True)
        self.assertNotIn("GIT_SSH_COMMAND", self.fetch_env())

    def test_a_real_fetch_from_a_missing_origin_returns_an_error(self):
        subprocess.run(["git", "-C", str(self.root), "remote", "set-url", "origin",
                        str(self.tmp / "no-such-origin")], check=True)
        err = rg._fetch_clone(self.root)
        self.assertIsNotNone(err)
        self.assertIn("git fetch failed", err)

    def test_a_gate_already_waiting_skips_the_refresh(self):
        write_json(prs.store_path(), {"tracked": {}})
        calls = []
        r = self.gate(fetch=lambda root: calls.append(root))
        self.assertFalse(r["allowed"])
        self.assertEqual(calls, [])

    def test_untracked_merge_past_its_window_does_not_block(self):
        projects.set_field(self.key, "vcs.level", "off")
        stored(tier="low")
        self.merged_in_window("2026-12-01T00:00:00Z")
        r = self.gate()
        self.assertFalse(any("aren't tracked" in x for x in r["reasons"]), r["reasons"])
        self.assertTrue(r["allowed"], r["reasons"])

    def test_untracked_medium_merge_by_a_person_does_not_block(self):
        projects.set_field(self.key, "vcs.level", "off")
        stored(tier="low")
        stored(number=7, tier="medium", merge={"merged_at": "2026-12-18T00:00:00Z", "merge_commit_sha": "d" * 40,
                                               "head_sha": OTHER, "tier_at_merge": "medium", "by_agent": False})
        self.assertTrue(self.gate()["allowed"])


class GateRevertTest(FactoryTestCase):
    """A real throwaway origin and clone: a revert of an agent merge blocks the next gate with no manual sync."""

    T0 = int(datetime.datetime(2026, 12, 18, tzinfo=datetime.timezone.utc).timestamp())

    def git(self, root, *args, t=None):
        env = dict(os.environ)
        if t is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{t} +0000"
        env.update(GIT_AUTHOR_NAME="u", GIT_AUTHOR_EMAIL="u@x", GIT_COMMITTER_NAME="u", GIT_COMMITTER_EMAIL="u@x")
        return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def commit(self, path, text, msg, t):
        (self.seed / path).write_text(text)
        self.git(self.seed, "add", path)
        self.git(self.seed, "commit", "-q", "-m", msg, t=t)
        return self.git(self.seed, "rev-parse", "HEAD")

    def setUp(self):
        super().setUp()
        # The bare origin's path ends in o/r.git, so the registered clone resolves to the repo o/r.
        self.origin = self.tmp / "o" / "r.git"
        self.origin.parent.mkdir()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.seed = self.tmp / "seed"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.seed)], check=True)
        self.git(self.seed, "remote", "add", "origin", str(self.origin))
        self.commit("a.py", "1\n", "init", self.T0 - 86400)
        self.merge = self.commit("a.py", "2\n", "Add feature (#7)", self.T0)
        self.git(self.seed, "push", "-q", "origin", "main")
        self.clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True)
        self.key = self.register(self.clone, vcs_level="local")
        track()
        # PR 7 was merged by the gate's ticket; nothing has recorded the merge, as in the real failure.
        stored(number=7, tier="low", head=OTHER, agent_merge={"head_sha": OTHER, "tier": "low"})
        stored(tier="low")

    def gate(self, fetch="real", **gh):
        g = GateGH(others={7: merged_pr(self.merge, OTHER, "2026-12-18T00:00:00Z")}, **gh)
        r = rg.gate(URL, gh=g, now="2026-12-20T00:00:00Z", **({} if fetch == "real" else {"fetch": fetch}))
        self.assertEqual(g.writes(), [])
        return r

    def revert_on_origin(self):
        self.git(self.seed, "revert", "--no-edit", self.merge, t=self.T0 + 3600)
        self.git(self.seed, "push", "-q", "origin", "main")

    def test_clean_history_passes_and_records_the_merge(self):
        r = self.gate()
        self.assertTrue(r["allowed"], r["reasons"])
        d = json.loads(review.store_file("o/r", 7).read_text())
        self.assertTrue(d["merge"]["by_agent"])
        self.assertTrue(d["escape_scan"]["tracked"])

    def test_a_revert_only_on_the_origin_is_fetched_and_blocks_the_next_agent_merge(self):
        self.revert_on_origin()  # the clone's own refs are behind
        self.assertNotIn("Revert", self.git(self.clone, "log", "--format=%s", "main"))
        r = self.gate()
        self.assertFalse(r["allowed"], "a revert of an agent merge must stop the next one")
        self.assertTrue(any("tripwire" in x and "o/r#7" in x and "was reverted" in x for x in r["reasons"]),
                        r["reasons"])
        self.assertFalse(rg.ticket_file("o/r", 12).exists())
        d = json.loads(review.store_file("o/r", 7).read_text())
        self.assertEqual([e["type"] for e in d["escapes"]], ["revert"])

    def test_a_merge_commit_only_on_a_side_branch_waits(self):
        self.git(self.clone, "checkout", "-q", "-b", "side")
        (self.clone / "s.py").write_text("x\n")
        self.git(self.clone, "add", "s.py")
        self.git(self.clone, "commit", "-q", "-m", "side work", t=self.T0)
        side = self.git(self.clone, "rev-parse", "HEAD")
        self.git(self.clone, "checkout", "-q", "main")
        stored(number=7, tier="low", head=OTHER, agent_merge={"head_sha": OTHER, "tier": "low"},
               merge={"merged_at": "2026-12-18T00:00:00Z", "merge_commit_sha": side, "head_sha": OTHER,
                      "tier_at_merge": "low", "by_agent": True})
        r = self.gate(fetch=lambda root: None)
        self.assertFalse(r["allowed"])
        self.assertTrue(any("o/r#7 isn't on the clone's default branch" in x for x in r["reasons"]), r["reasons"])

    def test_a_revert_already_in_the_clone_blocks_with_an_injected_fetch(self):
        self.revert_on_origin()
        self.git(self.clone, "pull", "-q", "origin", "main")
        r = self.gate(fetch=lambda root: None)
        self.assertTrue(any("tripwire" in x and "o/r#7" in x for x in r["reasons"]), r["reasons"])



class CIGateGH(FakeGH):
    """An open same-repo PR, green CI, no tripwires or unresolved threads."""
    def __call__(self, args, paginate=False):
        path = args[0]
        if path == "repos/o/r/pulls/12":
            pr = json.loads(super().__call__(args))
            pr["mergeable_state"] = "clean"
            pr["head"]["repo"] = {"full_name": "o/r"}
            pr["base"]["repo"] = {"default_branch": "main"}
            return json.dumps(pr)
        if path.startswith("repos/o/r/actions/runs?"):
            return '{"workflow_runs": []}'
        if path.startswith("repos/o/r/issues?labels="):
            return "[]"
        if path == "graphql":
            return GateGH()(args)
        return super().__call__(args, paginate=paginate)


class CIGateTest(FactoryTestCase):
    def test_legacy_medium_mode_merges_only_unprotected_low(self):
        for diff, claimed, tier, action in ((DOCS_DIFF, "low", "low", "merge"),
                                            (DOCS_DIFF, "medium", "medium", "none"),
                                            (AUTH_DIFF, "low", "high", "none")):
            with self.subTest(tier=tier):
                p = packet()
                p["pr"]["base"] = "main"
                p["risk"]["tier"] = claimed
                write_json(self.tmp / "review.json", {"schema": 1, **p["pr"], "packet": p,
                                                       "security": {"ran": True, "complete": True}})
                r = review_ci.gate("o/r", 12, "review.yml", mode="medium", gh=CIGateGH(diff),
                                   artifact=self.tmp, workdir=self.tmp)
                self.assertEqual((r["tier"], r["action"]), (tier, action), r["reasons"])
                self.assertEqual(f"label added: {review_ci.AUTO_LABEL}" in r["writes"], action == "merge")
                if action == "none":
                    self.assertIn("Juan", r["comment"])


class TicketTest(GateCase):
    def ticket(self, head=SHA, expires="2026-12-20T00:15:00Z", base="main"):
        stored(head=head)
        rg.tickets_dir().mkdir(parents=True, exist_ok=True)
        write_json(rg.ticket_file("o/r", 12), {"repo": "o/r", "number": 12, "head_sha": head, "tier": "low",
                                               "base": base, "base_sha": TIP,
                                               "issued_at": "2026-12-20T00:00:00Z", "expires_at": expires})

    def test_matching_fresh_ticket(self):
        self.ticket()

        def api(args, paginate, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 7)
            return GateGH()(args, paginate)

        with mock.patch.object(prs, "_gh", api):
            self.assertIsNone(rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:05:00Z"))
        self.ticket(base=None)
        self.assertIn("run the gate again", rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:05:00Z"))

    def test_ticket_needs_base_sha_and_survives_only_if_unchanged(self):
        target = rg.ticket_file("o/r", 12)
        self.ticket()
        data = json.loads(target.read_text())
        del data["base_sha"]
        write_json(target, data)
        now = "2026-12-20T00:05:00Z"
        self.assertIn("run the gate again", rg.check_ticket("o/r", 12, SHA, now=now))
        for replaced in (True, False):
            with self.subTest(replaced=replaced):
                self.ticket()

                def api(args, paginate, timeout):
                    if args[0] == "-H":
                        if replaced:
                            self.ticket(head=OTHER)
                        else:
                            target.unlink()
                    return GateGH()(args, paginate)

                with mock.patch.object(prs, "_gh", api):
                    self.assertIn("revoked or replaced", rg.check_ticket("o/r", 12, SHA, now=now))

    def test_deadline_includes_the_last_response(self):
        self.ticket()
        clock = [0]

        def api(args, paginate, timeout):
            if args[0] == "-H":
                clock[0] += rg.RECHECK_SECONDS + 1
                return "{}"
            return GateGH()(args, paginate)

        with mock.patch.object(prs, "_gh", api), mock.patch.object(rg, "monotonic", lambda: clock[0]):
            self.assertIn("deadline", rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:05:00Z"))

    def test_interrupted_gate_revokes_earlier_ticket(self):
        self.ticket()
        with mock.patch.object(prs, "tracked", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.gate()
        self.assertFalse(rg.ticket_file("o/r", 12).exists())

    def test_same_head_reclassified_after_ticket(self):
        stored(tier="low")
        self.assertTrue(self.gate()["allowed"])
        stored(tier="medium")
        self.assertIsNotNone(rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:05:00Z"))

    def test_missing_other_head_expired_or_bad_sha(self):
        self.assertIn("no merge ticket", rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:05:00Z"))
        self.ticket(head=OTHER)
        self.assertIn("another head", rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:05:00Z"))
        self.ticket()
        self.assertIn("expired", rg.check_ticket("o/r", 12, SHA, now="2026-12-20T00:16:00Z"))
        self.assertIn("40-character", rg.check_ticket("o/r", 12, "abc"))


class SyncAttributionTest(GateCase):
    def test_merge_at_the_ticketed_head_counts_as_an_agent_merge(self):
        doc = {"agent_merge": {"head_sha": SHA}, "latest": SHA, "heads": {SHA: {"risk": {"tier": "low"}}},
               "history": [{"head_sha": SHA, "tier": "low"}]}
        rc._apply_pr(doc, {"merged": True, "merged_at": "x", "head": {"sha": SHA}}, [], "now")
        self.assertTrue(doc["merge"]["by_agent"])
        doc2 = {"latest": SHA, "heads": {SHA: {"risk": {"tier": "low"}}}, "history": []}
        rc._apply_pr(doc2, {"merged": True, "merged_at": "x", "head": {"sha": SHA}}, [], "now")
        self.assertFalse(doc2["merge"]["by_agent"])


class GuardMergeTest(GuardTestCase):
    def setUp(self):
        super().setUp()
        fake = self.tmp / "gh"
        fake.write_text(f"#!{sys.executable}\n" + """import json
import sys
from urllib.parse import parse_qs, urlsplit

url = urlsplit(sys.argv[-1])
if url.path == "repos/o/r/pulls/12":
    print(json.dumps({"head": {"sha": "a" * 40}, "base": {"ref": "main"}}))
elif url.path == "repos/o/r/git/ref/heads/main":
    print(json.dumps({"ref": "refs/heads/main", "object": {"type": "commit", "sha": "c" * 40}}))
elif url.path == "repos/o/r/contents/.agents/review-policy.json" and parse_qs(url.query) == {"ref": ["c" * 40]}:
    print("{}")
else:
    sys.exit("unexpected gh call")
""")
        fake.chmod(0o755)

    def env(self, **extra):
        return super().env(PATH=str(self.tmp) + os.pathsep + os.environ["PATH"], **extra)

    def ticket(self, head=SHA, minutes=10, tier="low"):
        stored(head=head, tier=tier)
        exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=minutes))
        d = self.data / "state" / "merge-tickets"
        d.mkdir(parents=True, exist_ok=True)
        write_json(d / "o--r--12.json", {"repo": "o/r", "number": 12, "head_sha": head, "tier": tier,
                                       "base": "main", "base_sha": TIP, "expires_at": exp.strftime("%Y-%m-%dT%H:%M:%SZ")})

    def test_guard_arms_a_wall_clock_alarm_around_ticket_use(self):
        import guard
        observed = []

        def check(*args):
            observed.append(signal.getitimer(signal.ITIMER_REAL)[0])

        previous = signal.getsignal(signal.SIGALRM)
        try:
            with mock.patch.object(rg, "check_ticket", check):
                self.assertIsNone(guard.lead_merge_problem(MERGE))
            self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)
            self.assertEqual(len(observed), 1)
            self.assertTrue(0 < observed[0] <= rg.RECHECK_SECONDS)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    def test_lead_merges_with_a_fresh_ticket(self):
        self.ticket()
        for cmd in (MERGE, f"gh pr merge {URL} --match-head-commit={SHA} --squash --delete-branch"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.bash("lead-eng", cmd))

    def test_lead_blocked_without_a_valid_ticket(self):
        self.assertBlocked(self.bash("lead-eng", MERGE))
        self.ticket(tier="medium")  # issued before the global floor changed
        stored(tier="low")
        self.assertBlocked(self.bash("lead-eng", MERGE))
        self.ticket(head=OTHER)
        self.assertBlocked(self.bash("lead-eng", MERGE))
        self.ticket(minutes=-1)
        self.assertBlocked(self.bash("lead-eng", MERGE))
        self.ticket()
        (self.tmp / "gh").write_text("#!/bin/sh\nexit 1\n")
        self.assertBlocked(self.bash("lead-eng", MERGE))

    def test_only_the_plain_form_passes(self):
        self.ticket()
        for cmd in (f"gh pr merge {URL} --merge",
                    f"gh pr merge 12 --match-head-commit {SHA}",
                    f"gh pr merge '{URL}' --match-head-commit {SHA}",
                    f"gh pr merge {URL} --match-head-commit {SHA} --admin",
                    f"gh pr merge {URL} --match-head-commit {SHA} --auto",
                    f"gh pr merge {URL} --match-head-commit {SHA} -R o/r",
                    f"gh pr merge {URL} {URL} --match-head-commit {SHA}",
                    f"git status && {MERGE}",
                    f"{MERGE}; gh pr merge https://github.com/o/r/pull/13 --match-head-commit {SHA}",
                    f"echo $({MERGE})",
                    f"gh pr merge $URL --match-head-commit {SHA}",
                    "gh api -X PUT repos/o/r/pulls/12/merge"):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash("lead-eng", cmd))

    def test_other_roles_and_monitor_never_merge(self):
        self.ticket()
        for role in ("worker-implementer", "worker-reviewer", "lead-ops", "brain"):
            with self.subTest(role=role):
                self.assertBlocked(self.bash(role, MERGE))
        self.assertBlocked(self.call("lead-eng", "Monitor", {"command": MERGE}))

    def test_no_role_writes_tickets(self):
        f = self.data / "state" / "merge-tickets" / "o--r--12.json"
        self.assertBlocked(self.call("lead-eng", "Write", {"file_path": str(f), "content": "{}"}))
        self.assertBlocked(self.bash("lead-eng", f"echo '{{}}' > {f}"))
        self.assertBlocked(self.bash("lead-eng", f"rm -rf {self.data}/state/merge-tickets"))

    def test_no_role_sets_auto_merge(self):
        for cmd in ("agent-factory project set auto_merge=medium",
                    "X=auto_merge; agent-factory project set $X=medium",
                    "agent-factory project set auto_$(echo m)erge=medium",
                    "agent-factory project set `echo auto_merge`=medium",
                    "agent-factory project set auto_m*=medium",
                    "agent-factory project set auto_merg?=medium",
                    "agent-factory project set {auto_merge=medium,}",
                    "agent-factory project set auto\\_merge=medium",
                    "agent-factory project set auto'_'merge=medium"):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash("lead-eng", cmd))

    def test_gate_runs_only_as_a_plain_command(self):
        for cmd in (f"PATH=/tmp/f:$PATH agent-factory review gate {URL}",
                    f"AGENT_FACTORY_DATA=/tmp/x agent-factory review gate {URL}",
                    f"env GH_TOKEN=x agent-factory review gate {URL}",
                    f"agent-factory review gate $(echo {URL})"):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash("lead-eng", cmd))
        for cmd in (f"agent-factory review gate {URL}", f"agent-factory review gate {URL} --json 2>&1",
                    f"gh pr create --title t --body 'adds agent-factory review gate; auto_merge=low'"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.bash("lead-eng", cmd))

    def test_no_role_writes_what_the_gate_trusts(self):
        for rel in ("reviews/o-r-12.json", "state/prs.json", "projects/k/project.json"):
            f = self.data / rel
            with self.subTest(f=rel):
                self.assertBlocked(self.call("lead-eng", "Write", {"file_path": str(f), "content": "{}"}))
                self.assertBlocked(self.bash("lead-eng", f"echo x > {f}"))
        self.assertBlocked(self.bash("lead-eng", "S=set; agent-factory project $S auto_merge=medium"))
        self.assertBlocked(self.bash("lead-eng", "agent-factory project init --name x"))
        self.assertAllowed(self.bash("lead-eng", "agent-factory project show --json"))

    def test_mentioning_the_ticket_folder_is_fine(self):
        for cmd in ("grep -rn merge-tickets plugins/agent-factory", "git commit -m 'fix: merge-tickets name'"):
            with self.subTest(cmd=cmd):
                self.assertAllowed(self.bash("worker-implementer", cmd))

    def test_no_role_moves_the_data_folder(self):
        self.assertBlocked(self.bash("lead-eng", "echo /tmp/x > ~/.config/agent-factory/data_dir"))
        for f in (os.path.expanduser("~/.config/agent-factory/data_dir"),
                  str(self.tmp / "config" / "agent-factory" / "data_dir")):
            with self.subTest(f=f):
                self.assertBlocked(self.call("worker-implementer", "Write", {"file_path": f, "content": "/x"}))

    def test_no_role_writes_tickets_by_script(self):
        for cmd in ("python3 -c \"open('/d/state/merge-tickets/x.json','w')\"",
                    "dd if=/dev/null of=/d/state/merge-tickets/x.json"):
            with self.subTest(cmd=cmd):
                self.assertBlocked(self.bash("lead-eng", cmd))

    def test_main_session_untouched(self):
        self.assertAllowed(self.bash(None, MERGE))
