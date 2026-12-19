"""Risk review in GitHub Actions (docs/risk-review.md section 9; Linear DEV-252).

The pipeline has two halves, split by trust:

- Untrusted, on `pull_request` (the PR's own copy of the caller workflow, a read-only token, no write secret):
  `prepare` reads the PR and its floor and writes the review prompt and output schema; Claude reviews and may
  edit the working tree once; `collect` checks Claude's structured output and writes the artifact
  (`review.json`, plus `fix.patch` when Claude fixed something).
- Trusted, from the default branch (`workflow_run`, `workflow_dispatch` and `push`): `gate` treats the artifact
  as untrusted, recomputes the floor, reads CI from GitHub, applies the tier rules (review_packet.apply_rules,
  policy v5), posts one sticky comment, the `risk:<tier>` label and inline findings, and decides: push the one
  fix commit, merge, or wait. `apply-fix` commits a checked fix patch in a fresh clone; `mark-merged` labels a
  PR the pipeline merged; `post-merge` posts the Linear recap and the Notion Shipped line and Decisions rows.

Nothing here sees the merge PAT: the workflow gives it only to the push or merge command. Review state lives on
GitHub (the hidden packet in the sticky comment, the label, the AF_AUTO_MERGE variable), not in a data folder.
Standard library only."""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from string import Template
from urllib.parse import quote

from . import review, review_checks
from . import review_packet as rpk
from . import review_policy as rp
from .util import AFError, now_iso, parse_iso

BOT = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
ARTIFACT = "af-review"
IN_DIR = ".af-ci"  # the review's inputs, inside the PR checkout so Claude can read them; git-excluded
MODES = ("off", "dry-run", "low", "medium")
DEFAULT_MODE = "dry-run"
MERGE_METHODS = ("squash", "merge", "rebase")
AUTO_LABEL = "af:auto-merged"
FIX_TRAILER = "AF-CI-Fix"
FIX_TRAILER_RE = re.compile(rf"^{FIX_TRAILER}:", re.M)
PACKET_RE = re.compile(r"<!-- af-packet:v1:([A-Za-z0-9+/=]*) -->")
FINDING_KEY_RE = re.compile(r"<!-- af-finding:([0-9a-f]{12}) -->")
SEVERITIES = rpk.SEVERITIES
MEDIUM_UP = rpk.MEDIUM_UP
MAX_FINDINGS = 30
MAX_ARTIFACT = 2_000_000
MAX_PATCH = 200_000
MAX_PATCH_FILES = 20
MAX_GH_COMMENT = 65000
TRIPWIRE_WINDOW_DAYS = 7
TRIPWIRE_LOOKBACK_DAYS = 30
MERGEABLE = ("clean", "has_hooks", "unstable")  # unstable: a non-required check failing or pending; CI is read below
GREEN = review.GREEN
# Fix patches never touch these, whatever the policy says: CI, the review's inputs, git internals.
FIX_FORBIDDEN = (".github/**", ".af-ci/**", ".git/**", "**/.git/**")
# Policy categories whose files a CI fix may not touch (review policy, agent instructions and settings).
FIX_FORBIDDEN_CATEGORIES = ("review-policy", "agent-governance", "secrets", "prod-infra")
PROMPT_FILE = Path(__file__).resolve().parents[2] / "ci" / "review-prompt.md"
# Decision 12 (DEV-252): a security review when the floor matches one of these categories. The prompt is adapted
# from anthropics/claude-code-security-review (MIT; ci/security-prompt.LICENSE) to read the prepared diff.
SECURITY_PROMPT_FILE = PROMPT_FILE.parent / "security-prompt.md"
SECURITY_CATEGORIES = ("auth", "security-privacy", "secrets", "payments", "data-integrity")
MAX_SECURITY = 20
MIN_SECURITY_CONFIDENCE = 8


def _gh(gh):
    return gh or review._default_gh


def _j(gh, path):
    return json.loads(gh([path]) or "null")


def _run(cmd, cwd=None, env=None, check=True, input_text=None):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace",
                       stdin=subprocess.DEVNULL if input_text is None else None, input=input_text, timeout=300)
    if check and r.returncode != 0:
        raise AFError(f"{' '.join(cmd[:3])} failed: {(r.stderr or r.stdout).strip()[:400]}")
    return r


def _git_env():
    """No global or system git config and no hooks: the trusted side runs git on a shared self-hosted runner."""
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    for k in [k for k in env if k.startswith("GIT_CONFIG_KEY_") or k.startswith("GIT_CONFIG_VALUE_")]:
        env.pop(k)
    env.pop("GIT_CONFIG_COUNT", None)
    return env


def _git(root, *args, check=True):
    return _run(["git", "-c", f"core.hooksPath={os.devnull}", "-C", str(root), *args], env=_git_env(), check=check)


def write_outputs(path, values):
    """Append key=value lines to $GITHUB_OUTPUT; multi-line values use a random heredoc delimiter."""
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for k, v in values.items():
            if isinstance(v, bool):
                v = "true" if v else "false"
            v = "" if v is None else (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
            if isinstance(v, str) and ("\n" in v or "\r" in v):
                delim = "AF_" + hashlib.sha256(os.urandom(16)).hexdigest()[:16]
                f.write(f"{k}<<{delim}\n{v}\n{delim}\n")
            else:
                f.write(f"{k}={v}\n")


def _now(now=None):
    return parse_iso(now) if isinstance(now, str) else (now or datetime.datetime.now(datetime.timezone.utc))


# ------------------------------------------------------------------ text

def clean_block(text, limit=2000) -> str:
    """Model-written Markdown, safe to post: keeps line breaks, no HTML or markers, no @-mentions, bounded."""
    lines = [rpk.clean(line, limit) if line.strip() else "" for line in str(text or "").splitlines()]
    s = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def finding_key(f) -> str:
    return hashlib.sha256(f"{f['path']}\n{f['title'].strip().lower()}".encode()).hexdigest()[:12]


def normalize_findings(raw) -> list:
    """Findings from the untrusted review: typed, bounded, most severe first. Raises on a malformed entry."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AFError("findings must be a list")
    out = []
    for i, f in enumerate(raw[:MAX_FINDINGS]):
        if not isinstance(f, dict):
            raise AFError(f"findings[{i}] must be an object")
        sev = f.get("severity")
        if sev not in SEVERITIES:
            raise AFError(f"findings[{i}].severity must be one of {', '.join(SEVERITIES)}")
        path, title = f.get("path"), f.get("title")
        if not isinstance(path, str) or not isinstance(title, str) or not title.strip():
            raise AFError(f"findings[{i}] needs a path and a title")
        line = f.get("line", 0)
        if not isinstance(line, int) or isinstance(line, bool) or line < 0:
            line = 0
        out.append({"severity": sev, "path": path.strip().lstrip("/")[:300], "line": line,
                    "title": re.sub(r"\s+", " ", title).strip()[:200], "body": str(f.get("body") or "")[:4000],
                    "fixed": f.get("fixed") is True})
    out.sort(key=lambda x: -rp.rank(x["severity"]))
    return out


def max_severity(findings, concerns=()) -> str:
    sevs = [f["severity"] for f in findings] + [c["severity"] for c in concerns or []]
    return max(sevs, key=rp.rank) if sevs else "none"


# ------------------------------------------------------------------ untrusted half

def output_schema() -> dict:
    """The JSON schema Claude's structured output must match: a v1 packet, findings, the fix and coverage."""
    text = {"type": "string"}
    rating = {"type": "object", "required": ["rating", "why"], "additionalProperties": False,
              "properties": {"rating": {"enum": list(rpk.RATINGS)}, "why": text}}
    packet = {
        "type": "object", "additionalProperties": False, "required": ["schema", "pr", "risk", "intent", "validation"],
        "properties": {
            "schema": {"const": rpk.SCHEMA},
            "pr": {"type": "object", "additionalProperties": False, "required": ["repo", "number", "head_sha"],
                   "properties": {"repo": text, "number": {"type": "integer"}, "head_sha": text, "url": text,
                                  "title": text, "author": text, "base": text, "factory": {"type": "boolean"}}},
            "classified_at": text,
            "risk": {"type": "object", "additionalProperties": False,
                     "required": ["tier", "confidence", "factors", "rationale"],
                     "properties": {"tier": {"enum": list(rp.TIERS)}, "confidence": {"enum": list(rpk.CONFIDENCE)},
                                    "rationale": text, "experimental": {"enum": list(rpk.EXPERIMENTAL)},
                                    "factors": {"type": "object", "additionalProperties": False,
                                                "required": list(rpk.FACTORS),
                                                "properties": {f: rating for f in rpk.FACTORS}}}},
            "intent": {"type": "object", "additionalProperties": False, "required": ["objective"],
                       "properties": {"objective": text, "issue": text, "context": text}},
            "decisions": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["decision"],
                "properties": {"decision": text, "rationale": text, "tradeoff": text,
                               "alternatives": {"type": "array", "items": text}}}},
            "validation": {"type": "object", "additionalProperties": False, "required": ["independent"],
                           "properties": {"independent": {"type": "boolean"},
                                          "acceptance": {"type": "array", "items": {
                                              "type": "object", "additionalProperties": False,
                                              "required": ["criterion", "status"],
                                              "properties": {"criterion": text, "evidence": text,
                                                             "status": {"enum": list(rpk.ACCEPT_STATUS)}}}}}},
            "changes": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["behavior"],
                "properties": {"behavior": text, "files": {"type": "array", "items": text},
                               "consequential": {"type": "boolean"}}}},
            "regressions": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["risk"],
                "properties": {"risk": text, "where": text, "mitigation": text}}},
            "concerns": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["severity", "text"],
                "properties": {"severity": {"enum": list(SEVERITIES)}, "text": text}}},
        }}
    finding = {"type": "object", "additionalProperties": False,
               "required": ["severity", "path", "line", "title", "body", "fixed"],
               "properties": {"severity": {"enum": list(SEVERITIES)}, "path": text,
                              "line": {"type": "integer", "minimum": 0}, "title": text, "body": text,
                              "fixed": {"type": "boolean"}}}
    return {"type": "object", "additionalProperties": False, "required": ["packet", "findings", "fix", "coverage"],
            "properties": {
                "packet": packet,
                "findings": {"type": "array", "items": finding},
                "fix": {"type": "object", "additionalProperties": False, "required": ["attempted", "summary"],
                        "properties": {"attempted": {"type": "boolean"}, "summary": text}},
                "coverage": {"type": "object", "additionalProperties": False, "required": ["complete", "skipped"],
                             "properties": {"complete": {"type": "boolean"},
                                            "skipped": {"type": "array", "items": text}}}}}


