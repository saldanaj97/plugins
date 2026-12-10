"""Review packets (docs/risk-review.md section 5): validation, the tier rules and the comment rendering.

Pure functions only; `review.record` does the I/O. The packet comes from a judge (a model), so:
- every field a rule reads is type- and enum-checked, and unknown top-level keys are rejected;
- `risk.floor`, `risk.categories` and `policy` are never taken from the packet: `apply_rules` replaces
  them with the deterministic floor report, so evidence holds file, line and pattern index only;
- the tier only goes up: floor, then confidence, then low eligibility (section 4), each change
  recorded in `risk.escalations`;
- free text is neutralized before it is posted (no @-mentions, no HTML, no fake markers)."""
from __future__ import annotations

import copy
import re

from .review_policy import TIERS, higher, rank
from .util import AFError

SCHEMA = 1
TOP_KEYS = {"schema", "pr", "classified_at", "policy", "risk", "intent", "decisions", "validation", "changes",
            "regressions", "concerns", "audit"}
PR_KEYS = {"repo", "number", "url", "title", "author", "base", "head_sha", "factory"}
RISK_KEYS = {"tier", "floor", "confidence", "categories", "factors", "rationale", "escalations", "experimental"}
# Experimental low candidates (section 4), tracked apart in calibration. Since policy v5, rule 1 reads the tag: a
# change outside low_eligible can be low only when it is one of the policy's low_limits.code_classes.
EXPERIMENTAL = ("bug_fix", "dependency_update", "refactor", "cosmetic_ui", "ui_behavior")
FACTORS = ("blast_radius", "reversibility", "complexity", "test_coverage", "uncertainty")
RATINGS = ("low", "medium", "high")
CONFIDENCE = ("high", "medium", "low")
CHECK_SOURCES = ("ci", "classifier", "lead-eng")
CHECK_RESULTS = ("pass", "fail", "not_run")
ACCEPT_STATUS = ("pass", "fail", "unchecked")
SEVERITIES = ("critical", "high", "medium", "low")
# Rule 5: escaped defects are recorded. "ci" is the GitHub Actions pipeline's revert tracking (tripwires on
# af:auto-merged PRs), which counts since policy v5; only the CI entry point passes it.
VCS_RECORDS_DEFECTS = ("local", "factory-prs", "all", "ci")
# Rule 2's CI state. A bool from older callers means green (True) or unknown (False).
CI_STATES = ("green", "none", "pending", "failed", "unknown")
MEDIUM_UP = ("medium", "high", "critical")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

REVIEW_MARKER = "<!-- agent-factory:review -->"
FACTORY_MARKER = "<!-- agent-factory -->"  # prs sync skips comments that carry it (the factory's own)
MAX_FIELD = 600
MAX_COMMENT = 60000


# ------------------------------------------------------------------ validation

class _V:
    def __init__(self):
        self.errors = []

    def err(self, msg):
        self.errors.append(msg)

    def obj(self, v, where, required=False):
        if v is None:
            if required:
                self.err(f"{where} is required")
            return {}
        if not isinstance(v, dict):
            self.err(f"{where} must be an object")
            return {}
        return v

    def lst(self, v, where):
        if v is None:
            return []
        if not isinstance(v, list):
            self.err(f"{where} must be a list")
            return []
        out = []
        for i, x in enumerate(v):
            if isinstance(x, dict):
                out.append(x)
            else:
                self.err(f"{where}[{i}] must be an object")
        return out

    def text(self, v, where, required=False):
        if v is None:
            if required:
                self.err(f"{where} is required")
            return
        if not isinstance(v, str):
            self.err(f"{where} must be a string")
        elif required and not v.strip():
            self.err(f"{where} must not be empty")

    def enum(self, v, where, allowed, required=False):
        if v is None and not required:
            return
        if v not in allowed:
            self.err(f"{where} must be one of {', '.join(allowed)} (got {v!r})")


