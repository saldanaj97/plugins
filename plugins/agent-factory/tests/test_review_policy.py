import json
import subprocess
import tempfile
from pathlib import Path

from helpers import FactoryTestCase

from agent_factory import review, review_policy as rp
from agent_factory.util import AFError


def diff_for(path, added=(), removed=0, new=False):
    lines = [f"diff --git a/{path} b/{path}"]
    if new:
        lines += ["new file mode 100644", "--- /dev/null"]
    else:
        lines += [f"--- a/{path}"]
    lines += [f"+++ b/{path}", f"@@ -1,{removed} +1,{len(added)} @@"]
    lines += ["-old" for _ in range(removed)]
    lines += ["+" + a for a in added]
    return "\n".join(lines) + "\n"


def git_diff_for_paths(tmp, name, new_name=None, copy=False, quote=True, content="hello\n"):
    """Use Git's own path quoting, including the tab after a filename containing spaces."""
    root = Path(tempfile.mkdtemp(dir=tmp))

    def git(*args):
        return subprocess.run(["git", "-c", f"core.quotePath={str(quote).lower()}", "-c", "diff.mnemonicPrefix=false",
                               "-c", "diff.noPrefix=false", *args], cwd=root, capture_output=True, check=True).stdout.decode("utf-8")

    git("init", "-q")
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(content)
    git("add", "--", name)
    if new_name is None:
        return git("diff", "--cached")
    tree = git("write-tree").strip()
    (root / new_name).parent.mkdir(parents=True, exist_ok=True)
    if copy:
        (root / new_name).write_bytes((root / name).read_bytes())
        git("add", "--", new_name)
    else:
        git("mv", "--", name, new_name)
    return git("diff", "--cached", "-M", "--find-copies-harder", tree)


def policy(repo=None):
    return rp.merge(rp.load_global(), repo)


class GlobTest(FactoryTestCase):
    def test_double_star_spans_zero_or_more_folders(self):
        self.assertTrue(rp.path_matches("README.md", "**/*.md"))
        self.assertTrue(rp.path_matches("a/b/c.md", "**/*.md"))
        self.assertTrue(rp.path_matches("supabase/migrations/001.sql", "**/migrations/**"))
        self.assertFalse(rp.path_matches("src/migrate.ts", "**/migrations/**"))

    def test_pattern_without_slash_matches_file_name_anywhere(self):
        self.assertTrue(rp.path_matches("deep/dir/Dockerfile", "Dockerfile"))
        self.assertFalse(rp.path_matches("Dockerfile.md/x", "Dockerfile"))

    def test_auth_globs_skip_author(self):
        p, _ = policy()
        auth = p["categories"]["auth"]["paths"]
        self.assertTrue(any(rp.path_matches("src/lib/auth.ts", g) for g in auth))
        self.assertTrue(any(rp.path_matches("src/hooks/useAuth.ts", g) for g in auth))
        self.assertFalse(any(rp.path_matches("docs/authors.md", g) for g in auth))


