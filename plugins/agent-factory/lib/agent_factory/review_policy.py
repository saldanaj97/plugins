"""Review risk policy and the deterministic floor check (docs/risk-review.md).

The global policy ships with the plugin (policy/review-policy.default.json). A repository may add
.agents/review-policy.json; it can add categories, add paths and patterns, raise a floor and add
low_eligible paths or require checks by path, never lower a floor. `floor()` reads a unified diff and
returns the lowest tier any judge may give the change, the categories that set it, and a prior for the judge.

Evidence names files, lines and pattern indexes only, never the matched text, so a leaked secret
is not copied into the packet. Standard library only."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .util import AFError

TIERS = ("low", "medium", "high", "critical")
GLOBAL_VERSION = 1
REPO_POLICY_PATH = ".agents/review-policy.json"
TOP_KEYS = {"version", "note", "categories", "low_eligible", "low_eligible_add_only", "low_limits",
            "required_checks"}
LIST_KEYS = ("low_eligible", "low_eligible_add_only")
CAT_KEYS = {"label", "floor", "paths", "patterns", "critical_patterns", "not_in_tests", "note"}
PATTERN_REF = re.compile(r"^pattern#(\d+)$")
# Policy v5 low rules (docs/risk-review.md section 4), global only. code_classes are risk.experimental tags.
LIMIT_INTS = ("max_lines", "max_files", "no_ci_max_lines", "no_ci_max_files")
LIMIT_KEYS = {"note", "code_classes", "never_low", *LIMIT_INTS}
CODE_CLASSES = ("bug_fix", "refactor", "cosmetic_ui", "ui_behavior")  # dependency_update is never low
MAX_EVIDENCE = 5
LARGE_LINES = 400
LARGE_FILES = 10


def default_policy_path() -> Path:
    return Path(__file__).resolve().parents[2] / "policy" / "review-policy.default.json"


def rank(tier) -> int:
    return TIERS.index(tier)


def higher(a, b):
    return a if rank(a) >= rank(b) else b


# ------------------------------------------------------------------ loading and merging

class _PolicyObject(dict):
    """Keep duplicate keys visible until we know which required_checks entry to name."""

    def __init__(self, pairs):
        super().__init__()
        self.duplicates = set()
        for key, value in pairs:
            if key in self:
                self.duplicates.add(key)
            self[key] = value


def _check_requirements(doc, where):
    if "required_checks" in doc.duplicates:
        raise AFError(f"{where}: duplicate required_checks key")
    entries = doc.get("required_checks", [])
    if not isinstance(entries, list):
        raise AFError(f"{where}: required_checks must be a list")
    for i, entry in enumerate(entries):
        label = f"{where}: required_checks[{i}]"
        if not isinstance(entry, dict) or set(entry) != {"check", "paths"} or entry.duplicates:
            raise AFError(f"{label} must contain exactly one check and one paths key")
        if not isinstance(entry["check"], str) or not re.fullmatch(
                r"workflow:\.github/workflows/[^/\r\n]+\.ya?ml", entry["check"]):
            raise AFError(f"{label}.check must name workflow:.github/workflows/<file>.yml or .yaml")
        if not isinstance(entry["paths"], list) or not entry["paths"]:
            raise AFError(f"{label}.paths must be a non-empty list")
        for j, path in enumerate(entry["paths"]):
            if (not isinstance(path, str) or not path.strip() or path.startswith("/")
                    or {".", ".."}.intersection(path.split("/"))):
                raise AFError(f"{label}.paths[{j}] must be a non-blank relative pattern without . or .. segments")
            try:
                glob_regex(path)
            except re.error as e:
                raise AFError(f"{label}.paths[{j}] is an invalid glob: {e}") from e


def _check(doc, where):
    if not isinstance(doc, dict):
        raise AFError(f"{where}: the policy must be a JSON object")
    _check_requirements(doc, where)
    extra = set(doc) - TOP_KEYS
    if extra:
        raise AFError(f"{where}: unknown keys {sorted(extra)}; allowed: {sorted(TOP_KEYS)}")
    cats = doc.get("categories", {})
    if not isinstance(cats, dict):
        raise AFError(f"{where}: categories must be an object")
    for cid, c in cats.items():
        if not isinstance(c, dict):
            raise AFError(f"{where}: category {cid} must be an object")
        extra = set(c) - CAT_KEYS
        if extra:
            raise AFError(f"{where}: category {cid}: unknown keys {sorted(extra)}")
        if "floor" in c and c["floor"] not in TIERS:
            raise AFError(f"{where}: category {cid}: floor must be one of {', '.join(TIERS)}")
        for k in ("paths", "patterns", "critical_patterns"):
            v = c.get(k, [])
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise AFError(f"{where}: category {cid}: {k} must be a list of strings")
        for k in ("patterns", "critical_patterns"):
            for p in c.get(k, []):
                try:
                    re.compile(p, re.IGNORECASE)
                except re.error as e:
                    raise AFError(f"{where}: category {cid}: bad pattern {p!r}: {e}")
        nit = c.get("not_in_tests", [])
        if not isinstance(nit, list) or not all(isinstance(x, str) for x in nit):
            raise AFError(f"{where}: category {cid}: not_in_tests must be a list of strings")
        for x in nit:
            m = PATTERN_REF.match(x)
            if not (x in c.get("paths", []) or (m and int(m.group(1)) < len(c.get("patterns", [])))):
                raise AFError(f"{where}: category {cid}: not_in_tests entry {x!r} names none of its paths or "
                              f"patterns (pattern#N); critical patterns cannot be exempted")
    for key in LIST_KEYS:
        le = doc.get(key, [])
        if not isinstance(le, list) or not all(isinstance(x, str) for x in le):
            raise AFError(f"{where}: {key} must be a list of strings")
    lim = doc.get("low_limits")
    if lim is not None:
        if not isinstance(lim, dict):
            raise AFError(f"{where}: low_limits must be an object")
        extra = set(lim) - LIMIT_KEYS
        if extra:
            raise AFError(f"{where}: low_limits: unknown keys {sorted(extra)}; allowed: {sorted(LIMIT_KEYS)}")
        for k in LIMIT_INTS:
            v = lim.get(k)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise AFError(f"{where}: low_limits.{k} must be a whole number")
        for k in ("code_classes", "never_low"):
            v = lim.get(k, [])
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise AFError(f"{where}: low_limits.{k} must be a list of strings")
        bad = [c for c in lim.get("code_classes", []) if c not in CODE_CLASSES]
        if bad:
            raise AFError(f"{where}: low_limits.code_classes: {bad} can't be low; allowed: {list(CODE_CLASSES)}")
    return doc


def parse_policy(text, where) -> dict:
    try:
        doc = json.loads(text, object_pairs_hook=_PolicyObject)
    except (ValueError, RecursionError) as e:
        raise AFError(f"{where}: not valid JSON: {e}")
    return _check(doc, where)


def load_global(path=None) -> dict:
    p = Path(path) if path else default_policy_path()
    doc = parse_policy(p.read_text(encoding="utf-8"), str(p))
    if "required_checks" in doc:
        raise AFError(f"{p}: only a repository policy may set required_checks")
    for cid, c in doc["categories"].items():
        if "floor" not in c:
            raise AFError(f"{p}: global category {cid} needs a floor")
    return doc


def merge(global_doc, repo_doc=None):
    """Returns (policy, warnings). The repo policy only adds or tightens."""
    cats = {cid: {"label": c.get("label", cid), "floor": c["floor"], "paths": list(c.get("paths", [])),
                  "patterns": list(c.get("patterns", [])),
                  "critical_patterns": list(c.get("critical_patterns", [])),
                  "not_in_tests": list(c.get("not_in_tests", [])), "source": "global"}
            for cid, c in global_doc["categories"].items()}
    # Test files for not_in_tests come from the global policy only: a repo's own add-only globs could
    # otherwise mark source files as tests and exempt them.
    test_paths = list(global_doc.get("low_eligible_add_only", []))
    low = {k: list(global_doc.get(k, [])) for k in LIST_KEYS}
    limits = global_doc.get("low_limits")
    warnings = []
    if repo_doc and "low_limits" in repo_doc:
        warnings.append("repo policy sets low_limits; ignored, only the global policy sets the low rules")
    if repo_doc:
        for cid, c in repo_doc.get("categories", {}).items():
            if c.get("not_in_tests"):
                warnings.append(f"repo policy sets not_in_tests on {cid}; ignored, only the global policy can "
                                f"exempt test files")
            if cid in cats:
                g = cats[cid]
                if "floor" in c:
                    if rank(c["floor"]) < rank(g["floor"]):
                        warnings.append(f"repo policy tries to lower {cid} from {g['floor']} to {c['floor']}; "
                                        f"ignored, global floors cannot be lowered")
                    else:
                        g["floor"] = c["floor"]
                for k in ("paths", "patterns", "critical_patterns"):
                    g[k] += [x for x in c.get(k, []) if x not in g[k]]
                g["source"] = "global+repo"
            else:
                if "floor" not in c:
                    raise AFError(f"repo policy: new category {cid} needs a floor")
                cats[cid] = {"label": c.get("label", cid), "floor": c["floor"], "paths": list(c.get("paths", [])),
                             "patterns": list(c.get("patterns", [])),
                             "critical_patterns": list(c.get("critical_patterns", [])), "not_in_tests": [],
                             "source": "repo"}
        for k in LIST_KEYS:
            low[k] += [x for x in repo_doc.get(k, []) if x not in low[k]]
    return ({"version": global_doc.get("version", GLOBAL_VERSION), "categories": cats, "test_paths": test_paths,
             "low_limits": limits, "required_checks": (repo_doc or {}).get("required_checks", []), **low}, warnings)


# ------------------------------------------------------------------ globs

_GLOB_CACHE = {}


def glob_regex(pattern):
    if pattern in _GLOB_CACHE:
        return _GLOB_CACHE[pattern]
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pattern[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    rx = re.compile("^" + "".join(out) + "$", re.IGNORECASE)
    _GLOB_CACHE[pattern] = rx
    return rx


def path_matches(path, pattern) -> bool:
    path = path.lstrip("/")
    if "/" not in pattern:
        return bool(glob_regex(pattern).match(path.rsplit("/", 1)[-1]))
    return bool(glob_regex(pattern).match(path))


# ------------------------------------------------------------------ diffs

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _unquote(p):
    p = p.strip()
    if len(p) >= 2 and p[0] == p[-1] == '"':
        p = p[1:-1].encode("utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8")
    return p


def _git_header_paths(line):
    rest = line[len("diff --git "):]
    if rest.startswith('"'):
        m = re.match(r'^"a/(.*?)" "b/(.*)"$', rest)
        if m:
            return _unquote('"' + m.group(1) + '"'), _unquote('"' + m.group(2) + '"')
    idx = rest.rfind(" b/")
    if rest.startswith("a/") and idx != -1:
        return rest[2:idx], rest[idx + 3:]
    return None, None


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_QUOTED_PATH = re.compile(r'"(?:[^"\\]|\\(?:[abfnrtv"\\]|[0-3][0-7]{2}))*"')


def _inspect_path(cur, token, prefix=""):
    """Keep evidence separately: later rename headers overwrite the stored, possibly decoded path."""
    try:
        if token.startswith('"') and not _QUOTED_PATH.fullmatch(token):
            raise ValueError("invalid Git quoting")
        path = _unquote(token)
    except ValueError:
        cur["control_path"] = token  # an undecodable path cannot be certified clean
        return token
    if _CONTROL.search(path):
        cur["control_path"] = path[len(prefix):] if path.startswith(prefix) else path
    return path


def _diff_lines(text):
    # With core.quotePath=false Git can emit U+0085 literally. splitlines() would eat it.
    if "\x85" not in text:
        yield from text.splitlines()
        return
    for line in text.split("\n"):
        if "\x85" in line and line.startswith(("diff --git ", "+++ ", "--- ", "rename ", "copy ")):
            yield line.rstrip("\r")
        else:
            yield from line.splitlines()


def parse_diff(text):
    """Unified diff (git format) -> list of {path, old_path, added: [(line_no, text)], removed: int, binary}."""
    files, cur, in_hunk, new_line = [], None, False, 0
    for raw in _diff_lines(text or ""):
        if raw.startswith("diff --git "):
            cur = {"added": [], "removed": 0, "binary": False}
            # Either side may be quoted independently, even when the legacy parser returns no paths.
            rest = raw[len("diff --git "):]
            if _CONTROL.search(rest):
                cur["control_path"] = rest
            for token in re.findall(r'"(?:[^"\\]|\\.)*(?:"|$)', rest):
                _inspect_path(cur, token, token[1:3])
            try:
                a, b = _git_header_paths(raw)
            except UnicodeError:
                cur["control_path"] = rest
                a = b = None
            cur.update(path=b or a or "", old_path=a)
            files.append(cur)
            in_hunk = False
            continue
        if cur is None:
            continue
        if not in_hunk:
            if raw.startswith("+++ "):
                p = raw[4:].strip()
                if p != "/dev/null":
                    q = _inspect_path(cur, p, "b/")
                    cur["path"] = q[2:] if q.startswith("b/") else q
                continue
            if raw.startswith("--- "):
                p = raw[4:].strip()
                if p != "/dev/null":
                    q = _inspect_path(cur, p, "a/")
                    cur["old_path"] = q[2:] if q.startswith("a/") else q
                continue
            if raw.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                _inspect_path(cur, raw.split(" ", 2)[2])
            if raw.startswith("rename from "):
                cur["old_path"] = raw[len("rename from "):]
                continue
            if raw.startswith("rename to "):
                cur["path"] = raw[len("rename to "):]
                continue
            if raw.startswith("Binary files ") or raw.startswith("GIT binary patch"):
                cur["binary"] = True
                continue
        m = _HUNK.match(raw)
        if m:
            in_hunk = True
            new_line = int(m.group(1))
            continue
        if not in_hunk:
            continue
        if raw.startswith("+"):
            cur["added"].append((new_line, raw[1:]))
            new_line += 1
        elif raw.startswith("-"):
            cur["removed"] += 1
        elif raw.startswith("\\"):
            pass
        else:
            new_line += 1
    return files


# ------------------------------------------------------------------ floor

def _compiled(patterns):
    return [re.compile(p, re.IGNORECASE) for p in patterns]


def floor(diff_text, policy, max_evidence=MAX_EVIDENCE):
    """The deterministic floor for a diff under a merged policy. max_evidence caps each category's
    evidence list (None keeps all; the backtest needs every pattern that fired)."""
    files = parse_diff(diff_text)
    if not files and (diff_text or "").strip():
        # Fail closed: text that isn't a git diff (plain diff -u, an error page) must not read as "no change".
        raise AFError("the diff has content but no git file headers (diff --git); use git diff or the --base/--pr "
                      "options")
    return floor_files(files, policy, max_evidence)


PLANNED_PROBE = "_planned_"


def planned_files(paths):
    """Files in parse_diff's shape for paths planned before any diff exists: path globs can match,
    content patterns can't (no added lines). Phase 2's preliminary floor uses it.

    A folder (`src/auth/`), or an entry whose last part has no extension (`src/auth`, which may be a
    folder; a leading dot doesn't count, so `.claude` does too), also gets a probe file inside it, so folder globs such as `**/auth/**` match: a wrong
    guess can only raise the floor. Glob entries are refused, since a glob can't be matched against
    the policy's globs; list the files or folders instead."""
    out, seen = [], set()
    def add(path, probe=False):
        if path not in seen:
            seen.add(path)
            out.append({"path": path, "old_path": None, "added": [], "removed": 0, "binary": False,
                        "planned_probe": probe})
    for p in paths:
        p = (p or "").strip()
        while p.startswith("./"):
            p = p[2:]
        p = p.lstrip("/")
        if not p or p.startswith("#"):
            continue
        if any(ch in p for ch in "*?["):
            raise AFError(f"planned path {p!r} is a glob: list the files or folders it means instead")
        folder = p.endswith("/")
        p = p.rstrip("/")
        if not p:
            continue
        if not folder:
            add(p)
        if folder or "." not in p.rsplit("/", 1)[-1].lstrip("."):
            add(f"{p}/{PLANNED_PROBE}", probe=True)
    if not out:
        raise AFError("no planned paths given: list one repository-relative path per line")
    return out


def floor_files(files, policy, max_evidence=MAX_EVIDENCE):
    """The floor for files already parsed (parse_diff or planned_files)."""
    cats_out = []
    result = "low"
    controls = []
    for f in files:
        suspect = f.get("control_path") or next((p for p in (f["path"], f.get("old_path"))
                                                if p and _CONTROL.search(p)), None)
        if suspect:
            controls.append({"file": repr(suspect), "match": "path", "pattern": "control character"})
    if controls:
        result = "high"
        cats_out.append({"id": "control_character_path", "label": "Control character in file path",
                         "floor": "high", "evidence": controls[:max_evidence], "evidence_count": len(controls)})
    test_globs = policy.get("test_paths", [])
    for cid, c in policy["categories"].items():
        evidence = []
        cat_floor = None
        pats = _compiled(c.get("patterns", []))
        crit = _compiled(c.get("critical_patterns", []))
        exempt = set(c.get("not_in_tests", []))
        for f in files:
            paths = {f["path"]} | ({f["old_path"]} if f.get("old_path") else set())
            is_test = all(any(path_matches(p, g) for g in test_globs) for p in paths if p)
            for pat in c.get("paths", []):
                if is_test and pat in exempt:
                    continue
                if any(path_matches(p, pat) for p in paths if p):
                    evidence.append({"file": f["path"], "match": "path", "pattern": pat})
                    cat_floor = higher(cat_floor or "low", c["floor"])
                    break
            for kind, group in (("critical_pattern", crit), ("pattern", pats)):
                for idx, rx in enumerate(group):
                    if is_test and kind == "pattern" and f"pattern#{idx}" in exempt:
                        continue
                    hit = next((ln for ln, t in f["added"] if rx.search(t)), None)
                    if hit is not None:
                        evidence.append({"file": f["path"], "match": kind, "pattern_index": idx, "line": hit})
                        cat_floor = higher(cat_floor or "low", "critical" if kind == "critical_pattern" else c["floor"])
        if cat_floor:
            cats_out.append({"id": cid, "label": c.get("label", cid), "floor": cat_floor,
                             "evidence": evidence[:max_evidence], "evidence_count": len(evidence)})
            result = higher(result, cat_floor)
    additions = sum(len(f["added"]) for f in files)
    deletions = sum(f["removed"] for f in files)
    text_files = [f for f in files if not f["binary"]]
    def eligible(f):
        if any(path_matches(f["path"], pat) for pat in policy.get("low_eligible", [])):
            return True
        return f["removed"] == 0 and any(path_matches(f["path"], pat)
                                         for pat in policy.get("low_eligible_add_only", []))

    # Policy v5: dependency manifests and lockfiles are never low, whatever their file type; any other change
    # with no category may be low within the size caps when the judge tags its class (review_packet rule 1).
    lim = policy.get("low_limits") or {}
    never = [f["path"] for f in files
             if any(path_matches(p, g) for p in (f["path"], f.get("old_path")) if p for g in lim.get("never_low", []))]

    def code_ok(f):
        if any(path_matches(f["path"], pat) for pat in policy.get("low_eligible_add_only", [])):
            return f["removed"] == 0  # tests stay add-only: pruning them weakens validation
        return not f["binary"]

    changed = additions + deletions
    low_eligible = bool(files) and not controls and not never and all(eligible(f) for f in files)
    low_code_eligible = bool(lim) and bool(files) and not never and result == "low" \
        and all(eligible(f) or code_ok(f) for f in files) \
        and changed <= lim["max_lines"] and len(files) <= lim["max_files"]
    large = additions + deletions > LARGE_LINES or len(text_files) > LARGE_FILES
    if result != "low":
        prior = result
    elif low_eligible and not large:
        prior = "low"
    else:
        prior = "medium"
    cats_out.sort(key=lambda c: (-rank(c["floor"]), c["id"]))
    return {
        "floor": result,
        "prior": prior,
        "categories": cats_out,
        "files": len(files),
        "additions": additions,
        "deletions": deletions,
        "low_eligible": low_eligible,
        "low_code_eligible": low_code_eligible,
        "never_low": never[:MAX_EVIDENCE],
        "changed_lines": changed,
        "low_limits": dict(lim) if lim else None,
        "large": large,
        "paths": [f["path"] for f in files],
    }