def validate(packet) -> dict:
    """Checks a v1 packet; raises AFError listing every problem. Returns the packet unchanged."""
    v = _V()
    if not isinstance(packet, dict):
        raise AFError("packet: must be a JSON object")
    extra = set(packet) - TOP_KEYS
    if extra:
        v.err(f"unknown top-level keys {sorted(extra)}; allowed: {sorted(TOP_KEYS)}")
    if packet.get("schema") != SCHEMA or isinstance(packet.get("schema"), bool):
        v.err(f"schema must be {SCHEMA}")

    pr = v.obj(packet.get("pr"), "pr", required=True)
    extra = set(pr) - PR_KEYS
    if extra:
        v.err(f"pr: unknown keys {sorted(extra)}")
    repo = pr.get("repo")
    if not isinstance(repo, str) or not REPO_RE.match(repo):
        v.err("pr.repo must be owner/name")
    num = pr.get("number")
    if not isinstance(num, int) or isinstance(num, bool) or num < 1:
        v.err("pr.number must be a positive integer")
    sha = pr.get("head_sha")
    if not isinstance(sha, str) or not SHA_RE.match(sha.lower()):
        v.err("pr.head_sha must be a commit sha (7 to 40 hex characters)")
    for k in ("url", "title", "author", "base"):
        v.text(pr.get(k), f"pr.{k}")
    if "factory" in pr and not isinstance(pr["factory"], bool):
        v.err("pr.factory must be true or false")

    risk = v.obj(packet.get("risk"), "risk", required=True)
    extra = set(risk) - RISK_KEYS
    if extra:
        v.err(f"risk: unknown keys {sorted(extra)}")
    v.enum(risk.get("tier"), "risk.tier", TIERS, required=True)
    v.enum(risk.get("confidence"), "risk.confidence", CONFIDENCE, required=True)
    v.text(risk.get("rationale"), "risk.rationale")
    v.enum(risk.get("experimental"), "risk.experimental", EXPERIMENTAL)
    factors = v.obj(risk.get("factors"), "risk.factors", required=True)
    if isinstance(risk.get("factors"), dict):
        missing = [f for f in FACTORS if f not in factors]
        extra = sorted(set(factors) - set(FACTORS))
        if missing:
            v.err(f"risk.factors: missing {missing}")
        if extra:
            v.err(f"risk.factors: unknown {extra}; allowed: {list(FACTORS)}")
        for name in FACTORS:
            f = factors.get(name)
            if f is None:
                continue
            f = v.obj(f, f"risk.factors.{name}")
            if f:
                v.enum(f.get("rating"), f"risk.factors.{name}.rating", RATINGS, required=True)
                v.text(f.get("why"), f"risk.factors.{name}.why", required=True)
    esc = risk.get("escalations")
    if esc is not None and not (isinstance(esc, list) and all(isinstance(x, str) for x in esc)):
        v.err("risk.escalations must be a list of strings")

    intent = v.obj(packet.get("intent"), "intent", required=True)
    v.text(intent.get("objective"), "intent.objective", required=True)
    for k in ("issue", "context"):
        v.text(intent.get(k), f"intent.{k}")

    val = v.obj(packet.get("validation"), "validation", required=True)
    if "independent" not in val:
        v.err("validation.independent is required")
    elif not isinstance(val.get("independent"), bool):
        v.err("validation.independent must be true or false")
    for i, c in enumerate(v.lst(val.get("checks"), "validation.checks")):
        v.text(c.get("name"), f"validation.checks[{i}].name", required=True)
        v.enum(c.get("source"), f"validation.checks[{i}].source", CHECK_SOURCES, required=True)
        v.enum(c.get("result"), f"validation.checks[{i}].result", CHECK_RESULTS, required=True)
        v.text(c.get("detail"), f"validation.checks[{i}].detail")
    for i, a in enumerate(v.lst(val.get("acceptance"), "validation.acceptance")):
        v.text(a.get("criterion"), f"validation.acceptance[{i}].criterion", required=True)
        v.enum(a.get("status"), f"validation.acceptance[{i}].status", ACCEPT_STATUS, required=True)
        v.text(a.get("evidence"), f"validation.acceptance[{i}].evidence")

    for i, d in enumerate(v.lst(packet.get("decisions"), "decisions")):
        v.text(d.get("decision"), f"decisions[{i}].decision", required=True)
        v.text(d.get("rationale"), f"decisions[{i}].rationale")
        v.text(d.get("tradeoff"), f"decisions[{i}].tradeoff")
        alts = d.get("alternatives")
        if alts is not None and not (isinstance(alts, list) and all(isinstance(x, str) for x in alts)):
            v.err(f"decisions[{i}].alternatives must be a list of strings")
    for i, c in enumerate(v.lst(packet.get("changes"), "changes")):
        v.text(c.get("behavior"), f"changes[{i}].behavior", required=True)
        files = c.get("files")
        if files is not None and not (isinstance(files, list) and all(isinstance(x, str) for x in files)):
            v.err(f"changes[{i}].files must be a list of strings")
        if "consequential" in c and not isinstance(c["consequential"], bool):
            v.err(f"changes[{i}].consequential must be true or false")
        v.text(c.get("link"), f"changes[{i}].link")
    for i, r in enumerate(v.lst(packet.get("regressions"), "regressions")):
        v.text(r.get("risk"), f"regressions[{i}].risk", required=True)
        v.text(r.get("where"), f"regressions[{i}].where")
        v.text(r.get("mitigation"), f"regressions[{i}].mitigation")
    for i, c in enumerate(v.lst(packet.get("concerns"), "concerns")):
        v.enum(c.get("severity"), f"concerns[{i}].severity", SEVERITIES, required=True)
        v.text(c.get("text"), f"concerns[{i}].text", required=True)
    audit = v.obj(packet.get("audit"), "audit")
    if "sampled" in audit and not isinstance(audit["sampled"], bool):
        v.err("audit.sampled must be true or false")
    v.text(packet.get("classified_at"), "classified_at")

    if v.errors:
        raise AFError("packet is not valid:\n  " + "\n  ".join(v.errors))
    return packet