class FloorTest(FactoryTestCase):
    def test_git_path_controls_raise_only_and_preserve_ordinary_names(self):
        merged, _ = policy()
        for old, new, copy in (("auth/a\nb.ts", None, False), ("docs/x\ny/z.png", None, False),
                               ("tests/a\nb.py", None, False), ("package.json\n", None, False),
                               ("x\ty.md", "clean.md", False), ("ok.md", "a\u0085b.md", False),
                               ("old\nname.ts", "new.ts", True)):
            with self.subTest(old=old, new=new):
                diff = git_diff_for_paths(self.tmp, old, new, copy)
                if new:
                    self.assertIn("copy from " if copy else "rename from ", diff)
                report = rp.floor(diff, merged)
                self.assertEqual(report["floor"], "high")
                self.assertFalse(report["low_eligible"])
                self.assertFalse(report["low_code_eligible"])
                category = next(c for c in report["categories"] if c["id"] == "control_character_path")
                self.assertIn(repr(new if old == "ok.md" else old), category["evidence"][0]["file"])
                self.assertIn("control_character_path", review.format_floor(review.floor_report(diff)))
        raw = git_diff_for_paths(self.tmp, "raw\u0085name.md", quote=False)
        self.assertEqual(rp.floor(raw, merged)["floor"], "high")
        for name in ("some file", "café", "测试", "😀", 'a"b', "a\\b"):
            for new in (None, "clean.ts"):
                with self.subTest(name=name, new=new):
                    diff = git_diff_for_paths(self.tmp, f"src/{name}.ts", new)
                    report = rp.floor(diff, merged)
                    self.assertEqual((report["floor"], report["low_eligible"], report["low_code_eligible"]),
                                     ("low", False, True))

    def test_literal_separators_in_git_headers(self):
        for name, expected in (("a\x85b.md", "high"), ('a\u2028"b.md', "low"), ("a\\\u2029b.md", "low"),
                               ("a\u2028b\x80c.md", "high"), ('a\u2029"b\x85c.md', "high")):
            with self.subTest(name=name):
                diff = git_diff_for_paths(self.tmp, name, quote=False)
                report = review.floor_report(diff)
                self.assertEqual(report["floor"], expected)
                self.assertEqual(report["min_size"], "standard" if expected == "high" else "small")

    def test_control_path_headers_planned_paths_and_critical_floor(self):
        merged, _ = policy()
        for header in (r'diff --git "a/x\nz" b/ok', r'diff --git a/ok "b/x\tz"',
                       r'--- "a/x\nz"', r'+++ "b/x\nz"', r'rename from "x\tz"', r'rename to "x\rz"',
                       r'copy from "x\177z"', r'copy to "x\302\205z"', r'copy to "x\377z"'):
            with self.subTest(header=header):
                diff = header if header.startswith("diff ") else "diff --git a/ok b/ok\n" + header
                self.assertEqual(rp.floor(diff, merged)["floor"], "high")
        for key in ("path", "old_path"):
            row = rp.planned_files(["src/main.py"])[0]
            row[key] = "src/\x00a.py"
            self.assertEqual(rp.floor_files([row], merged)["floor"], "high")
        diff = git_diff_for_paths(self.tmp, "x\ny.md").replace("+hello", "+DROP TABLE example")
        self.assertEqual(rp.floor(diff, merged)["floor"], "critical")


    def test_docs_only_change_is_low(self):
        p, _ = policy()
        r = rp.floor(diff_for("docs/guide.md", ["Some words."]), p)
        self.assertEqual((r["floor"], r["prior"], r["low_eligible"]), ("low", "low", True))

    def test_ordinary_code_change_gets_medium_prior_but_low_floor(self):
        p, _ = policy()
        r = rp.floor(diff_for("src/components/Button.tsx", ["export const x = 1;"]), p)
        self.assertEqual((r["floor"], r["prior"]), ("low", "medium"))

    def test_protected_path_sets_high_floor(self):
        p, _ = policy()
        r = rp.floor(diff_for("supabase/migrations/20261202_add.sql", ["ALTER TABLE plans ADD COLUMN x int;"]), p)
        self.assertEqual(r["floor"], "high")
        self.assertIn("data-integrity", [c["id"] for c in r["categories"]])

    def test_destructive_sql_is_critical(self):
        p, _ = policy()
        r = rp.floor(diff_for("db/cleanup.sql", ["DROP TABLE users;"]), p)
        self.assertEqual(r["floor"], "critical")

    def test_content_pattern_catches_auth_outside_auth_folders(self):
        p, _ = policy()
        r = rp.floor(diff_for("src/app/page.tsx", ["const { userId } = auth(); await verifyToken(t)"]), p)
        self.assertEqual(r["floor"], "high")
        ev = r["categories"][0]["evidence"][0]
        self.assertEqual((ev["file"], ev["line"]), ("src/app/page.tsx", 1))

    def test_secret_is_critical_and_not_copied_into_evidence(self):
        p, _ = policy()
        key = "AKIA" + "ABCDEFGHIJKLMNOP"
        r = rp.floor(diff_for("src/config.ts", [f"const k = '{key}'"]), p)
        self.assertEqual(r["floor"], "critical")
        self.assertNotIn(key, json.dumps(r))

    def test_removed_lines_do_not_trigger_content_patterns(self):
        p, _ = policy()
        text = "\n".join(["diff --git a/src/a.ts b/src/a.ts", "--- a/src/a.ts", "+++ b/src/a.ts",
                          "@@ -1,1 +1,1 @@", "-DROP TABLE users;", "+// gone"]) + "\n"
        self.assertEqual(rp.floor(text, p)["floor"], "low")

    def test_rename_counts_both_paths(self):
        p, _ = policy()
        text = "\n".join(["diff --git a/src/auth/login.ts b/src/util/x.ts", "similarity index 100%",
                          "rename from src/auth/login.ts", "rename to src/util/x.ts"]) + "\n"
        self.assertEqual(rp.floor(text, p)["floor"], "high")

    def test_large_low_eligible_change_is_medium_prior(self):
        p, _ = policy()
        r = rp.floor(diff_for("docs/big.md", ["x"] * (rp.LARGE_LINES + 1)), p)
        self.assertEqual((r["floor"], r["prior"]), ("low", "medium"))

    def test_non_git_diff_text_fails_closed(self):
        p, _ = policy()
        plain = "--- a.sql\n+++ a.sql\n@@ -1 +1 @@\n-x\n+DROP TABLE users;\n"
        with self.assertRaises(AFError):
            rp.floor(plain, p)
        self.assertEqual(rp.floor("", p)["files"], 0)

    def test_added_tests_are_low_eligible_but_pruned_tests_are_not(self):
        p, _ = policy()
        added = rp.floor(diff_for("src/a.test.ts", ["it('works', () => {})"]), p)
        self.assertEqual(added["prior"], "low")
        pruned = rp.floor(diff_for("src/a.test.ts", [], removed=3), p)
        self.assertEqual((pruned["floor"], pruned["prior"]), ("low", "medium"))

    def test_agent_instructions_are_governance(self):
        p, _ = policy()
        r = rp.floor(diff_for("AGENTS.md", ["- new rule"]), p)
        self.assertEqual(r["floor"], "high")
        self.assertIn("agent-governance", [c["id"] for c in r["categories"]])