def security_schema() -> dict:
    """The structured output of the security review: findings with their exploit and fix, and coverage."""
    text = {"type": "string"}
    finding = {"type": "object", "additionalProperties": False,
               "required": ["severity", "category", "path", "line", "title", "description", "exploit_scenario",
                            "recommendation", "confidence"],
               "properties": {"severity": {"enum": list(SEVERITIES)}, "category": text, "path": text,
                              "line": {"type": "integer", "minimum": 0}, "title": text, "description": text,
                              "exploit_scenario": text, "recommendation": text,
                              "confidence": {"type": "integer", "minimum": 1, "maximum": 10}}}
    return {"type": "object", "additionalProperties": False, "required": ["findings", "complete", "skipped"],
            "properties": {"findings": {"type": "array", "items": finding}, "complete": {"type": "boolean"},
                           "skipped": {"type": "array", "items": text}}}


def normalize_security(raw) -> list:
    """Security findings from the untrusted review: typed, bounded, confidence 8 or more, most severe first."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AFError("security findings must be a list")
    out = []
    for i, f in enumerate(raw[:MAX_SECURITY * 2]):
        if not isinstance(f, dict):
            raise AFError(f"security findings[{i}] must be an object")
        sev, conf = f.get("severity"), f.get("confidence")
        if sev not in SEVERITIES:
            raise AFError(f"security findings[{i}].severity must be one of {', '.join(SEVERITIES)}")
        if not isinstance(conf, int) or isinstance(conf, bool) or conf < MIN_SECURITY_CONFIDENCE:
            continue  # the prompt's own filter: only confidence 8 to 10 is reported
        path, title = f.get("path"), f.get("title")
        if not isinstance(path, str) or not isinstance(title, str) or not title.strip():
            raise AFError(f"security findings[{i}] needs a path and a title")
        line = f.get("line", 0)
        if not isinstance(line, int) or isinstance(line, bool) or line < 0:
            line = 0
        cat = re.sub(r"[^a-z0-9_]+", "_", str(f.get("category") or "other").lower()).strip("_")[:60] or "other"
        body = "\n\n".join(x for x in (
            str(f.get("description") or "")[:1500],
            "Exploit: " + str(f.get("exploit_scenario"))[:1200] if f.get("exploit_scenario") else "",
            "Fix: " + str(f.get("recommendation"))[:1200] if f.get("recommendation") else "") if x)
        out.append({"severity": sev, "category": cat, "path": path.strip().lstrip("/")[:300], "line": line,
                    "title": re.sub(r"\s+", " ", title).strip()[:200], "body": body[:4000],
                    "confidence": min(conf, 10)})
    out.sort(key=lambda x: -rp.rank(x["severity"]))
    return out[:MAX_SECURITY]


def security_needed(report) -> bool:
    """Decision 12: the floor matches auth, security-privacy, secrets, payments or data-integrity."""
    return bool({c["id"] for c in report.get("categories") or []} & set(SECURITY_CATEGORIES))


def _prompt(values, file=None) -> str:
    return Template((file or PROMPT_FILE).read_text(encoding="utf-8")).substitute(values)


def prepare(url, out_dir, fix=True, gh=None, workspace=None) -> dict:
    """Read the PR, its floor and its commits; write the review's inputs, prompt and schema. Read-only on GitHub."""
    from . import prs
    gh = _gh(gh)
    owner, name, number, clean_url = prs.parse_url(url)
    repo = f"{owner}/{name}"
    diff, pol_text, where, info = review.pr_source(clean_url, gh=gh)
    rep = review.floor_report(diff, pol_text, where)
    pr = _j(gh, f"repos/{repo}/pulls/{number}")
    head = (info.get("head_sha") or "").lower()
    messages = review._lines(gh, f"repos/{repo}/pulls/{number}/commits?per_page=100",
                             ".[] | .commit.message | @json")
    prior_fix = any(FIX_TRAILER_RE.search(m or "") for m in messages if isinstance(m, str))
    judge = rp.rank(rep["floor"]) < rp.rank("high")
    fix_allowed = bool(fix) and not prior_fix
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "pr.diff").write_text(diff, encoding="utf-8")
    (out / "floor.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    pr_doc = {"repo": repo, "number": number, "url": clean_url, "title": pr.get("title") or "",
              "body": pr.get("body") or "", "author": info.get("author"), "base": info.get("base"),
              "head_sha": head, "head_ref": (pr.get("head") or {}).get("ref"), "draft": bool(pr.get("draft")),
              "commits": len(messages), "prior_ci_fix": prior_fix}
    (out / "pr.json").write_text(json.dumps(pr_doc, indent=1), encoding="utf-8")
    if workspace:  # keep the inputs out of `git add -A` in collect
        excl = Path(workspace) / ".git" / "info" / "exclude"
        if excl.parent.is_dir():
            with open(excl, "a", encoding="utf-8") as f:
                f.write(f"\n/{IN_DIR}/\n")
    cats = ", ".join(c["id"] for c in rep["categories"]) or "no protected category"
    files = "\n".join(f"  - {p}" for p in rep["paths"][:200]) + ("\n  - …" if len(rep["paths"]) > 200 else "")
    if fix_allowed:
        fix_text = ("You may fix findings of medium or higher severity whose fix is small, local and certain, by "
                    "editing files in the working tree with Edit or Write. Don't touch .github/, policy files, "
                    "AGENTS.md, CLAUDE.md, .claude/, .agents/ or .af-ci/; don't refactor, reformat, rename or "
                    "delete files, and don't fix low findings. Set `fixed: true` on each finding you fixed, and "
                    "`fix.attempted: true` with a one-line summary. The pipeline turns your edits into one "
                    "commit and reviews the new head again. If nothing needs fixing, change no file.")
    else:
        why = "a CI fix commit is already on this pull request" if prior_fix else "fixing is turned off"
        fix_text = (f"Don't edit any file ({why}). Set `fix.attempted: false`, `fix.summary: \"\"` and "
                    "`fixed: false` on every finding.")
    if judge:
        judge_text = ("You are also the risk judge (step 3): decide how much human attention this pull request "
                      "needs.")
    else:
        judge_text = (f"The floor is already `{rep['floor']}` ({cats}), so the risk judge is skipped: set "
                      f"`risk.tier` to `{rep['floor']}` and fill in the rest of the packet from your review.")
    prompt = _prompt({
        "repo": repo, "number": number, "head": head, "base": info.get("base") or "main", "in_dir": IN_DIR,
        "floor": rep["floor"], "categories": cats, "files": files or "  (none)",
        "lines": rep["additions"] + rep["deletions"], "nfiles": rep["files"], "fix_text": fix_text,
        "judge_text": judge_text, "schema_version": rpk.SCHEMA,
        "code_classes": ", ".join((rep.get("low_limits") or {}).get("code_classes") or []) or "none",
    })
    (out / "prompt.md").write_text(prompt, encoding="utf-8")
    schema = json.dumps(output_schema(), separators=(",", ":"))
    (out / "schema.json").write_text(schema, encoding="utf-8")
    tools = "Read,Grep,Glob" + (",Edit(/**)" if fix_allowed else "")
    security = security_needed(rep)
    sec_prompt = sec_schema = ""
    if security:
        sec_cats = ", ".join(c["id"] for c in rep["categories"] if c["id"] in SECURITY_CATEGORIES)
        sec_prompt = _prompt({"repo": repo, "number": number, "head": head, "base": info.get("base") or "main",
                              "in_dir": IN_DIR, "categories": sec_cats}, SECURITY_PROMPT_FILE)
        sec_schema = json.dumps(security_schema(), separators=(",", ":"))
        (out / "security-prompt.md").write_text(sec_prompt, encoding="utf-8")
        (out / "security-schema.json").write_text(sec_schema, encoding="utf-8")
    return {"repo": repo, "number": number, "head_sha": head, "floor": rep["floor"], "judge": judge,
            "model": "opus" if judge else "sonnet", "fix_allowed": fix_allowed, "prior_ci_fix": prior_fix,
            "allowed_tools": tools, "prompt": prompt, "schema": schema, "draft": pr_doc["draft"],
            "security": security, "security_prompt": sec_prompt, "security_schema": sec_schema}


def _collect_security(text, wanted) -> dict:
    """The security review's structured output, or why there is none. Never raises: a failed security review
    is recorded (ran false) and the trusted side waits for a person."""
    doc = {"wanted": bool(wanted), "ran": False, "complete": False, "findings": [], "skipped": [], "error": None}
    if not wanted:
        return doc
    if not (text or "").strip():
        doc["error"] = "the security review returned no structured output (it failed, timed out or was skipped)"
        return doc
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise AFError("not an object")
        doc["findings"] = normalize_security(data.get("findings"))
    except (ValueError, AFError) as e:
        doc["error"] = f"the security review's output is malformed: {str(e)[:200]}"
        return doc
    doc.update(ran=True, complete=data.get("complete") is True,
               skipped=[str(x)[:200] for x in (data.get("skipped") or [])[:20]])
    return doc