# ------------------------------------------------------------------ tier rules

def _raise_one(tier):
    return TIERS[min(rank(tier) + 1, len(TIERS) - 1)]


def _ci_state(value) -> str:
    if value is True:
        return "green"
    return value if value in CI_STATES else "unknown"


def low_eligibility_failures(packet, floor_report, vcs_level, ci_green, ci_review=None) -> list:
    """Section 4, rules 1-5 (policy v5). Empty list: the change may be low.

    ci_green: True (green), False (not green, v4 callers), or a state from CI_STATES; "none" means no CI check
    applies to the head. ci_review: the CI review's result, {"ran": bool, "complete": bool, "max_severity":
    none|low|medium|high|critical}, or None when no CI review ran (every local caller): then the no-CI path is
    closed."""
    out = []
    lim = floor_report.get("low_limits") or {}
    exp = packet["risk"].get("experimental")
    classes = tuple(lim.get("code_classes") or ())
    if floor_report["floor"] != "low":
        out.append("rule 1: a protected category matched")
    elif floor_report.get("never_low"):
        out.append("rule 1: a dependency manifest or lockfile changed ("
                   + ", ".join(floor_report["never_low"][:3]) + "); dependency updates are never low")
    elif floor_report["low_eligible"]:
        pass
    elif not lim:
        out.append("rule 1: a category matched or a file is not low-eligible")
    elif not floor_report.get("low_code_eligible"):
        out.append(f"rule 1: a file is not low-eligible, and the change is over {lim['max_lines']} changed lines or "
                   f"{lim['max_files']} files, prunes tests, or has a binary file")
    elif exp not in classes:
        out.append(f"rule 1: a code change can be low only as {', '.join(classes)} (judge tagged {exp or 'none'})")
    val = packet["validation"]
    checks = val.get("checks") or []
    classifier_pass = val["independent"] is True and any(
        c["source"] == "classifier" and c["result"] == "pass" for c in checks)
    if any(c["result"] == "fail" for c in checks):
        out.append("rule 2: a check failed")
    elif not classifier_pass:
        state = _ci_state(ci_green)
        if state == "none":
            out += _no_ci_failures(packet, floor_report, lim, ci_review)
        elif state == "pending":
            out.append("rule 2: CI is still running on the head")
        elif state == "failed":
            out.append("rule 2: a CI check failed on the head")
        elif state != "green":
            out.append("rule 2: no independent validation (CI not green on the head, no classifier check passed)")
    if any(c["severity"] in ("critical", "high") for c in packet.get("concerns") or []):
        out.append("rule 3: an unresolved critical or high concern")
    if packet["risk"]["confidence"] != "high":
        out.append("rule 4: confidence is not high")
    if vcs_level not in VCS_RECORDS_DEFECTS:
        out.append(f"rule 5: the repository records no escaped defects (vcs.level {vcs_level or 'off'})")
    return out