class BacktestPatternTest(FactoryTestCase):
    """Patterns added after the phase 1d backtest (docs/risk-review.md section 8): each closed a recall miss."""

    def cats(self, d):
        r = rp.floor(d, policy()[0])
        return r["floor"], [c["id"] for c in r["categories"]]

    def test_deleting_rls_tests_is_security(self):
        for path in ("tests/db/rls-tenant.spec.ts", "tests/api/items.list.rls.spec.ts", "tests/rls_policies.spec.ts"):
            self.assertEqual(self.cats(diff_for(path, [], removed=4)), ("high", ["security-privacy"]), path)
        for path in ("src/lib/urls.ts", "src/controls.tsx"):
            self.assertEqual(self.cats(diff_for(path, ["x"]))[0], "low", path)

    def test_restrictive_chmod_is_security(self):
        self.assertIn("security-privacy", self.cats(diff_for("device/README.md", ["then `chmod 600` it"]))[1])
        self.assertIn("security-privacy", self.cats(diff_for("setup.sh", ["chmod 0700 ~/.ssh"]))[1])
        self.assertEqual(self.cats(diff_for("setup.sh", ["chmod 644 index.html", "chmod 6000 x"]))[0], "low")

    def test_boot_and_service_jobs_are_prod_infra(self):
        for path in ("device/upstart/app.conf", "ops/systemd/app.conf", "ops/worker.service",
                     "Library/LaunchAgents/com.example.job.plist", "mac/LaunchDaemons/com.example.d.plist"):
            self.assertEqual(self.cats(diff_for(path, ["x"])), ("high", ["prod-infra"]), path)

    def test_billing_folder_is_payments(self):
        self.assertIn("payments", self.cats(diff_for("src/features/billing/spend-guard.ts", ["x"]))[1])
        self.assertIn("payments", self.cats(diff_for("app/payments/refund.ts", ["x"]))[1])

    def test_sync_engines_are_data_integrity(self):
        for path in ("scripts/sync-tool.swift", "tools/data_sync.py", "src/sync.ts"):
            self.assertEqual(self.cats(diff_for(path, ["x"])), ("high", ["data-integrity"]), path)
        for path in ("src/async-queue.ts", "src/syncfusion.ts"):
            self.assertEqual(self.cats(diff_for(path, ["x"]))[0], "low", path)

    def test_secret_env_var_names_are_secrets(self):
        self.assertIn("secrets", self.cats(diff_for("worker/README.md", ["the child gets no ANTHROPIC_API_KEY"]))[1])
        self.assertIn("secrets", self.cats(diff_for("src/env.ts", ["const s = env.WEBHOOK_SECRET"]))[1])
        self.assertEqual(self.cats(diff_for("src/a.ts", ["const api_key_label = 'Key'", "MAX_TOKENS = 4"]))[0], "low")

    def test_request_signature_files_are_auth(self):
        self.assertEqual(self.cats(diff_for("tests/http/signature.spec.ts", [], removed=6)), ("high", ["auth"]))
        self.assertIn("auth", self.cats(diff_for("src/webhookSignature.ts", ["x"]))[1])