def collect(structured, in_dir, out_dir, workspace=".", fix_allowed=False, model=None, run_id=None,
            security=None, security_wanted=False) -> dict:
    """Check Claude's structured output and write the artifact. The trusted side checks all of it again."""
    if not (structured or "").strip():
        raise AFError("Claude returned no structured output; nothing to collect")
    try:
        data = json.loads(structured)
    except ValueError as e:
        raise AFError(f"Claude's structured output is not JSON: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("packet"), dict):
        raise AFError("Claude's structured output has no packet")
    ind = Path(in_dir)
    pr = json.loads((ind / "pr.json").read_text(encoding="utf-8"))
    floor = json.loads((ind / "floor.json").read_text(encoding="utf-8"))
    packet = _pin_packet(data["packet"], pr)
    rpk.validate(packet)
    findings = normalize_findings(data.get("findings"))
    fix = data.get("fix") if isinstance(data.get("fix"), dict) else {}
    cov = data.get("coverage") if isinstance(data.get("coverage"), dict) else {}
    patch = ""
    if fix_allowed and fix.get("attempted") is True:
        head = _git(workspace, "rev-parse", "HEAD").stdout.strip().lower()
        if head != pr["head_sha"]:
            raise AFError(f"the checkout is at {head[:12]}, not the PR head {pr['head_sha'][:12]}")
        _git(workspace, "add", "-A")
        patch = _git(workspace, "diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "HEAD").stdout
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    doc = {"schema": 1, "repo": pr["repo"], "number": pr["number"], "head_sha": pr["head_sha"],
           "floor": floor.get("floor"), "model": model, "judge": rp.rank(floor.get("floor", "high")) < rp.rank("high"),
           "packet": packet, "findings": findings,
           "fix": {"attempted": fix.get("attempted") is True, "summary": str(fix.get("summary") or "")[:300],
                   "patch": bool(patch.strip())},
           "coverage": {"complete": cov.get("complete") is True,
                        "skipped": [str(x)[:200] for x in (cov.get("skipped") or [])[:50]]},
           "security": _collect_security(security, security_wanted),
           "run_id": run_id, "collected_at": now_iso()}
    (out / "review.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")
    if patch.strip():
        (out / "fix.patch").write_text(patch, encoding="utf-8")
    return {"findings": len(findings), "max_severity": max_severity(findings), "patch": bool(patch.strip()),
            "tier": packet["risk"]["tier"], "complete": doc["coverage"]["complete"], "security": doc["security"]}


def _pin_packet(packet, pr) -> dict:
    """The packet with its PR fields taken from GitHub, not from the model; keys it may not set removed."""
    p = json.loads(json.dumps(packet))
    p["schema"] = rpk.SCHEMA
    p["pr"] = {"repo": pr["repo"], "number": int(pr["number"]), "head_sha": pr["head_sha"],
               "url": pr.get("url") or "", "title": pr.get("title") or "", "author": pr.get("author") or "",
               "base": pr.get("base") or "", "factory": False}
    for k in ("policy", "audit"):
        p.pop(k, None)
    risk = p.get("risk") if isinstance(p.get("risk"), dict) else None
    if risk is not None:
        for k in ("floor", "categories", "escalations", "claimed_tier"):
            risk.pop(k, None)
    p.pop("recorded_at", None)
    val = p.get("validation")
    if isinstance(val, dict):
        val["checks"] = []  # CI state comes from GitHub in the trusted half, never from the model
    return p


# ------------------------------------------------------------------ diff helpers

def new_side_lines(diff_text) -> dict:
    """{path: set of new-file line numbers the diff shows}: where an inline review comment can go."""
    out, path = {}, None
    for raw in (diff_text or "").splitlines():
        if raw.startswith("diff --git "):
            a, b = rp._git_header_paths(raw)
            path = b or a
            continue
        if raw.startswith("+++ ") and path is not None:
            p = raw[4:].strip()
            if p != "/dev/null":
                q = rp._unquote(p)
                path = q[2:] if q.startswith("b/") else q
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", raw)
        if m and path is not None:
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            out.setdefault(path, set()).update(range(start, start + count))
    return out


def diff_positions(diff_text) -> dict:
    """{line number in the diff text: (path, new-file line)} for each added or context line of a hunk."""
    out, path, new = {}, None, None
    for i, raw in enumerate((diff_text or "").splitlines(), 1):
        if raw.startswith("diff --git "):
            a, b = rp._git_header_paths(raw)
            path, new = b or a, None
            continue
        if new is None and raw.startswith("+++ ") and path is not None:
            p = raw[4:].strip()
            if p != "/dev/null":
                q = rp._unquote(p)
                path = q[2:] if q.startswith("b/") else q
            continue
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
        if m and path is not None:
            new = int(m.group(1))
            continue
        if new is None:
            continue
        if raw.startswith(("+", " ")):
            out[i] = (path, new)
            new += 1
    return out


def fix_lines(findings, diff_text) -> int:
    """Models often give a finding's position in pr.diff instead of its file line. When a finding's line isn't
    one the diff shows for its file but is a diff position on that same file, use the file line. Returns how many
    were moved."""
    valid, pos, moved = new_side_lines(diff_text), diff_positions(diff_text), 0
    for f in findings:
        if f["line"] and f["line"] not in valid.get(f["path"], ()):
            hit = pos.get(f["line"])
            if hit and hit[0] == f["path"]:
                f["line"] = hit[1]
                moved += 1
    return moved


def _git_patch_paths(patch):
    """The paths git itself would touch with this patch (`git apply --numstat`), or None when git can't read it.
    Header lines alone can lie: a traditional `---`/`+++` section, or `---` lines naming another file than the
    `diff --git` header, still apply."""
    d = Path(tempfile.mkdtemp(prefix="af-patch-"))
    try:
        f = d / "fix.patch"
        f.write_bytes(patch.encode("utf-8"))
        r = subprocess.run(["git", "apply", "--numstat", "-z", str(f)], cwd=d, env=_git_env(), capture_output=True)
        if r.returncode != 0:
            return None
        parts = r.stdout.decode("utf-8", "replace").split("\0")
        paths, binary, i = [], False, 0
        while i < len(parts):
            rec = parts[i]
            if not rec:
                i += 1
                continue
            cols = rec.split("\t")
            if len(cols) == 3 and cols[2] == "":  # rename or copy: the two paths follow as their own fields
                paths += [x for x in parts[i + 1:i + 3] if x]
                i += 3
            else:
                paths.append(cols[-1])
                i += 1
            binary = binary or cols[0] == "-"
        return {"paths": paths, "binary": binary}
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _forbidden_globs(policy):
    globs = list(FIX_FORBIDDEN)
    for cid in FIX_FORBIDDEN_CATEGORIES:
        globs += (policy["categories"].get(cid) or {}).get("paths", [])
    return globs


def _path_problems(paths, policy) -> list:
    problems = []
    if len(set(paths)) > MAX_PATCH_FILES:
        problems.append(f"the patch touches more than {MAX_PATCH_FILES} files")
    globs = _forbidden_globs(policy)
    for p in sorted(set(paths)):
        if p.startswith("/") or ".." in p.split("/") or "\\" in p:
            problems.append(f"{p}: not a plain repository path")
        elif any(rp.path_matches(p, g) for g in globs):
            problems.append(f"{p}: CI fixes may not touch CI, policy, agent, secret or infrastructure files")
    return problems


def patch_problems(patch, policy) -> list:
    """Why a fix patch can't be applied by CI, or [] when it can: only edits of regular text files and new
    regular files, nothing in .github/, the review's inputs, policy, agent, secret or infra files. Checks the
    paths both in the headers and as git reads them; apply_fix checks what was actually staged as well."""
    problems = []
    if len(patch.encode("utf-8")) > MAX_PATCH:
        problems.append(f"the patch is over {MAX_PATCH // 1000} KB")
    paths = []
    for raw in patch.splitlines():
        if raw.startswith("diff --git "):
            a, b = rp._git_header_paths(raw)
            if not a or not b:
                problems.append("a file header could not be read")
            paths += [x for x in (a, b) if x]
        elif raw.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            problems.append("the patch renames or copies a file")
        elif raw.startswith(("deleted file mode", "old mode", "new mode")):
            problems.append("the patch deletes a file or changes a file mode")
        elif raw.startswith("new file mode") and raw.split()[-1] != "100644":
            problems.append("the patch adds a symlink, submodule or executable file")
        elif raw.startswith("index ") and raw.rstrip().endswith((" 120000", " 160000")):
            problems.append("the patch touches a symlink or submodule")
        elif raw.startswith(("GIT binary patch", "Binary files ")):
            problems.append("the patch changes a binary file")
    paths = sorted(set(paths))
    if not paths:
        problems.append("the patch changes no file")
    seen = _git_patch_paths(patch) if paths else None
    if paths and seen is None:
        problems.append("git can't read the patch")
    elif seen:
        if seen["binary"]:
            problems.append("the patch changes a binary file")
        if set(seen["paths"]) - set(paths):
            problems.append("the patch changes files its `diff --git` headers don't name")
        paths = sorted(set(paths) | set(seen["paths"]))
    problems += _path_problems(paths, policy)
    return sorted(set(problems))


def _policy(pol_text, where):
    g = rp.load_global()
    repo_doc = rp.parse_policy(pol_text, where or "repo policy") if pol_text is not None else None
    return rp.merge(g, repo_doc)[0]


# ------------------------------------------------------------------ GitHub reads (trusted half)

def _check_keys(c) -> set:
    keys = {c["name"]}
    if c.get("app"):
        keys.add(f"app:{c['app']}")
    if c.get("workflow"):
        keys.add(f"workflow:{c['workflow']}")
    if c.get("kind") == "status":
        keys.add(f"status:{c['name']}")
    return keys


def _validates(c, not_validation, only=()) -> bool:
    keys = _check_keys(c)
    if keys & set(not_validation):
        return False
    return bool(keys & set(only)) if only else True


def ci_state(gh, repo, sha, exclude=(), not_validation=(), only=()) -> dict:
    """CI on a head, leaving out this pipeline's own workflows (`exclude`: workflow file paths).

    `not_validation` names checks that must not fail but don't validate behavior (a check name, or app:<slug>,
    such as app:gitguardian for a secret scanner): they never make CI green. `only`, when given, lists the checks
    that do validate (check names, app:<slug>, workflow:<path>, status:<context>); every other check must
    still not fail or be pending, but can't make CI green.
    state: green (a validating check passed, nothing failed or pending), none (no validating check ran: no CI
    applies), pending, failed, or unknown (an error, or more runs than one page shows)."""
    exclude = {e.strip() for e in exclude if e and e.strip()}
    not_validation = {n.strip() for n in not_validation if n and n.strip()}
    only = {n.strip() for n in only if n and n.strip()}
    try:
        wruns = (_j(gh, f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100") or {}).get("workflow_runs") or []
        suite_path = {r.get("check_suite_id"): str(r.get("path") or "").split("@")[0] for r in wruns}
        skip = {sid for sid, path in suite_path.items() if path in exclude}
        got = _j(gh, f"repos/{repo}/commits/{sha}/check-runs?per_page=100") or {}
        status = _j(gh, f"repos/{repo}/commits/{sha}/status") or {}
    except (AFError, ValueError, AttributeError, TypeError) as e:
        return {"state": "unknown", "checks": [], "detail": str(e)[:200]}
    runs = got.get("check_runs") or []
    if (got.get("total_count") or 0) > len(runs):
        return {"state": "unknown", "checks": [], "detail": "more check runs than one page shows"}
    mine = [r for r in runs if (r.get("check_suite") or {}).get("id") not in skip]
    checks = [{"name": r.get("name") or "?", "status": r.get("status"), "conclusion": r.get("conclusion"),
               "app": (r.get("app") or {}).get("slug"), "kind": "check",
               "workflow": suite_path.get((r.get("check_suite") or {}).get("id"))} for r in mine]
    statuses = status.get("statuses") or []
    checks += [{"name": s.get("context") or "?", "status": "completed" if s.get("state") != "pending" else "pending",
                "conclusion": {"success": "success", "pending": None}.get(s.get("state"), "failure"),
                "kind": "status"} for s in statuses]
    if any(c["status"] == "completed" and c["conclusion"] not in GREEN for c in checks):
        state = "failed"
    elif any(c["status"] != "completed" for c in checks):
        state = "pending"
    elif any(c["conclusion"] == "success" and _validates(c, not_validation, only) for c in checks):
        state = "green"
    else:
        state = "none"  # no validating check ran, or all were skipped: no CI applies to this head
    for c in checks:
        c["validates"] = _validates(c, not_validation, only)
    return {"state": state, "checks": checks, "detail": ""}


def _mergeable_state(gh, repo, number, tries=4):
    pr = {}
    for i in range(tries):
        pr = _j(gh, f"repos/{repo}/pulls/{number}") or {}
        if pr.get("mergeable_state") not in (None, "unknown"):
            break
        if i < tries - 1:
            time.sleep(3)  # GitHub computes mergeability lazily after the first read
    return pr


def tripwires(gh, repo, cleared_at=None, now=None) -> list:
    """Reverts of PRs this pipeline merged (label af:auto-merged) within 7 days of their merge, found after
    AF_TRIPWIRE_CLEARED_AT. Any one stops CI merges in the repo until Juan moves that variable. An error reading
    them is itself a reason to wait (fail closed)."""
    from . import vcs_local as vl
    from .review_calibrate import REVERT_SUBJECT_RE
    at = _now(now)
    cleared = parse_iso(cleared_at) if cleared_at else None
    since = (at - datetime.timedelta(days=TRIPWIRE_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    try:
        issues = _j(gh, f"repos/{repo}/issues?labels={quote(AUTO_LABEL)}&state=closed&since={since}&per_page=50") or []
        for it in issues:
            if not isinstance(it, dict) or not it.get("pull_request"):
                continue
            n = it["number"]
            pr = _j(gh, f"repos/{repo}/pulls/{n}") or {}
            t0 = parse_iso(pr.get("merged_at"))
            msha = (pr.get("merge_commit_sha") or "").lower()
            if not t0 or not msha:
                continue
            head = ((pr.get("head") or {}).get("sha") or "").lower()
            subject = ((_j(gh, f"repos/{repo}/commits/{msha}") or {}).get("commit") or {}).get("message", "")
            subject = subject.splitlines()[0] if subject else ""
            until = (t0 + datetime.timedelta(days=TRIPWIRE_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
            base = (pr.get("base") or {}).get("ref") or "main"
            commits = _j(gh, f"repos/{repo}/commits?sha={quote(base, safe='')}&since={pr['merged_at']}"
                             f"&until={until}&per_page=100") or []
            reverts_pr = re.compile(rf"^Reverts\s+{re.escape(repo)}#{n}\b", re.M | re.I)
            for c in commits:
                msg = ((c.get("commit") or {}).get("message") or "")
                when = parse_iso(((c.get("commit") or {}).get("committer") or {}).get("date"))
                if (c.get("sha") or "").lower() == msha or (cleared and when and when < cleared):
                    continue
                first = msg.splitlines()[0] if msg else ""
                rv = vl.REVERT_SHA_RE.search(msg)
                hit = bool(rv) and any(x and (x.startswith(rv.group(1).lower()) or rv.group(1).lower().startswith(x))
                                       for x in (msha, head))
                sm = REVERT_SUBJECT_RE.match(first)
                if hit or (sm and subject and sm.group(1) == subject) or reverts_pr.search(msg):
                    out.append(f"{repo}#{n} (merged by CI) was reverted by {c.get('sha', '')[:12]}")
                    break
    except (AFError, ValueError, AttributeError, TypeError, KeyError) as e:
        out.append(f"could not check reverts of CI merges: {str(e)[:150]}")
    return out


def find_review_run(gh, repo, head, workflow_path) -> dict | None:
    """The newest successful run of the review workflow for this head, from a pull_request in this repo."""
    wf = quote(workflow_path.rsplit("/", 1)[-1], safe="")
    got = _j(gh, f"repos/{repo}/actions/workflows/{wf}/runs?head_sha={head}&event=pull_request&per_page=30") or {}
    runs = [r for r in got.get("workflow_runs") or []
            if (r.get("head_sha") or "").lower() == head and r.get("conclusion") == "success"
            and ((r.get("head_repository") or {}).get("full_name") or "").lower() == repo.lower()
            and str(r.get("path") or "").split("@")[0] == workflow_path]
    runs.sort(key=lambda r: (r.get("run_number") or 0, r.get("run_attempt") or 0), reverse=True)
    return runs[0] if runs else None


def download_review(repo, run_id, dest) -> Path:
    """Download the review artifact of a run into dest (a fresh folder) with the gh CLI."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    _run(["gh", "run", "download", str(run_id), "-R", repo, "-n", ARTIFACT, "-D", str(dest)])
    return dest


def load_review(folder, repo, number, head) -> dict:
    """review.json (and fix.patch) from an untrusted artifact: bounded, typed, and for this PR and head."""
    f = Path(folder) / "review.json"
    if not f.is_file() or f.stat().st_size > MAX_ARTIFACT:
        raise AFError("the review artifact has no review.json, or it is too large")
    doc = json.loads(f.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("schema") != 1:
        raise AFError("the review artifact is not schema 1")
    if str(doc.get("repo") or "").lower() != repo.lower() or doc.get("number") != number \
            or str(doc.get("head_sha") or "").lower() != head:
        raise AFError("the review artifact is for another pull request or head")
    pr = {"repo": repo, "number": number, "head_sha": head}
    raw_packet = doc.get("packet") if isinstance(doc.get("packet"), dict) else {}
    reviewed_base = raw_packet["pr"].get("base") if isinstance(raw_packet.get("pr"), dict) else None
    packet = _pin_packet(raw_packet, pr)
    rpk.validate(packet)
    fix = doc.get("fix") if isinstance(doc.get("fix"), dict) else {}
    cov = doc.get("coverage") if isinstance(doc.get("coverage"), dict) else {}
    patch = ""
    pf = Path(folder) / "fix.patch"
    if pf.is_file():
        if pf.stat().st_size > MAX_PATCH:
            patch = "\0too-large"
        else:
            patch = pf.read_text(encoding="utf-8", errors="replace")
    return {"packet": packet, "base": reviewed_base, "findings": normalize_findings(doc.get("findings")),
            "fix": {"attempted": fix.get("attempted") is True, "summary": rpk.clean(fix.get("summary"), 300)},
            "coverage": {"complete": cov.get("complete") is True,
                         "skipped": [rpk.clean(x, 200) for x in (cov.get("skipped") or [])[:20]
                                     if isinstance(x, str)]},
            "model": doc.get("model") if doc.get("model") in ("opus", "sonnet") else None,
            "security": _load_security(doc.get("security")), "patch": patch}


def _load_security(raw) -> dict:
    """The artifact's security block, re-checked. Whether it was needed is decided by the trusted side's floor."""
    sec = raw if isinstance(raw, dict) else {}
    out = {"ran": sec.get("ran") is True, "complete": sec.get("complete") is True, "findings": [],
           "skipped": [rpk.clean(x, 200) for x in (sec.get("skipped") or [])[:20] if isinstance(x, str)],
           "error": rpk.clean(sec.get("error"), 300) if isinstance(sec.get("error"), str) else None}
    if out["ran"]:
        try:
            out["findings"] = normalize_security(sec.get("findings"))
        except AFError as e:
            out.update(ran=False, error=f"malformed security findings: {str(e)[:200]}")
    return out


def read_sticky(gh, repo, number) -> tuple:
    """(comment id or None, body, hidden packet blob or None) of the bot's review comment."""
    comments = review._lines(gh, f"repos/{repo}/issues/{number}/comments?per_page=100",
                             ".[] | {id: .id, u: .user.login, b: (.body // \"\")} | @json")
    c = review.find_review_comment(comments, BOT)
    if not c:
        return None, "", None
    return c["id"], c.get("b") or "", decode_blob(c.get("b") or "")


def decode_blob(body):
    m = PACKET_RE.search(body or "")
    if not m:
        return None
    try:
        doc = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


def encode_blob(doc) -> str:
    return f"<!-- af-packet:v1:{base64.b64encode(json.dumps(doc, separators=(',', ':')).encode()).decode()} -->"


# ------------------------------------------------------------------ the gate

def _links():
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo, run = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID")
    return f"{server}/{repo}/actions/runs/{run}" if repo and run else None


def pr_from_event(event_path, repo, gh=None):
    """The PR number a trusted run is about: workflow_run (from a same-repo pull_request), status (a commit
    status such as Xcode Cloud's finished on a PR head) or workflow_dispatch."""
    ev = json.loads(Path(event_path).read_text(encoding="utf-8"))
    if isinstance(ev.get("sha"), str) and "context" in ev and "state" in ev:
        if ev["state"] == "pending":
            return None, "a pending status changes nothing"
        sha = ev["sha"].lower()
        pulls = _j(_gh(gh), f"repos/{repo}/commits/{sha}/pulls") or []
        nums = [p["number"] for p in pulls if p.get("state") == "open"
                and ((p.get("head") or {}).get("sha") or "").lower() == sha
                and (((p.get("head") or {}).get("repo") or {}).get("full_name") or "").lower() == repo.lower()]
        return (nums[0], None) if nums else (None, "the status is not on an open same-repo pull request's head")
    wr = ev.get("workflow_run")
    if isinstance(wr, dict):
        if wr.get("event") != "pull_request":
            return None, f"the triggering run came from {wr.get('event')}, not a pull request"
        if ((wr.get("head_repository") or {}).get("full_name") or "").lower() != repo.lower():
            return None, "the triggering run is from a fork; CI reviews same-repo pull requests only"
        nums = [p.get("number") for p in wr.get("pull_requests") or [] if isinstance(p.get("number"), int)]
        return (nums[0], None) if nums else (None, "the triggering run names no pull request")
    n = str(((ev.get("inputs") or {}).get("pr")) or "").strip().lstrip("#")
    return (int(n), None) if n.isdigit() else (None, "no pull request number given")


def gate(repo, number, review_workflow, mode=None, exclude=(), not_validation=(), cleared_at=None, merge_method="squash",
         allow_fix=True, fix_note=None, dry_run=False, gh=None, now=None, workdir=None, artifact=None,
         record_only=False, ci_checks=(), wait_reason=None) -> dict:
    """Record the review of the PR's current head and decide: fix, merge or wait. Writes to GitHub with the
    workflow token only (comment, label, inline findings), never with the merge PAT, and nothing on dry_run.
    `artifact` is a folder already holding the review artifact (tests and local dry runs); otherwise the newest
    successful review run for the head is found and its artifact downloaded. record_only never merges (the
    fallback after a failed fix push or merge): a passing gate then says the next run merges. wait_reason is
    one more reason to wait (a failed merge). ci_checks, when given, are the only checks that make CI green."""
    gh = _gh(gh)
    mode = (mode or DEFAULT_MODE).strip().lower()
    mode_note = None
    if mode not in MODES:
        mode_note = f"AF_AUTO_MERGE={mode!r} is not one of {', '.join(MODES)}; treated as off"
        mode = "off"
    if merge_method not in MERGE_METHODS:
        raise AFError(f"merge method must be one of {', '.join(MERGE_METHODS)}")
    work = Path(workdir or tempfile.mkdtemp(prefix="af-gate-"))
    work.mkdir(parents=True, exist_ok=True)
    out = {"repo": repo, "number": number, "action": "none", "mode": mode, "dry_run": bool(dry_run),
           "reasons": [], "notes": [mode_note] if mode_note else [], "writes": []}
    pr = _mergeable_state(gh, repo, number)
    head = ((pr.get("head") or {}).get("sha") or "").lower()
    out.update(head_sha=head, url=pr.get("html_url") or f"https://github.com/{repo}/pull/{number}",
               branch=(pr.get("head") or {}).get("ref"), merge_method=merge_method)
    if pr.get("state") != "open":
        out["skipped"] = f"the pull request is {'merged' if pr.get('merged') else pr.get('state')}"
        return out
    if ((pr.get("head") or {}).get("repo") or {}).get("full_name", "").lower() != repo.lower():
        out["skipped"] = "the pull request is from a fork; CI reviews same-repo pull requests only"
        return out
    if pr.get("draft"):
        out["skipped"] = "the pull request is a draft"
        return out

    # The review of this exact head: an artifact, untrusted.
    if artifact:
        folder, run = Path(artifact), {"id": None, "html_url": None}
    else:
        run = find_review_run(gh, repo, head, review_workflow)
        if not run:
            out["skipped"] = f"no successful review run for head {head[:12]} yet"
            return out
        folder = download_review(repo, run["id"], work / f"artifact-{run['id']}")
    rev = load_review(folder, repo, number, head)
    out["review_run"] = run.get("html_url")
    diff, pol_text, where, info = review.pr_source(out["url"], gh=gh)
    if (info["head_sha"] or "").lower() != head or info["base"] != pr["base"]["ref"]:
        raise AFError("the PR head or base changed while reading the review policy")
    base = info["base"]
    if rev["base"] != base:
        out["reasons"].append(f"reviewed against base {rev['base'] or '?'}, not {base}: push a new commit")
    policy = _policy(pol_text, where)
    _cid, _body, blob = read_sticky(gh, repo, number)

    # One fix commit per PR, applied by the trusted side only after these checks.
    patch = rev["patch"]
    fix_info = {"present": bool(patch.strip()), "summary": rev["fix"]["summary"]}
    if patch.strip():
        problems = patch_problems(patch, policy) if not patch.startswith("\0") else ["the patch is too large"]
        messages = review._lines(gh, f"repos/{repo}/pulls/{number}/commits?per_page=100",
                                 ".[] | .commit.message | @json")
        skipped_here = isinstance(blob, dict) and (blob.get("fix_skipped") or {}).get("head_sha") == head
        if any(FIX_TRAILER_RE.search(m or "") for m in messages if isinstance(m, str)):
            problems.append("a CI fix commit is already on this pull request")
        if skipped_here:
            problems.append("an earlier run could not apply it: " + str(blob["fix_skipped"].get("reason"))[:200])
        if not allow_fix:
            problems.append(fix_note or "fixing is turned off for this run")
        if mode == "off":
            problems.append("AF_AUTO_MERGE is off, so CI pushes no fix")
        problems += out["reasons"]
        if not problems:
            (work / "fix.patch").write_text(patch, encoding="utf-8")
            out.update(action="fix", patch=str(work / "fix.patch"), fix_summary=rev["fix"]["summary"] or "CI review fix")
            if not dry_run:
                note = (f"## Risk review: fixing\n\nThe CI review found something it could fix and is pushing one "
                        f"commit to `{out['branch']}` (head `{head[:12]}`): {rev['fix']['summary'] or 'a fix'}. The "
                        "new head gets a full review, with no further fix.")
                body = "\n".join([rpk.REVIEW_MARKER, note, "", encode_blob(
                    {"v": 1, "head_sha": head, "state": "fixing", "review_run": run.get("id"),
                     "recorded_at": now_iso()}), rpk.FACTORY_MARKER])
                out["writes"].append(review.upsert_comment(gh, repo, number, body, viewer=BOT))
            return out
        fix_info["refused"] = problems

    # Record: floor from GitHub, CI from GitHub, the rules from review_packet.
    report = review.floor_report(diff, pol_text, where)
    try:
        ci = ci_state(gh, repo, head, exclude=[review_workflow, *exclude], not_validation=not_validation,
                      only=ci_checks)
    except (AttributeError, TypeError, ValueError):
        ci = {"state": "unknown", "checks": [], "detail": "malformed CI response"}
    packet = rev["packet"]
    packet["validation"]["checks"] = [
        {"name": c["name"][:120] + ("" if c["validates"] else " (not validation)"), "source": "ci",
         "result": "pass" if c["conclusion"] in GREEN else ("fail" if c["status"] == "completed" else "not_run"),
         "detail": f"{c['status']}/{c['conclusion'] or '-'} on {head[:12]}"} for c in ci["checks"][:20]]
    packet["validation"]["independent"] = ci["state"] == "green"
    # Findings describe this head. A fix the review made was not applied to it (a pushed fix makes a new head), so
    # every finding counts as open here, whatever the review said it fixed.
    findings = [{**f, "fix_not_applied": f["fixed"], "fixed": False} for f in rev["findings"]]
    fix_lines(findings, diff)
    fix_lines(rev["security"]["findings"], diff)
    # The security review (decision 12): needed by this floor, whatever the artifact says; its findings are concerns.
    sec = rev["security"]
    sec["needed"] = security_needed(report)
    if sec["needed"] and sec["ran"]:
        packet.setdefault("concerns", [])
        for f in sec["findings"]:
            where = f["path"] + (f":{f['line']}" if f["line"] else "")
            packet["concerns"].append({"severity": f["severity"],
                                       "text": f"Security ({f['category']}): {f['title']} at {where}"[:300]})
    worst = max_severity(findings)
    ci_review = {"ran": True, "complete": rev["coverage"]["complete"], "max_severity": worst}
    recorded = rpk.apply_rules(packet, report, "ci", ci_green=ci["state"], ci_review=ci_review)
    tier = recorded["risk"]["tier"]
    from .review_calibrate import audit_pick
    sampled = tier == "low" and audit_pick(repo, number)
    recorded["audit"] = {"sampled": bool(sampled)}

    # The gate.
    reasons = out["reasons"]
    reasons += review_checks.block_reasons(gh, repo, number, pr, info["base_sha"], head, policy["required_checks"])
    allowed = {"off": (), "dry-run": ("low",), "low": ("low",), "medium": ("low", "medium")}[mode]
    if not allowed:
        reasons.append("AF_AUTO_MERGE is off")
    elif tier not in allowed:
        reasons.append(f"risk `{tier}`: CI merges only {' and '.join(allowed)} (AF_AUTO_MERGE={mode})")
    default = ((pr.get("base") or {}).get("repo") or {}).get("default_branch")
    if not default or base != default:
        reasons.append(f"the base is `{base or '?'}`, not the default branch `{default or '?'}`")
    if wait_reason:
        reasons.append(str(wait_reason)[:300])
    ms = (pr.get("mergeable_state") or "unknown").lower()
    if ms not in MERGEABLE:
        reasons.append(f"GitHub's merge state is `{ms}` (conflicts, behind, blocked or not computed yet)")
    if ci["state"] == "none" and tier != "low":
        reasons.append("no CI check applies to this head, which only a low tier allows")
    elif ci["state"] not in ("green", "none"):
        reasons.append(f"CI is {ci['state']} on this head" + (f" ({ci['detail']})" if ci["detail"] else ""))
    high = [f for f in findings if f["severity"] in ("critical", "high") and not f["fixed"]]
    high += [c for c in recorded.get("concerns") or [] if c["severity"] in ("critical", "high")]
    if high:
        reasons.append(f"{len(high)} critical or high finding(s) or concern(s)")
    if sec["needed"] and not sec["ran"]:
        reasons.append("the security review this floor needs did not finish on this head"
                       + (f" ({sec['error']})" if sec.get("error") else ""))
    if sampled:
        reasons.append("picked for the 1-in-10 audit of low-tier merges: a person reviews and merges it")
    for t in tripwires(gh, repo, cleared_at, now):
        reasons.append(f"tripwire: {t}; CI merges stay off until AF_TRIPWIRE_CLEARED_AT is moved past it")

    # Inline findings (medium and up, on a line the diff shows), then the thread check.
    valid = new_side_lines(diff)
    inline = [f for f in findings if f["severity"] in MEDIUM_UP and not f["fixed"]
              and f["line"] in valid.get(f["path"], ())]
    posted = _post_findings(gh, repo, number, head, inline, dry_run)
    out["writes"] += posted["writes"]
    from .review_gate import _threads_resolved
    try:
        unresolved = _threads_resolved(gh, repo, number)
    except (AFError, ValueError, AttributeError, TypeError) as e:
        unresolved = None
        reasons.append(f"could not read review threads: {str(e)[:150]}")
    else:
        if unresolved is None:
            reasons.append("more review threads than one page shows: can't tell whether all are resolved")
        unresolved = (unresolved or 0) + (posted["new"] if dry_run else 0)
        if unresolved:
            reasons.append(f"{unresolved} review thread(s) unresolved")

    if not reasons:
        out["action"] = "merge" if mode in ("low", "medium") and not record_only else "none"
        verdict = ("merging" if out["action"] == "merge" else "would merge (dry run)" if mode == "dry-run"
                   else "merges on the next gate run")
    else:
        verdict = "waits for a person"
    out.update(tier=tier, floor=recorded["risk"]["floor"], claimed_tier=recorded["risk"]["claimed_tier"],
               escalations=recorded["risk"]["escalations"], ci=ci["state"], verdict=verdict, audit_sampled=sampled,
               findings=len(findings), max_severity=worst)
    blob_doc = {"v": 1, "head_sha": head, "tier": tier, "floor": recorded["risk"]["floor"],
                "claimed_tier": recorded["risk"]["claimed_tier"], "ci": ci["state"], "mode": mode,
                "verdict": verdict, "reasons": reasons, "review_run": run.get("id"), "gate_run": _links(),
                "model": rev["model"], "audit_sampled": bool(sampled), "packet": rev["packet"],
                "findings": findings, "security": sec, "fix": fix_info, "recorded_at": now_iso()}
    if isinstance(blob, dict) and blob.get("fix_skipped"):
        blob_doc["fix_skipped"] = blob["fix_skipped"]
    if fix_note and fix_info["present"]:
        blob_doc["fix_skipped"] = {"head_sha": head, "reason": fix_note[:300]}
    body = compose(recorded, out, findings, inline, ci, rev, fix_info, run.get("html_url"), mode)
    body = _attach_blob(body, blob_doc)
    out["comment"] = body
    if not dry_run:
        out["writes"].append(review.upsert_comment(gh, repo, number, body, viewer=BOT))
        out["writes"] += review.set_label(gh, repo, number, tier)
        if out["action"] == "merge":
            # Labelled before the merge, so the tripwire sees every CI merge even if a later step dies.
            gh([f"repos/{repo}/issues/{number}/labels", "-X", "POST", "-f", f"labels[]={AUTO_LABEL}"])
            out["writes"].append(f"label added: {AUTO_LABEL}")
    return out


def unmark(repo, number, gh=None) -> str:
    """After a failed CI merge: take the af:auto-merged label off again, unless the PR did merge (a merge command
    can fail after GitHub merged it), so the tripwire never loses a CI merge."""
    gh = _gh(gh)
    pr = _j(gh, f"repos/{repo}/pulls/{number}") or {}
    if pr.get("merged") or pr.get("merged_at"):
        return f"label kept: the pull request merged ({pr.get('merge_commit_sha') or '?'})"
    try:
        gh([f"repos/{repo}/issues/{number}/labels/{quote(AUTO_LABEL, safe='')}", "-X", "DELETE"])
    except AFError as e:
        if "404" not in str(e):
            raise
    return f"label removed: {AUTO_LABEL}"


def _attach_blob(body, doc) -> str:
    """Body plus the hidden packet, smaller versions when GitHub's comment limit needs it. A blob whose JSON
    matches a secret pattern is never posted (nor the body: review.secret_hits runs on both)."""
    hits = review.secret_hits(body) + review.secret_hits(json.dumps(doc))
    if hits:
        raise AFError("the review comment or packet matches a secret pattern; nothing was posted")
    tail = "\n" + rpk.FACTORY_MARKER
    for d in (doc, {**doc, "packet": {k: v for k, v in doc["packet"].items()
                                      if k not in ("changes", "regressions", "decisions")}},
              {k: v for k, v in doc.items() if k not in ("packet", "findings")}):
        blob = encode_blob(d)
        if len(body) + len(blob) + len(tail) + 1 <= MAX_GH_COMMENT:
            return body + "\n" + blob + tail
    return body[: MAX_GH_COMMENT - 300] + "\n\n(truncated)\n" + encode_blob({"v": 1, "head_sha": doc["head_sha"],
                                                                            "tier": doc["tier"]}) + tail


def compose(recorded, gate_out, findings, inline, ci, rev, fix_info, review_url, mode) -> str:
    """The sticky comment: tier and merge verdict first, then findings and checks; the packet folded."""
    tier, head = recorded["risk"]["tier"], recorded["pr"]["head_sha"]
    verdict = gate_out.get("verdict") or "waits for a person"
    L = [rpk.REVIEW_MARKER, f"## Risk review: `{tier}` · {verdict}", ""]
    if gate_out["reasons"]:
        L.append("**Merge:** waits for a person:")
        L += [f"- {rpk.clean(r)}" for r in gate_out["reasons"]]
    elif verdict.startswith("would"):
        L.append(f"**Merge:** every gate check passed; `AF_AUTO_MERGE` is `{mode}`, so CI did not merge.")
    elif verdict.startswith("merges on"):
        L.append("**Merge:** every gate check passed; the next run of the gate workflow merges it.")
    else:
        L.append(f"**Merge:** every gate check passed; CI merges with `--match-head-commit {head[:12]}`.")
    for n in gate_out.get("notes") or []:
        L.append(f"- Note: {rpk.clean(n)}")
    L += ["", f"**Findings** ({len(findings)}, CI review on {rev['model'] or 'Claude'}"
              + ("" if rev["coverage"]["complete"] else "; partial review") + ")"]
    inl = {id(f) for f in inline}
    for f in findings[:15]:
        where = f"`{rpk.clean(f['path'], 150)}" + (f":{f['line']}`" if f["line"] else "`")
        tag = " (inline)" if id(f) in inl else ""
        tag += " (its fix was not applied)" if f.get("fix_not_applied") else ""
        L.append(f"- `{f['severity']}` {where} {rpk.clean(f['title'], 200)}{tag}")
    if len(findings) > 15:
        L.append(f"- … {len(findings) - 15} more in the hidden packet")
    if not findings:
        L.append("- none")
    if rev["coverage"]["skipped"]:
        L.append("- Not reviewed: " + ", ".join(rev["coverage"]["skipped"][:10]))
    if fix_info.get("refused"):
        L.append("- Fix not applied: " + "; ".join(rpk.clean(x, 200) for x in fix_info["refused"][:5]))
    sec = rev.get("security") or {}
    if sec.get("needed"):
        if not sec.get("ran"):
            L += ["", "**Security review:** did not finish on this head" + (
                f": {rpk.clean(sec['error'], 200)}" if sec.get("error") else "")]
        else:
            L += ["", f"**Security review** ({len(sec['findings'])} finding(s), confidence 8+"
                      + ("" if sec.get("complete") else "; partial") + ")"]
            for f in sec["findings"][:10]:
                where = f"`{rpk.clean(f['path'], 150)}" + (f":{f['line']}`" if f["line"] else "`")
                L.append(f"- `{f['severity']}` {where} {rpk.clean(f['category'], 60)}: {rpk.clean(f['title'], 200)}")
            if not sec["findings"]:
                L.append("- none")
    L += ["", f"**CI:** `{ci['state']}`" + (": " + ", ".join(
        f"{rpk.clean(c['name'], 80)} ({c['conclusion'] or c['status']})" for c in ci["checks"][:8])
        if ci["checks"] else " (no CI check applies to this head)" if ci["state"] == "none" else "")]
    packet_md = rpk.render(recorded, gate_out["url"] + "/files")
    packet_md = packet_md.replace(rpk.REVIEW_MARKER, "").replace(rpk.FACTORY_MARKER, "").strip()
    packet_md = packet_md.replace("Recorded by agent-factory review record.", "Recorded by the CI risk review.")
    L += ["", "<details><summary>Review packet: floor, factors, validation, concerns</summary>", "", packet_md, "",
          "</details>", ""]
    links = [f"head `{head[:12]}`"]
    if review_url:
        links.append(f"[review run]({review_url})")
    if _links():
        links.append(f"[gate run]({_links()})")
    links.append(f"`AF_AUTO_MERGE={mode}`")
    L.append("<sub>" + " · ".join(links) + "</sub>")
    return "\n".join(L)


def _post_findings(gh, repo, number, head, inline, dry_run) -> dict:
    """One review with an inline comment per finding not posted before (deduped by path and title)."""
    res = {"new": 0, "writes": []}
    if not inline:
        return res
    seen = set()
    for c in review._lines(gh, f"repos/{repo}/pulls/{number}/comments?per_page=100",
                           ".[] | {u: .user.login, b: (.body // \"\")} | @json"):
        if c.get("u") == BOT:
            seen.update(FINDING_KEY_RE.findall(c.get("b") or ""))
    todo = [f for f in inline if finding_key(f) not in seen]
    res["new"] = len(todo)
    if not todo or dry_run:
        return res
    comments = [{"path": f["path"], "line": f["line"], "side": "RIGHT",
                 "body": f"**`{f['severity']}`** {rpk.clean(f['title'], 200)}\n\n{clean_block(f['body'])}\n\n"
                         f"<sub>CI risk review</sub>\n<!-- af-finding:{finding_key(f)} -->"} for f in todo]
    payload = {"commit_id": head, "event": "COMMENT", "body": "", "comments": comments}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as t:
        json.dump(payload, t)
    try:
        gh([f"repos/{repo}/pulls/{number}/reviews", "-X", "POST", "--input", t.name])
        res["writes"].append(f"inline findings posted: {len(todo)}")
    finally:
        os.unlink(t.name)
    return res


def record_fix_skip(repo, number, head, reason, gh=None, dry_run=False) -> str:
    """Remember on the sticky comment that this head's fix patch could not be applied, so re-gates don't retry."""
    gh = _gh(gh)
    cid, body, blob = read_sticky(gh, repo, number)
    doc = dict(blob or {"v": 1, "head_sha": head})
    doc["fix_skipped"] = {"head_sha": head, "reason": str(reason)[:300]}
    new = (PACKET_RE.sub("", body).replace(rpk.FACTORY_MARKER, "").rstrip() if body else rpk.REVIEW_MARKER)
    new = new + "\n" + encode_blob(doc) + "\n" + rpk.FACTORY_MARKER
    if dry_run:
        return "dry run: fix skip not recorded"
    return review.upsert_comment(gh, repo, number, new, viewer=BOT)


# ------------------------------------------------------------------ fix and merge (trusted half)

def apply_fix(clone, patch_file, head_sha, summary, run_url, repo=None) -> dict:
    """Commit a fix patch in a fresh clone at the PR head. Checks the patch again; never pushes."""
    patch = Path(patch_file).read_text(encoding="utf-8")
    problems = patch_problems(patch, _policy(None, None))
    if problems:
        raise AFError("fix patch refused: " + "; ".join(problems))
    at = _git(clone, "rev-parse", "HEAD").stdout.strip().lower()
    if at != head_sha.lower():
        raise AFError(f"the clone is at {at[:12]}, not the reviewed head {head_sha[:12]}")
    _git(clone, "apply", "--check", "--whitespace=nowarn", str(patch_file))
    _git(clone, "apply", "--index", "--whitespace=nowarn", str(patch_file))
    staged = _staged_problems(clone)
    if staged:
        _git(clone, "reset", "-q", "--hard", head_sha)
        raise AFError("fix patch refused after applying it: " + "; ".join(staged))
    title = re.sub(r"\s+", " ", summary or "apply the CI review's fix").strip()[:72]
    msg = (f"fix: {title}\n\nOne fix commit from the CI risk review of {head_sha[:12]}. The new head is reviewed "
           f"again; CI pushes no further fix to this pull request.\n\n{FIX_TRAILER}: {run_url or head_sha}\n")
    r = _run(["git", "-c", f"core.hooksPath={os.devnull}", "-c", "user.name=github-actions[bot]",
              "-c", f"user.email={BOT_EMAIL}", "-c", "commit.gpgsign=false", "-C", str(clone),
              "commit", "--no-verify", "-q", "-F", "-"], env=_git_env(), input_text=msg)
    sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
    return {"commit": sha, "files": len({p for p in re.findall(r"^diff --git a/(\S+)", patch, re.M)}),
            "output": r.stdout.strip()}


def _staged_problems(clone) -> list:
    """What the applied patch really staged: only modified files whose mode didn't change and new regular
    files, in allowed paths."""
    raw = _git(clone, "diff", "--cached", "--raw", "-z", "--no-renames", "HEAD").stdout
    parts = [x for x in raw.split("\0")]
    problems, paths, i = [], [], 0
    while i < len(parts) - 1:
        meta, path = parts[i], parts[i + 1]
        i += 2
        if not meta.startswith(":"):
            continue
        old_mode, new_mode, _o, _n, status = meta[1:].split()[:5]
        paths.append(path)
        if status == "A" and new_mode != "100644":
            problems.append(f"{path}: a new file that is not a regular file ({new_mode})")
        elif status == "M" and (old_mode != new_mode or new_mode in ("120000", "160000")):
            problems.append(f"{path}: a mode change, symlink or submodule")
        elif status not in ("A", "M"):
            problems.append(f"{path}: status {status} (only edits and new files are allowed)")
    if not paths:
        problems.append("the patch staged no change")
    return problems + _path_problems(paths, _policy(None, None))


def mark_merged(repo, number, merge_sha=None, gh=None, dry_run=False) -> list:
    """After the PAT merge: the af:auto-merged label, and the comment and hidden packet say CI merged it."""
    gh = _gh(gh)
    if dry_run:
        return [f"dry run: would label {AUTO_LABEL} and update the comment"]
    done = []
    gh([f"repos/{repo}/issues/{number}/labels", "-X", "POST", "-f", f"labels[]={AUTO_LABEL}"])
    done.append(f"label added: {AUTO_LABEL}")
    cid, body, blob = read_sticky(gh, repo, number)
    if cid:
        doc = dict(blob or {"v": 1})
        doc["merge"] = {"by_ci": True, "merge_commit_sha": merge_sha, "merged_at": now_iso()}
        new = PACKET_RE.sub("", body).replace(rpk.FACTORY_MARKER, "").rstrip()
        new = re.sub(r"^(## Risk review: `\w+` · ).*$", r"\1merged by CI", new, count=1, flags=re.M)
        done.append(review.upsert_comment(gh, repo, number, new + "\n" + encode_blob(doc) + "\n" + rpk.FACTORY_MARKER,
                                          viewer=BOT))
    return done


# ------------------------------------------------------------------ post-merge: Linear and Notion

LINEAR_URL = "https://api.linear.app/graphql"
NOTION_URL = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
KEY_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{1,9})-(\d{1,6})(?![A-Za-z0-9])")


def _http(method, url, headers, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**headers, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise AFError(f"{method} {url.split('?')[0]}: HTTP {e.code}: {detail}")
    except (urllib.error.URLError, OSError) as e:
        raise AFError(f"{method} {url.split('?')[0]}: {e}")
    return json.loads(text) if text.strip() else None


def issue_keys(*texts) -> list:
    """Candidate Linear keys (DEV-252 style), first seen first; branch names are matched case-insensitively."""
    out = []
    for t in texts:
        for m in KEY_RE.finditer(t or ""):
            k = f"{m.group(1).upper()}-{int(m.group(2))}"
            if k not in out:
                out.append(k)
    return out[:5]


def parse_decisions(body) -> list:
    """Bullets under a `## Decisions` (or ###) heading in a PR body, one decision each."""
    lines = (body or "").splitlines()
    out, inside, cur = [], False, None
    for line in lines:
        if re.match(r"^\s{0,3}#{1,6}\s", line):
            if cur:
                out.append(cur)
                cur = None
            inside = bool(re.match(r"^\s{0,3}#{2,3}\s*Decisions\s*:?\s*$", line, re.I))
            continue
        if not inside:
            continue
        m = re.match(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+(.*\S)\s*$", line)
        if m:
            if cur:
                out.append(cur)
            cur = m.group(1)
        elif cur and line.strip() and line.startswith((" ", "\t")):
            cur += " " + line.strip()
        elif not line.strip() and cur:
            out.append(cur)
            cur = None
    if cur:
        out.append(cur)
    out = [re.sub(r"\s+", " ", d).strip() for d in out]
    return [d for d in out if d and d.lower().rstrip(".") not in ("none", "n/a", "no decisions")][:10]


def _plain(rich) -> str:
    return "".join(x.get("plain_text") or (x.get("text") or {}).get("content", "") for x in rich or [])


def _block_text(b) -> str:
    t = b.get("type")
    return _plain((b.get(t) or {}).get("rich_text")) if t else ""


def _notion_children(token, block_id) -> list:
    h = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION}
    out, cursor = [], None
    for _ in range(20):
        q = f"?page_size=100" + (f"&start_cursor={quote(cursor)}" if cursor else "")
        got = _http("GET", f"{NOTION_URL}/blocks/{block_id}/children{q}", h) or {}
        out += got.get("results") or []
        cursor = got.get("next_cursor")
        if not got.get("has_more") or not cursor:
            break
    return out


def notion_shipped(token, hub, line_parts, pr_url, dry_run=False) -> str:
    """Add the PR's line inside the hub page's `Shipped` toggle (replacing a lone "Nothing shipped yet.")."""
    h = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION}
    try:
        blocks = _notion_children(token, hub)
    except AFError as e:
        if "HTTP 404" in str(e):
            raise AFError(f"{e} (share the hub page with the Notion integration)")
        raise
    tog = next((b for b in blocks if _block_text(b).strip().rstrip(":").lower() == "shipped"
                and (b.get("type") == "toggle" or (b.get(b.get("type")) or {}).get("is_toggleable"))), None)
    if not tog:
        raise AFError("the hub page has no `Shipped` toggle")
    items = _notion_children(token, tog["id"]) if tog.get("has_children") else []
    if any(pr_url in json.dumps(b) for b in items):
        return "notion: shipped line already there"
    rich = [{"type": "text", "text": {"content": t, "link": {"url": u} if u else None}} for t, u in line_parts]
    if dry_run:
        return "dry run: would add the shipped line: " + "".join(t for t, _ in line_parts)
    lone = [b for b in items if b.get("type") == "bulleted_list_item"]
    if len(items) == 1 and lone and _block_text(lone[0]).strip().lower().startswith("nothing shipped"):
        _http("PATCH", f"{NOTION_URL}/blocks/{lone[0]['id']}", h, {"bulleted_list_item": {"rich_text": rich}})
        return "notion: shipped line set (replaced the placeholder)"
    _http("PATCH", f"{NOTION_URL}/blocks/{tog['id']}/children", h,
          {"children": [{"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rich}}]})
    return "notion: shipped line added"


def notion_decisions(token, db, hub, decisions, pr_url, date, key, merged_by, dry_run=False) -> list:
    """One Project Decisions row per decision, Approved (the PR merged), deduped by Source and Decision."""
    h = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION}
    done = []
    for d in decisions:
        title = d if len(d) <= 200 else d[:197].rsplit(" ", 1)[0] + "…"
        found = _http("POST", f"{NOTION_URL}/databases/{db}/query", h, {"filter": {"and": [
            {"property": "Source", "url": {"equals": pr_url}},
            {"property": "Decision", "title": {"equals": title}}]}, "page_size": 1}) or {}
        if found.get("results"):
            done.append(f"notion: decision already there: {title[:60]}")
            continue
        details = f"{d}\n\nFrom {pr_url}, merged {date} by {merged_by}."
        props = {"Decision": {"title": [{"text": {"content": title}}]},
                 "Date": {"date": {"start": date}},
                 "Status": {"select": {"name": "Approved"}},
                 "Area": {"multi_select": [{"name": "Engineering"}]},
                 "Source": {"url": pr_url},
                 "Details": {"rich_text": [{"text": {"content": details[:2000]}}]}}
        if hub:
            props["Project"] = {"relation": [{"id": hub}]}
        if key:
            props["Linear"] = {"rich_text": [{"text": {"content": key}}]}
        if dry_run:
            done.append(f"dry run: would add decision: {title[:80]}")
            continue
        _http("POST", f"{NOTION_URL}/pages", h, {"parent": {"database_id": db}, "properties": props})
        done.append(f"notion: decision added: {title[:60]}")
    return done


def linear_recap(api_key, keys, body, pr_url, dry_run=False) -> str:
    """Post the recap on the first key that is a real Linear issue, once per PR."""
    h = {"Authorization": api_key}
    q = "query($id:String!){issue(id:$id){id identifier url comments(first:100){nodes{body}}}}"
    for k in keys:
        try:
            got = _http("POST", LINEAR_URL, h, {"query": q, "variables": {"id": k}}) or {}
        except AFError as e:
            if "not found" in str(e).lower() and "HTTP 4" in str(e) and "HTTP 401" not in str(e):
                continue  # not an issue key (DEV-1-style words in a branch name); auth errors still raise
            raise
        issue = (got.get("data") or {}).get("issue")
        if not issue:
            continue
        # Only this pipeline's own recap counts: a session's recap usually links the PR too, before it merges.
        mine = f"]({pr_url})"
        if any("**Merged:**" in (c.get("body") or "") and mine in (c.get("body") or "")
               for c in ((issue.get("comments") or {}).get("nodes") or [])):
            return f"linear: recap already on {issue['identifier']}"
        if dry_run:
            return f"dry run: would post the recap on {issue['identifier']}"
        m = "mutation($i:CommentCreateInput!){commentCreate(input:$i){success comment{url}}}"
        res = _http("POST", LINEAR_URL, h, {"query": m, "variables": {"i": {"issueId": issue["id"], "body": body}}}) or {}
        cc = (res.get("data") or {}).get("commentCreate") or {}
        if not cc.get("success"):
            raise AFError(f"linear: commentCreate failed: {json.dumps(res.get('errors'))[:300]}")
        return f"linear: recap posted on {issue['identifier']}: {(cc.get('comment') or {}).get('url')}"
    return "linear: no Linear issue named in the branch, title or body"


def post_merge(repo, sha, hub=None, decisions_db=None, gh=None, dry_run=False, linear_key=None,
               notion_token=None) -> dict:
    """For a push to the default branch: if it is a PR's merge commit, post the Linear recap, the Notion Shipped
    line and Decisions rows, and record the merge in the hidden packet. Each part runs even if another fails."""
    gh = _gh(gh)
    sha = sha.lower()
    pulls = _j(gh, f"repos/{repo}/commits/{sha}/pulls") or []
    pr = next((p for p in pulls if (p.get("merge_commit_sha") or "").lower() == sha and p.get("merged_at")), None)
    out = {"repo": repo, "sha": sha, "lines": [], "failed": []}
    if not pr:
        out["skipped"] = "no pull request was merged as this commit"
        return out
    n, url, title = pr["number"], pr["html_url"], pr.get("title") or ""
    full = _j(gh, f"repos/{repo}/pulls/{n}") or pr
    merged_by = (full.get("merged_by") or {}).get("login") or "?"
    labels = [x.get("name") for x in pr.get("labels") or []]
    by_ci = AUTO_LABEL in labels
    date = (pr.get("merged_at") or now_iso())[:10]
    cid, body, blob = read_sticky(gh, repo, n)
    blob = blob or {}
    tier = blob.get("tier") if blob.get("head_sha") == ((pr.get("head") or {}).get("sha") or "").lower() else None
    tier_text = f"risk `{tier}`" if tier else "no CI risk review of the merged head"
    packet = blob.get("packet") if isinstance(blob.get("packet"), dict) else {}
    objective = rpk.clean(((packet.get("intent") or {}).get("objective")) or "", 500)
    out.update(number=n, url=url, tier=tier, by_ci=by_ci)
    keys = issue_keys((pr.get("head") or {}).get("ref"), title, pr.get("body"))
    key = None

    def part(name, fn):
        try:
            res = fn()
            out["lines"] += res if isinstance(res, list) else [res]
        except Exception as e:  # each part reports its own failure; the others still run
            out["failed"].append(f"{name}: {str(e)[:300]}")

    recap = [f"**Merged:** [{rpk.clean(title, 200)}]({url}) (#{n}) on {date}, "
             + ("by CI (auto-merge)" if by_ci else f"by {merged_by}") + f"; {tier_text}."]
    if objective:
        recap.append(f"**What it does:** {objective}")
    changes = [c for c in packet.get("changes") or [] if isinstance(c, dict)][:6]
    if changes:
        recap.append("**Changes:**\n" + "\n".join(f"- {rpk.clean(c.get('behavior'), 300)}" for c in changes))
    recap.append(f"Merge commit `{sha[:12]}`.")
    if linear_key:
        def do_linear():
            nonlocal key
            res = linear_recap(linear_key, keys, "\n\n".join(recap), url, dry_run=dry_run)
            m = re.search(r"on ([A-Z][A-Z0-9]*-\d+)", res)
            key = m.group(1) if m else None
            return res
        part("linear", do_linear)
    else:
        out["failed"].append("linear: no API key")
    if notion_token and hub:
        parts = [(f"{date} · ", None), (f"{title[:150]} (#{n})", url), (f" · {tier or 'unreviewed'}"
                                                                         + (" · auto-merged" if by_ci else ""), None)]
        part("notion shipped", lambda: notion_shipped(notion_token, hub, parts, url, dry_run=dry_run))
    elif hub:
        out["failed"].append("notion: no token")
    decisions = parse_decisions(pr.get("body"))
    if decisions and notion_token and decisions_db:
        part("notion decisions", lambda: notion_decisions(notion_token, decisions_db, hub, decisions, url, date,
                                                          key or (keys[0] if keys else None), merged_by,
                                                          dry_run=dry_run))
    elif decisions_db:
        out["lines"].append("notion: no `## Decisions` section in the PR body" if not decisions else
                            "notion: decisions skipped (no token)")
    if cid:
        def do_blob():
            doc = dict(blob)
            doc["merge"] = {**(doc.get("merge") or {}), "merged_at": pr.get("merged_at"), "merge_commit_sha": sha,
                            "merged_by": merged_by, "by_ci": by_ci}
            new = PACKET_RE.sub("", body).replace(rpk.FACTORY_MARKER, "").rstrip()
            if dry_run:
                return "dry run: would record the merge in the hidden packet"
            return review.upsert_comment(gh, repo, n, new + "\n" + encode_blob(doc) + "\n" + rpk.FACTORY_MARKER,
                                         viewer=BOT)
        part("github", do_blob)
    return out