def _no_ci_failures(packet, floor_report, lim, ci_review) -> list:
    """Rule 2 when no CI check applies (policy v5): a clean CI review, high confidence and half the size cap."""
    if not lim:
        return ["rule 2: no CI check applies to the head, and this policy has no no-CI rule"]
    why = []
    if not (ci_review or {}).get("ran"):
        why.append("no CI review ran")
    elif (ci_review or {}).get("complete") is False:
        why.append("the CI review did not cover the whole diff")
    else:
        sev = (ci_review or {}).get("max_severity") or "none"
        if sev in MEDIUM_UP:
            why.append(f"the CI review found a {sev} issue")
    worst = [c["severity"] for c in packet.get("concerns") or [] if c["severity"] in MEDIUM_UP]
    if worst:
        why.append(f"the packet has a {worst[0]} concern")
    if packet["risk"]["confidence"] != "high":
        why.append("confidence is not high")
    lines = floor_report.get("changed_lines")
    if lines is None:
        lines = (floor_report.get("additions") or 0) + (floor_report.get("deletions") or 0)
    files = floor_report.get("files") or 0
    if lines > lim["no_ci_max_lines"] or files > lim["no_ci_max_files"]:
        why.append(f"{lines} lines in {files} files is over {lim['no_ci_max_lines']} lines or "
                   f"{lim['no_ci_max_files']} files")
    return ["rule 2: no CI check applies to the head, and " + "; ".join(why)] if why else []


def apply_rules(packet, floor_report, vcs_level, ci_green=False, ci_review=None):
    """A copy of the validated packet with the recomputed floor and the final tier.

    Order: the judge's tier is raised to the floor (what a well-formed packet would have said), then
    confidence (low: one step up; medium: low becomes medium), then low eligibility (a low that fails
    any rule becomes medium). The tier never goes down. ci_green may be a callable, called only when
    the low rules are reached, so GitHub is asked about checks only when it matters; it returns a bool or a
    CI_STATES value. ci_review is the CI review's result (see low_eligibility_failures); None closes the no-CI
    path."""
    p = copy.deepcopy(packet)
    risk = p["risk"]
    esc = []
    claimed = tier = risk["tier"]
    flo = floor_report["floor"]
    if rank(tier) < rank(flo):
        cats = ", ".join(c["id"] for c in floor_report["categories"]) or "none"
        esc.append(f"floor {flo} ({cats}): {tier} -> {flo}")
        tier = flo
    conf = risk["confidence"]
    if conf == "low" and tier != "critical":
        esc.append(f"confidence low: {tier} -> {_raise_one(tier)}")
        tier = _raise_one(tier)
    elif conf == "medium" and tier == "low":
        esc.append("confidence medium: low -> medium")
        tier = "medium"
    if tier == "low":
        green = ci_green() if callable(ci_green) else ci_green
        fails = low_eligibility_failures(p, floor_report, vcs_level, green, ci_review)
        if fails:
            esc.append("low not eligible: low -> medium (" + "; ".join(fails) + ")")
            tier = "medium"
    risk["claimed_tier"] = claimed
    risk["tier"] = higher(tier, flo)
    risk["floor"] = flo
    risk["categories"] = copy.deepcopy(floor_report["categories"])
    risk["escalations"] = esc
    p["policy"] = dict(floor_report.get("policy") or {})
    return p


# ------------------------------------------------------------------ rendering