class NotInTestsTest(FactoryTestCase):
    """Tightenings the user approved after the 1d backtest: noisy name globs and one pattern skip test files."""

    def cats(self, d, repo=None):
        r = rp.floor(d, policy(repo)[0])
        return r["floor"], [c["id"] for c in r["categories"]]

    def test_truncate_needs_sql_form(self):
        for prose in ("// labels truncate at these sizes", "(names truncate there), and a row",
                      "we truncate the title to 40 chars", "Text truncates long names"):
            self.assertEqual(self.cats(diff_for("ui/View.swift", [prose]))[0], "low", prose)
        for sql in ("TRUNCATE TABLE users;", "await sql`truncate users;`", "TRUNCATE users CASCADE;",
                    'truncate "User" cascade', "TRUNCATE a, b;", "TRUNCATE users RESTART IDENTITY"):
            self.assertEqual(self.cats(diff_for("db/reset.ts", [sql]))[0], "critical", sql)

    def test_remove_pattern_skips_tests_but_not_source(self):
        line = ["try FileManager.default.removeItem(at: url)"]
        self.assertEqual(self.cats(diff_for("Tests/CacheTests.swift", line))[0], "low")
        self.assertEqual(self.cats(diff_for("Sources/Cache.swift", line)), ("high", ["data-integrity"]))

    def test_name_globs_skip_test_files(self):
        for path in ("tests/unit/secrets-sync.spec.ts", "tests/db-migration.spec.ts", "tests/app/pricing/Table.spec.tsx",
                     "tests/helpers/bootstrap-sync.spec.ts"):
            self.assertEqual(self.cats(diff_for(path, ["x"]))[0], "low", path)
        for path in ("scripts/secrets-sync.ts", "src/db-migration.ts", "src/pricing.ts", "src/session.ts"):
            self.assertEqual(self.cats(diff_for(path, ["x"]))[0], "high", path)
        # Session tests stay protected: pruning one can hide an auth regression.
        self.assertEqual(self.cats(diff_for("Tests/SessionTests.swift", [], removed=3)), ("high", ["auth"]))

    def test_critical_patterns_still_fire_in_tests(self):
        self.assertEqual(self.cats(diff_for("tests/db.spec.ts", ["DROP TABLE users"]))[0], "critical")

    def test_folder_globs_still_fire_in_tests(self):
        self.assertIn("security-privacy", self.cats(diff_for("tests/security/rls.spec.ts", [], removed=3))[1])
        self.assertIn("auth", self.cats(diff_for("tests/http/signature.spec.ts", [], removed=3))[1])

    def test_repo_cannot_exempt_or_widen_tests(self):
        repo = rp.parse_policy(json.dumps({"low_eligible_add_only": ["src/**"],
                                           "categories": {"auth": {"paths": ["**/*session*.*"],
                                                                    "not_in_tests": ["**/*session*.*"]}}}), "repo")
        p, warnings = policy(repo)
        self.assertTrue(any("not_in_tests" in w for w in warnings))
        self.assertEqual(rp.floor(diff_for("src/session.ts", ["x"]), p)["floor"], "high")

    def test_not_in_tests_must_name_a_path_or_pattern(self):
        for bad in (["**/nope/**"], ["pattern#99"], ["critical#0"]):
            with self.assertRaises(AFError):
                rp.parse_policy(json.dumps({"categories": {"x": {"floor": "high", "paths": ["a/**"], "patterns": ["y"],
                                                                 "critical_patterns": ["z"], "not_in_tests": bad}}}), "p")