def clean(text, limit=MAX_FIELD) -> str:
    """Packet text, safe to post as the user: one line, no HTML or markers, no @-mentions, bounded."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = re.sub(r"(?<![A-Za-z0-9_])@(?=[A-Za-z0-9])", "@​", s)  # a mention, not owner/repo@ref
    s = s.replace("`", "'")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _evidence(c):
    parts = []
    for e in c.get("evidence") or []:
        loc = clean(e.get("file"), 200) + (f":{e['line']}" if e.get("line") else "")
        if e.get("match") == "path":
            parts.append(f"{loc} (path `{clean(e.get('pattern'), 100)}`)")  # clean() drops backticks
        else:
            parts.append(f"{loc} ({e.get('match')} #{e.get('pattern_index')})")
    more = (c.get("evidence_count") or 0) - len(c.get("evidence") or [])
    return "; ".join(parts) + (f" (+{more} more)" if more > 0 else "")


def render(packet, diff_url) -> str:
    """The PR comment for a recorded packet (output of apply_rules), by tier (section 5)."""
    risk, tier = packet["risk"], packet["risk"]["tier"]
    pr = packet["pr"]
    full = rank(tier) >= rank("high")
    medium_up = rank(tier) >= rank("medium")
    L = [REVIEW_MARKER, f"## Review packet: risk `{tier}`", ""]
    L.append(f"Floor `{risk['floor']}` · confidence `{risk['confidence']}` · judge said `{risk.get('claimed_tier', tier)}`"
             f" · head `{pr['head_sha'][:12]}` · [full diff]({diff_url})")
    L.append("")
    L.append(f"**Objective:** {clean(packet['intent']['objective'])}")
    if full:
        for k in ("issue", "context"):
            if packet["intent"].get(k):
                L.append(f"**{k.capitalize()}:** {clean(packet['intent'][k])}")
    if risk.get("rationale"):
        L.append(f"**Why this tier:** {clean(risk['rationale'])}")
    for e in risk.get("escalations") or []:
        L.append(f"- Raised: {clean(e)}")
    if risk["categories"]:
        L += ["", "**Protected categories**"]
        for c in risk["categories"]:
            L.append(f"- `{c['floor']}` {clean(c['id'], 80)}: {_evidence(c)}")
    L += ["", "| Factor | Rating | Why |", "| --- | --- | --- |"]
    for name in FACTORS:
        f = risk["factors"][name]
        L.append(f"| {name.replace('_', ' ')} | {f['rating']} | {clean(f['why']).replace('|', '/')} |")

    val = packet["validation"]
    L += ["", "**Validation** (" + ("independent" if val["independent"] else "not independent") + ")"]
    for c in val.get("checks") or []:
        d = f": {clean(c['detail'])}" if c.get("detail") else ""
        L.append(f"- {c['result']} · {clean(c['name'], 120)} ({c['source']}){d}")
    if not val.get("checks"):
        L.append("- no checks recorded")
    if medium_up and val.get("acceptance"):
        L += ["", "**Acceptance**"]
        for a in val["acceptance"]:
            ev = f": {clean(a['evidence'])}" if a.get("evidence") else ""
            L.append(f"- {a['status']} · {clean(a['criterion'])}{ev}")

    concerns = sorted(packet.get("concerns") or [], key=lambda c: rank(c["severity"]), reverse=True)
    L += ["", "**Concerns**"]
    L += [f"- `{c['severity']}` {clean(c['text'])}" for c in concerns] or ["- none"]

    if medium_up and packet.get("decisions"):
        L += ["", "**Decisions**"]
        for d in packet["decisions"]:
            line = f"- {clean(d['decision'])}"
            if d.get("rationale"):
                line += f": {clean(d['rationale'])}"
            if full and d.get("alternatives"):
                line += " (alternatives: " + "; ".join(clean(a, 200) for a in d["alternatives"]) + ")"
            if full and d.get("tradeoff"):
                line += f" Trade-off: {clean(d['tradeoff'])}"
            L.append(line)
    changes = packet.get("changes") or []
    shown = changes if full else [c for c in changes if c.get("consequential")] if medium_up else []
    if shown:
        shown = sorted(shown, key=lambda c: not c.get("consequential"))
        L += ["", "**Changes**" + ("" if full else " (flagged)")]
        for c in shown:
            files = ", ".join(clean(f, 200) for f in (c.get("files") or [])[:10])
            mark = "**consequential** " if c.get("consequential") else ""
            L.append(f"- {mark}{clean(c['behavior'])}" + (f" ({files})" if files else ""))
    if full and packet.get("regressions"):
        L += ["", "**Regression risks**"]
        for r in packet["regressions"]:
            extra = "".join(f"; {k}: {clean(r[k])}" for k in ("where", "mitigation") if r.get(k))
            L.append(f"- {clean(r['risk'])}{extra}")
    pol = packet.get("policy") or {}
    L += ["", f"<sub>Policy v{pol.get('global_version')}; repo policy "
              f"{clean(pol.get('repo_policy') or 'none', 200)}. Recorded by agent-factory review record.</sub>",
          "", FACTORY_MARKER]
    body = "\n".join(L)
    if len(body) > MAX_COMMENT:
        body = body[: MAX_COMMENT - 200] + f"\n\n(truncated; see the [full diff]({diff_url}))\n\n{FACTORY_MARKER}"
    return body