class RepoPolicyTest(FactoryTestCase):
    def test_required_checks_are_strict_and_repo_only(self):
        rule = {"check": "workflow:.github/workflows/check.yaml", "paths": ["app/**"]}
        invalid = [None, "Build", {"check": "Build"}, dict(rule, extra=True),
                   dict(rule, check=" "), dict(rule, check=1)]
        invalid += [dict(rule, check=check) for check in
                    ("Build", "app:builder", "status:external", "workflow:check.yml", "workflow:.github/workflows/.yml",
                     "workflow:.github/workflows/sub/x.yml", "workflow:.github/workflows/check.yml@refs/heads/main")]
        invalid += [dict(rule, paths=paths) for paths in
                    ([], "app/**", [None], [" "], ["/app"], ["app/./x"], ["../app"], ["app/.."], ["[z-a]"])]
        for bad in invalid:
            with self.subTest(entry=bad), self.assertRaisesRegex(AFError, r"policy.json: required_checks\[1\]"):
                rp.parse_policy(json.dumps({"required_checks": [rule, bad]}), "policy.json")
        with self.assertRaisesRegex(AFError, r"policy.json: required_checks\[0\]"):
            rp.parse_policy('{"required_checks":[{"check":"workflow:.github/workflows/x.yml",'
                            '"paths":["app"],"paths":["docs"]}]}', "policy.json")
        path = self.tmp / "global.json"
        path.write_text('{"categories": {}, "required_checks": []}')
        with self.assertRaisesRegex(AFError, "global.json.*required_checks"):
            rp.load_global(path)

    def test_repo_policy_can_add_a_category_and_raise_a_floor(self):
        repo = {"categories": {
            "orders": {"floor": "critical", "paths": ["**/orders/**"], "patterns": ["\\bplace_order\\b"]},
            "payments": {"floor": "critical"}}}
        p, warnings = policy(repo)
        self.assertEqual(warnings, [])
        self.assertEqual(rp.floor(diff_for("app/orders/send.py", ["x = 1"]), p)["floor"], "critical")
        self.assertEqual(p["categories"]["payments"]["floor"], "critical")

    def test_repo_policy_cannot_lower_a_global_floor(self):
        p, warnings = policy({"categories": {"auth": {"floor": "low"}}})
        self.assertEqual(p["categories"]["auth"]["floor"], "high")
        self.assertEqual(len(warnings), 1)
        self.assertEqual(rp.floor(diff_for("src/auth/session.ts", ["x"]), p)["floor"], "high")

    def test_low_eligible_cannot_override_a_floor(self):
        p, _ = policy({"low_eligible": ["src/**"]})
        self.assertEqual(rp.floor(diff_for("src/auth/x.ts", ["y"]), p)["floor"], "high")

    def test_unknown_keys_are_rejected(self):
        with self.assertRaises(AFError):
            rp.parse_policy(json.dumps({"categoriez": {}}), "repo")
        with self.assertRaises(AFError):
            rp.parse_policy(json.dumps({"categories": {"auth": {"flor": "low"}}}), "repo")

    def test_new_repo_category_needs_a_floor(self):
        with self.assertRaises(AFError):
            policy({"categories": {"orders": {"paths": ["**/orders/**"]}}})


class ReviewFloorCliTest(FactoryTestCase):
    def git(self, root, *args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def test_diff_from_stdin_as_json(self):
        root = self.make_repo()
        r = subprocess.run(
            [__import__("sys").executable, str(__import__("helpers").BIN), "review", "floor", "--diff", "-",
             "--json", "--no-repo-policy"],
            input=diff_for("supabase/migrations/1.sql", ["create table t (id int);"]), cwd=root,
            env=self.env(), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["floor"], "high")

    def test_local_change_cannot_lower_its_own_policy(self):
        root = self.make_repo()
        (root / ".agents").mkdir()
        (root / ".agents" / "review-policy.json").write_text(json.dumps(
            {"categories": {"orders": {"floor": "critical", "paths": ["**/orders/**"]}}}))
        (root / "README.md").write_text("x\n")
        self.git(root, "add", "-A")
        self.git(root, "commit", "-qm", "base")
        self.git(root, "branch", "base")
        (root / ".agents" / "review-policy.json").write_text(json.dumps({"categories": {}}))
        (root / "orders").mkdir()
        (root / "orders" / "send.py").write_text("place = 1\n")
        self.git(root, "add", "-A")
        self.git(root, "commit", "-qm", "head")
        out = json.loads(self.cli("review", "floor", "--base", "base", "--json", cwd=root).stdout)
        self.assertEqual(out["floor"], "critical")
        self.assertEqual(out["policy"]["repo_policy"], "base:.agents/review-policy.json")
        self.assertIn("review-policy", [c["id"] for c in out["categories"]])

    def test_needs_exactly_one_source(self):
        root = self.make_repo()
        r = self.cli("review", "floor", cwd=root, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("exactly one", r.stderr)

    def test_text_output_names_categories(self):
        r = review.format_floor(review.floor_report(diff_for("src/auth/a.ts", ["x"])))
        self.assertIn("floor: high", r)
        self.assertIn("auth", r)


class PreliminaryFloorTest(FactoryTestCase):
    """Phase 2: the floor of planned paths, before a diff exists, and the size it forces."""

    def git(self, root, *args):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def test_planned_protected_path_floors_high_and_forces_standard(self):
        r = review.floor_report(None, planned=["src/auth/session_store.ts", "docs/notes.md"])
        self.assertEqual(r["floor"], "high")
        self.assertTrue(r["preliminary"])
        self.assertEqual(r["min_size"], "standard")
        self.assertFalse(r["design_approval"])
        self.assertEqual(r["files"], 2)

    def test_planned_docs_floor_low_but_never_low_prior(self):
        r = review.floor_report(None, planned=["docs/guide.md"])
        self.assertEqual((r["floor"], r["prior"], r["min_size"]), ("low", "medium", "small"))
        self.assertFalse(r["low_eligible"])

    def test_paths_are_normalized_and_comments_skipped(self):
        files = rp.planned_files(["# planned", "", "./src/a.py", "/src/a.py", "src/b.py "])
        self.assertEqual([f["path"] for f in files], ["src/a.py", "src/b.py"])

    def test_planned_folders_match_folder_globs(self):
        for entry in ("src/auth/", "src/auth", ".github/workflows/"):
            self.assertEqual(review.floor_report(None, planned=[entry])["floor"], "high", entry)
        r = review.floor_report(None, planned=["src/auth/"])
        self.assertEqual((r["files"], r["paths"]), (0, []))
        r = review.floor_report(None, planned=["src/auth", "docs/a.md"])
        self.assertEqual((r["files"], r["paths"]), (2, ["src/auth", "docs/a.md"]))

    def test_planned_dot_folder_without_a_slash_is_probed(self):
        # `.claude` has a dot but no extension: treat it as a possible folder, so `**/.claude/**` still matches.
        self.assertEqual(review.floor_report(None, planned=[".claude"])["floor"], "high")
        self.assertEqual(review.floor_report(None, planned=["tools/.claude"])["floor"], "high")

    def test_unknown_policy_ref_fails_closed(self):
        root = self.make_repo()
        (root / "README.md").write_text("x\n")
        self.git(root, "add", "-A")
        self.git(root, "commit", "-qm", "base")
        with self.assertRaises(AFError):
            review.local_policy("no-such-branch", cwd=root)
        # A ref that resolves but has no policy file is simply "no repo policy".
        self.assertEqual(review.local_policy("HEAD", cwd=root), (None, None))

    def test_planned_globs_are_refused(self):
        for entry in ("src/**", "src/*.ts", "src/file?.py"):
            with self.assertRaises(AFError, msg=entry):
                rp.planned_files([entry])

    def test_no_planned_paths_fails_closed(self):
        with self.assertRaises(AFError):
            rp.planned_files(["", "# nothing"])

    def test_diff_floor_reports_min_size_and_design_approval(self):
        r = review.floor_report(diff_for("db/cleanup.sql", ["DROP TABLE accounts;"]))
        self.assertEqual(r["floor"], "critical")
        self.assertFalse(r["preliminary"])
        self.assertEqual(r["min_size"], "standard")
        self.assertTrue(r["design_approval"])
        self.assertIn("design approval required", review.format_floor(r))

    def test_cli_paths_reads_repo_policy_and_can_reach_critical(self):
        root = self.make_repo()
        (root / ".agents").mkdir()
        (root / ".agents" / "review-policy.json").write_text(json.dumps(
            {"categories": {"ledger": {"floor": "critical", "paths": ["**/ledger/**"]}}}))
        self.git(root, "add", "-A")
        self.git(root, "commit", "-qm", "base")
        (root / "plan.txt").write_text("services/ledger/rebuild.py\n")
        out = json.loads(self.cli("review", "floor", "--paths", "plan.txt", "--json", cwd=root).stdout)
        self.assertEqual(out["floor"], "critical")
        self.assertTrue(out["design_approval"])
        self.assertEqual(out["policy"]["repo_policy"], "HEAD:.agents/review-policy.json")
        text = self.cli("review", "floor", "--paths", "plan.txt", cwd=root).stdout
        self.assertIn("preliminary floor", text)

    def test_cli_paths_with_another_source_is_refused(self):
        root = self.make_repo()
        (root / "plan.txt").write_text("a.py\n")
        r = self.cli("review", "floor", "--paths", "plan.txt", "--diff", "plan.txt", cwd=root, check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("exactly one", r.stderr)


class SizeExemptTest(FactoryTestCase):
    """2026-12-04 (user): Markdown and .claude/ files never force a checker; CI workflows do."""

    def test_agent_instructions_stay_high_but_force_no_size(self):
        r = review.floor_report(diff_for("AGENTS.md", ["- New rule."]))
        self.assertEqual((r["floor"], r["min_size"]), ("high", "small"))
        self.assertIn("don't count", review.format_floor(r))

    def test_claude_folder_forces_no_size(self):
        for path in (".claude/settings.json", "apps/web/.claude/hooks/check.sh"):
            r = review.floor_report(diff_for(path, ["x"]))
            self.assertEqual((r["floor"], r["min_size"]), ("high", "small"), path)

    def test_ci_workflow_forces_standard(self):
        r = review.floor_report(diff_for(".github/workflows/ci.yml", ["on: push"]))
        self.assertEqual((r["floor"], r["min_size"]), ("high", "standard"))

    def test_mixed_change_sizes_on_the_other_files(self):
        low = diff_for("AGENTS.md", ["x"]) + diff_for("docs/guide.txt", ["x"])
        self.assertEqual(review.floor_report(low)["min_size"], "small")
        high = diff_for("AGENTS.md", ["x"]) + diff_for("src/auth/login.ts", ["x"])
        self.assertEqual(review.floor_report(high)["min_size"], "standard")

    def test_rename_out_of_code_still_counts(self):
        d = ("diff --git a/src/auth/token.ts b/docs/token.md\nsimilarity index 90%\n"
             "rename from src/auth/token.ts\nrename to docs/token.md\n")
        self.assertEqual(review.floor_report(d)["min_size"], "standard")

    def test_planned_markdown_and_claude_paths_force_no_size(self):
        r = review.floor_report(None, planned=["AGENTS.md", ".claude/"])
        self.assertEqual((r["floor"], r["min_size"]), ("high", "small"))
        r = review.floor_report(None, planned=["AGENTS.md", ".github/workflows/"])
        self.assertEqual(r["min_size"], "standard")

    def test_critical_markdown_still_needs_design_approval(self):
        r = review.floor_report(diff_for("docs/runbook.md", ["DROP TABLE accounts;"]))
        self.assertTrue(r["design_approval"])
        self.assertEqual(r["min_size"], "small")
