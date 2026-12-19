"""`agent-factory review`: risk-adaptive review (docs/risk-review.md).

Phase 1a: the floor check. Phase 1b: `record`, which validates a judge's packet, recomputes the
floor, applies the tier rules, stores the packet per head sha and posts a `risk:<tier>` label and one
comment kept up to date.

The repository policy is read from the base side of the change (the base ref locally, the PR's
base branch on GitHub), so a change cannot lower its own classification by editing the policy;
editing the policy is itself in the review-policy category.

GitHub calls go through a `gh(args, paginate=False) -> str` callable (prs._gh by default), so tests
can replace it; nothing here writes to GitHub when dry_run is set."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import quote

from . import paths
from . import review_packet as rpk
from . import review_policy as rp
from .util import AFError, locked, now_iso, read_json, write_json


def _git(root, *args, check=True):
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)
    if check and r.returncode != 0:
        raise AFError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return r


def git_root(cwd=None) -> Path:
    r = _git(cwd or ".", "rev-parse", "--show-toplevel", check=False)
    if r.returncode != 0:
        raise AFError("not inside a git repository")
    return Path(r.stdout.strip())


def local_source(base, head="HEAD", cwd=None):
    """(diff text, repo policy text or None, where) for base...head in the cwd's repository."""
    root = git_root(cwd)
    _git(root, "rev-parse", "--verify", "--quiet", base + "^{commit}")
    diff = _git(root, "diff", "--no-color", "--no-ext-diff", "-M", f"{base}...{head}").stdout
    pol = _git(root, "show", f"{base}:{rp.REPO_POLICY_PATH}", check=False)
    text = pol.stdout if pol.returncode == 0 else None
    return diff, text, (f"{base}:{rp.REPO_POLICY_PATH}" if text is not None else None)


def _default_gh(args, paginate=False):
    from . import prs
    return prs._gh(args, paginate=paginate)


def base_policy(gh, repo, base):
    """Resolve the tip once. Only a 404 reading the file at that commit means no policy."""
    if not isinstance(base, str) or not base.strip():
        raise AFError(f"{rp.REPO_POLICY_PATH}: missing PR base ref")
    where = f"{repo}@{base}:{rp.REPO_POLICY_PATH}"
    try:
        ref = json.loads(gh([f"repos/{repo}/git/ref/heads/{quote(base, safe='/')}"]))
        sha = ref["object"]["sha"]
        if (ref["ref"] != f"refs/heads/{base}" or ref["object"]["type"] != "commit"
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha)):
            raise AFError("invalid branch ref or commit")
    except (AFError, ValueError, TypeError, KeyError) as e:
        raise AFError(f"{where}: could not resolve base branch: {e}") from e
    try:
        text = gh(["-H", "Accept: application/vnd.github.raw",
                   f"repos/{repo}/contents/{rp.REPO_POLICY_PATH}?ref={sha}"])
    except AFError as e:
        if re.search(r"\bHTTP 404\b", str(e)):
            return None, None, sha
        raise AFError(f"{where}: could not read the base policy: {e}") from e
    if not isinstance(text, str):
        raise AFError(f"{where}: invalid policy response")
    return text, where, sha


def pr_source(url, gh=None):
    """(diff text, repo policy text or None, where, pr info) for a GitHub pull request."""
    from . import prs
    gh = gh or _default_gh
    owner, name, number, clean = prs.parse_url(url)
    pr = json.loads(gh([f"repos/{owner}/{name}/pulls/{number}"]))
    diff = gh(["-H", "Accept: application/vnd.github.v3.diff", f"repos/{owner}/{name}/pulls/{number}"])
    base = (pr.get("base") or {}).get("ref")
    text, where, base_sha = base_policy(gh, f"{owner}/{name}", base)
    info = {"repo": f"{owner}/{name}", "number": number, "url": clean, "title": pr.get("title") or "",
            "base": base, "base_sha": base_sha, "head_sha": (pr.get("head") or {}).get("sha"),
            "author": (pr.get("user") or {}).get("login"), "state": pr.get("state"),
            "merged": bool(pr.get("merged_at"))}
    return diff, text, where, info


# Markdown and .claude/ normally cannot force a checking worker (2026-12-04).
# Control characters in paths override this size exemption.
SIZE_EXEMPT = ("*.md", "**/.claude/**")


def min_size(tier):
    """The smallest lead-eng size a tier allows: risk high or above forces at least standard (section 3)."""
    return "standard" if rp.rank(tier) >= rp.rank("high") else "small"


def size_exempt(path) -> bool:
    return any(rp.path_matches(path, g) for g in SIZE_EXEMPT)


def _size_floor(files, policy):
    """The floor of the files that can force a size: every file but the size-exempt ones."""
    # A rename counts as exempt only when both its old and new paths are.
    rest = [f for f in files
            if not all(size_exempt(p) for p in (f["path"], f.get("old_path")) if p)]
    return rp.floor_files(rest, policy)["floor"] if rest else "low"


def floor_report(diff_text, repo_policy_text=None, repo_policy_where=None, global_path=None, planned=None):
    """The floor of a diff, or with planned (a list of paths) the preliminary floor of planned paths:
    path globs only, since no added lines exist yet, so it never reaches critical by itself."""
    g = rp.load_global(global_path)
    repo_doc = (rp.parse_policy(repo_policy_text, repo_policy_where or "repo policy")
                if repo_policy_text is not None else None)
    policy, warnings = rp.merge(g, repo_doc)
    if planned is not None:
        files = rp.planned_files(planned)
        out = rp.floor_files(files, policy)
        sized = _size_floor(files, policy)
        out["files"] = sum(1 for f in files if not f["planned_probe"])
        out["paths"] = [f["path"] for f in files if not f["planned_probe"]]
        out["prior"] = rp.higher(out["prior"], "medium")  # nothing is validated or low-eligible before a diff
        out["low_eligible"] = False
        out["low_code_eligible"] = False
    else:
        out = rp.floor(diff_text, policy)
        sized = _size_floor(rp.parse_diff(diff_text), policy)
    out["preliminary"] = planned is not None
    if any(c["id"] == rp.CONTROL_CHARACTER_PATH for c in out["categories"]):
        sized = out["floor"]  # Applies even to size-exempt names.
    out["min_size"] = min_size(sized)
    out["design_approval"] = out["floor"] == "critical"
    out["policy"] = {"global_version": policy["version"], "repo_policy": repo_policy_where}
    out["warnings"] = warnings
    return out


def read_planned(source):
    """Planned paths from a file, or - for stdin: one per line, blank lines and # comments skipped."""
    import sys
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return text.splitlines()


def local_policy(ref, cwd=None):
    """(repo policy text or None, where) at ref in the cwd's repository, or (None, None) outside git or
    when ref has no policy file. A ref that doesn't resolve fails closed: it would look like no policy."""
    try:
        root = git_root(cwd)
    except AFError:
        return None, None
    if _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).returncode != 0:
        raise AFError(f"--policy-ref {ref!r} is not a commit in this repository; fetch it or name the base branch")
    pol = _git(root, "show", f"{ref}:{rp.REPO_POLICY_PATH}", check=False)
    return (pol.stdout, f"{ref}:{rp.REPO_POLICY_PATH}") if pol.returncode == 0 else (None, None)


def format_floor(r) -> str:
    cats = ", ".join(c["id"] for c in r["categories"]) or "none"
    head = "preliminary floor (planned paths only; content patterns not checked)" if r.get("preliminary") else "floor"
    lines = [f"{head}: {r['floor']}  prior: {r['prior']}  categories: {cats}",
             f"{r['files']} files  +{r['additions']} -{r['deletions']}"
             + ("  (large)" if r["large"] else "") + ("  (all files low-eligible)" if r["low_eligible"] else ""),
             f"min size: {r['min_size']}" + ("  (Markdown and .claude/ files don't count)"
                                               if r["min_size"] != min_size(r["floor"]) else "")
             + ("  design approval required before implementation" if r["design_approval"] else "")]
    for c in r["categories"]:
        ev = "; ".join(
            f"{e['file']}" + (f":{e['line']}" if e.get("line") else "")
            + (f" path {e['pattern']}" if e["match"] == "path" else f" {e['match']} #{e['pattern_index']}")
            for e in c["evidence"])
        more = c["evidence_count"] - len(c["evidence"])
        lines.append(f"  {c['floor']:<8} {c['id']}: {ev}" + (f" (+{more} more)" if more > 0 else ""))
    lines.append("repo policy: " + (r["policy"]["repo_policy"] or "none"))
    for w in r["warnings"]:
        lines.append("warning: " + w)
    return "\n".join(lines)



# ------------------------------------------------------------------ record (phase 1b)

LABEL_PREFIX = "risk:"
GREEN = ("success", "neutral", "skipped")


def reviews_dir() -> Path:
    return paths.data_dir() / "reviews"


def store_file(repo, number) -> Path:
    stem = re.sub(r"[^a-z0-9._-]", "-", f"{repo.replace('/', '-')}-{int(number)}".lower())
    return reviews_dir() / f"{stem}.json"


def load_packet(source) -> dict:
    """A packet from a file path, or - for stdin."""
    import sys
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError as e:
        raise AFError(f"packet: not valid JSON: {e}")


def ci_green(gh, repo, sha) -> bool:
    """CI is green on sha: every check run completed with a passing conclusion, the combined status success
    (or no statuses), and at least one run or status that succeeded. Any error reads as not green."""
    try:
        got = json.loads(gh([f"repos/{repo}/commits/{sha}/check-runs?per_page=100"]))
        status = json.loads(gh([f"repos/{repo}/commits/{sha}/status"]))
        runs = got.get("check_runs") or []
        n_runs = got.get("total_count", len(runs)) or 0
        n_status = status.get("total_count") or 0
    except (AFError, ValueError, AttributeError, TypeError):
        return False
    if n_runs > len(runs):
        return False  # more runs than one page shows: can't tell, so not green
    if any(r.get("status") != "completed" or r.get("conclusion") not in GREEN for r in runs):
        return False
    if n_status and status.get("state") != "success":
        return False
    # Something must have run and passed: all-skipped runs (path filters) are not validation.
    return n_status > 0 or any(r.get("conclusion") == "success" for r in runs)


def secret_hits(text, global_path=None) -> list:
    """Lines of text that match the global secrets patterns: such a comment is never posted."""
    cat = rp.load_global(global_path)["categories"].get("secrets") or {}
    rxs = [re.compile(p, re.IGNORECASE) for p in cat.get("patterns", []) + cat.get("critical_patterns", [])]
    return [i for i, line in enumerate(text.splitlines(), 1) if any(rx.search(line) for rx in rxs)]


def plan_labels(current, tier):
    """(label to add or None, labels to remove) so the PR carries exactly one risk:<tier> label."""
    want = LABEL_PREFIX + tier
    add = None if want in current else want
    remove = sorted(n for n in current if n.startswith(LABEL_PREFIX) and n != want)
    return add, remove


def find_review_comment(comments, viewer):
    """The newest comment by viewer carrying the review marker, or None. comments: [{id, u, b}]."""
    mine = [c for c in comments if c.get("u") == viewer and rpk.REVIEW_MARKER in (c.get("b") or "")]
    return mine[-1] if mine else None


def _lines(gh, path, jq):
    out = []
    for line in gh([path, "--jq", jq], paginate=True).splitlines():
        line = line.strip()
        if line:
            try:
                v = json.loads(line)
                out.append(json.loads(v) if isinstance(v, str) else v)
            except ValueError:
                continue
    return out


def read_labels(gh, repo, number) -> list:
    return [x.get("name") for x in json.loads(gh([f"repos/{repo}/issues/{number}/labels?per_page=100"]))
            if isinstance(x, dict)]


def set_label(gh, repo, number, tier, current=None) -> list:
    if current is None:
        current = read_labels(gh, repo, number)
    add, remove = plan_labels(current, tier)
    done = []
    if add:
        gh([f"repos/{repo}/issues/{number}/labels", "-X", "POST", "-f", f"labels[]={add}"])
        done.append(f"label added: {add}")
    for name in remove:
        try:
            gh([f"repos/{repo}/issues/{number}/labels/{quote(name, safe='')}", "-X", "DELETE"])
            done.append(f"label removed: {name}")
        except AFError as e:
            if "404" not in str(e) and "Not Found" not in str(e):
                raise
    return done or [f"label kept: {LABEL_PREFIX}{tier}"]


def upsert_comment(gh, repo, number, body, viewer=None) -> str:
    """Create or update viewer's comment carrying the review marker. viewer defaults to the gh user; under a
    GitHub Actions token, which can't read /user, pass the bot's login (review_ci)."""
    viewer = viewer or json.loads(gh(["user"])).get("login")
    comments = _lines(gh, f"repos/{repo}/issues/{number}/comments?per_page=100",
                      ".[] | {id: .id, u: .user.login, b: (.body // \"\")} | @json")
    existing = find_review_comment(comments, viewer)
    if existing and existing.get("b") == body:
        return f"comment unchanged: {existing['id']}"
    if existing:
        gh([f"repos/{repo}/issues/comments/{existing['id']}", "-X", "PATCH", "-f", f"body={body}"])
        return f"comment updated: {existing['id']}"
    out = json.loads(gh([f"repos/{repo}/issues/{number}/comments", "-X", "POST", "-f", f"body={body}"]) or "{}")
    return f"comment created: {out.get('id', '?')}"


def store(recorded, override=None, now=None) -> tuple:
    """Store a recorded packet; returns (path, {"override": bool, "audit_sampled": bool}).

    override: {head_sha, from, to, direction} a person set on the label before this record (phase 3).
    A low tier picks the PR for the audit sample (review_calibrate.audit_pick) once; the pick stays."""
    from . import review_calibrate as rc
    pr = recorded["pr"]
    news = {"override": False, "audit_sampled": False}
    f = store_file(pr["repo"], pr["number"])
    paths.ensure_layout()
    f.parent.mkdir(parents=True, exist_ok=True)
    with locked(paths.lock_file()):
        doc = read_json(f, {}) or {}
        if not isinstance(doc.get("heads"), dict):
            doc["heads"] = {}
        if not isinstance(doc.get("history"), list):
            doc["history"] = []
        doc.update({"repo": pr["repo"], "number": pr["number"], "url": pr.get("url"), "latest": pr["head_sha"]})
        doc["label_pending"] = recorded["risk"]["tier"]  # cleared once set_label succeeds
        doc.pop("stale", None)  # record classifies the PR's current head, so no stale mark survives it
        doc["heads"][pr["head_sha"]] = recorded
        doc["history"].append({"head_sha": pr["head_sha"], "tier": recorded["risk"]["tier"],
                               "recorded_at": recorded["recorded_at"]})
        if override:
            ov = {k: override[k] for k in ("from", "to", "direction")}
            news["override"] = rc.add_override(doc, override["head_sha"], ov, "record", now)
        if (recorded.get("audit") or {}).get("sampled") and not isinstance(doc.get("audit"), dict):
            doc["audit"] = {"sampled": True, "seed": rc.AUDIT_SEED, "head_sha": pr["head_sha"],
                            "tier": recorded["risk"]["tier"], "picked_at": recorded["recorded_at"]}
            news["audit_sampled"] = True
        write_json(f, doc)
    return f, news


def mark_stale(repo, number, head_sha, now=None):
    """Phase 2, for `prs sync`: mark a stored packet stale when the PR's head moved past it.

    Writes a top-level `stale: {head_sha, classified, tier, detected_at}` and leaves `latest`, `heads`
    and `history` alone; `record` removes it. Returns what changed, or None when nothing did:
    {"action": "marked", ...} for a new head (again for each later head), {"action": "cleared"} when the
    head is back at the classified sha. No packet, or the same head already marked, returns None."""
    head = (head_sha or "").lower()
    f = store_file(repo, number)
    if not head or not f.exists():
        return None
    with locked(paths.lock_file()):
        # The same state the queue shows: an unclassified record (no valid tier) is never marked.
        state, tier, latest = stored_state(repo, number, head)
        if state == "unclassified":
            return None
        doc = read_json(f, None)
        mark = doc.get("stale") if isinstance(doc.get("stale"), dict) else None
        if state == "classified":
            if mark is None:
                return None
            doc.pop("stale", None)
            write_json(f, doc)
            return {"action": "cleared", "classified": latest.lower()}
        if mark and str(mark.get("head_sha") or "").lower() == head:
            return None
        doc["stale"] = {"head_sha": head, "classified": latest.lower(), "tier": tier,
                        "detected_at": now or now_iso()}
        write_json(f, doc)
        return {"action": "marked", **doc["stale"]}


def _vcs_level(owner, name):
    from . import projects
    key = projects.project_for_repo_slug(projects.slugify(f"{owner}-{name}"))
    return projects.vcs_settings(key)["level"] if key else "off"


def record(packet, url, dry_run=False, gh=None, global_path=None) -> dict:
    """Validate, recompute the floor, apply the tier rules, then (unless dry_run) store, label and comment.

    A dry run reports nothing about the audit sample (the judge runs it), and a real record logs
    `review_classified` once per head: a re-record of a head the store already holds adds no event."""
    from . import prs
    gh = gh or _default_gh
    rpk.validate(packet)
    owner, name, number, clean_url = prs.parse_url(url)
    repo = f"{owner}/{name}"
    if packet["pr"]["repo"].lower() != repo.lower() or packet["pr"]["number"] != number:
        raise AFError(f"the packet is for {packet['pr']['repo']}#{packet['pr']['number']}, not {repo}#{number}")
    diff, pol_text, where, info = pr_source(clean_url, gh=gh)
    head = (info.get("head_sha") or "").lower()
    claimed = packet["pr"]["head_sha"].lower()
    if not head or not head.startswith(claimed):
        raise AFError(f"stale packet: it classifies {claimed[:12]} but the PR head is {head[:12] or 'unknown'}; "
                      f"classify the current head")
    report = floor_report(diff, pol_text, where, global_path=global_path)
    level = _vcs_level(owner, name)
    recorded = rpk.apply_rules(packet, report, level, ci_green=lambda: ci_green(gh, repo, head))
    recorded["pr"].update({k: info[k] for k in ("url", "title", "author", "base") if info.get(k)})
    recorded["pr"].update({"repo": repo, "number": number, "head_sha": head})
    recorded.setdefault("classified_at", now_iso())
    recorded["recorded_at"] = now_iso()
    from . import review_calibrate as rc
    # Phase 3 audit: a low tier is sampled 1 in 10, keyed by the PR so a later push keeps the pick.
    sampled = recorded["risk"]["tier"] == "low" and rc.audit_pick(repo, number)
    recorded["audit"] = {"sampled": bool(sampled)}
    body = rpk.render(recorded, clean_url + "/files")
    hits = secret_hits(body, global_path)
    if hits:
        raise AFError(f"the rendered comment matches a secret pattern on line(s) {hits}; remove it from the "
                      f"packet's text. Nothing was stored or posted.")
    result = {"pr": recorded["pr"], "tier": recorded["risk"]["tier"], "floor": report["floor"],
              "claimed_tier": recorded["risk"]["claimed_tier"], "escalations": recorded["risk"]["escalations"],
              "vcs_level": level, "warnings": report["warnings"], "comment": body, "actions": [],
              "dry_run": bool(dry_run)}
    if not dry_run:
        # The dry run is what worker-risk runs before it hands the packet on: it must not show the audit
        # pick, or the judge could see which PRs are sampled. The comment never carries it either.
        result["audit_sampled"] = bool(sampled)
    if info.get("state") and info["state"] != "open":
        result["warnings"] = result["warnings"] + [f"the PR is {'merged' if info.get('merged') else info['state']}"]
    if dry_run:
        return result
    # A label a person changed since the last record is an override (phase 3): detect it from the label
    # read set_label needs anyway, before this record replaces it.
    labels = read_labels(gh, repo, number)
    _state, prior_tier, prior_head = stored_state(repo, number, head)
    prior = read_json(store_file(repo, number), None) or {}
    # review_classified is logged once per head: a re-record of a head the store already holds is not new.
    new_head = head not in (prior.get("heads") if isinstance(prior.get("heads"), dict) else {})
    # A label left by a record whose label write failed is ours, not a person's.
    ov = rc.label_override(labels, prior_tier) if prior_head and not prior.get("label_pending") else None
    if ov:
        ov["head_sha"] = prior_head.lower()
    path, news = store(recorded, override=ov)
    result["stored"] = str(path)
    tier = recorded["risk"]["tier"]
    risk = recorded["risk"]
    # Logged as soon as the head is stored, before the label and comment writes: if one of those fails the
    # retry finds the head already held and doesn't log it again, so each head is logged exactly once.
    logs = [] if not new_head else [("review_classified",
             f"Classified {repo}#{number} at {head[:12]}: risk {tier} (floor {risk['floor']}, judge said "
             f"{risk['claimed_tier']}, confidence {risk['confidence']}).",
             {"repo": repo, "number": number, "url": clean_url, "head_sha": head, "tier": tier,
              "claimed_tier": risk["claimed_tier"], "floor": risk["floor"], "confidence": risk["confidence"],
              "categories": [c["id"] for c in risk["categories"]], "escalations": risk["escalations"],
              "experimental": risk.get("experimental"), "factory": bool(recorded["pr"].get("factory")),
              "audit_sampled": bool(sampled), "vcs_level": level})]
    for kind, text, meta in logs:
        w = rc.emit(kind, text, repo, meta)
        if w:
            result["warnings"].append(w)
    logs = []
    result["actions"] += set_label(gh, repo, number, tier, current=labels)
    rc._update_doc(repo, number, lambda d: d.pop("label_pending", None) is not None)
    result["actions"].append(upsert_comment(gh, repo, number, body))
    if news["override"]:
        result["override"] = ov
        result["warnings"].append(f"the label was risk:{ov['to']}, not the recorded {ov['from']}: recorded as an "
                                  f"override, and the label is now risk:{tier}")
        logs.append(("review_override", f"A person changed {repo}#{number}'s risk label from {ov['from']} to "
                                        f"{ov['to']}.",
                     {"repo": repo, "number": number, "url": clean_url, **ov, "source": "record",
                      "trust": "account"}))
    if news["audit_sampled"]:
        logs.append(("review_audit", f"{repo}#{number} (low) was picked for the random audit.",
                     {"repo": repo, "number": number, "url": clean_url, "action": "sampled", "head_sha": head}))
    for kind, text, meta in logs:
        w = rc.emit(kind, text, repo, meta)
        if w:
            result["warnings"].append(w)
    return result


def format_record(r) -> str:
    pr = r["pr"]
    lines = [f"{pr['repo']}#{pr['number']} at {pr['head_sha'][:12]}: risk {r['tier']} "
             f"(floor {r['floor']}, judge said {r['claimed_tier']}, vcs.level {r['vcs_level']})"]
    lines += ["raised: " + e for e in r["escalations"]]
    lines += ["warning: " + w for w in r["warnings"]]
    if r.get("audit_sampled") and not r["dry_run"]:
        lines.append("audit: this low-tier PR is in the 1-in-10 random audit sample (review audit lists it)")
    if r["dry_run"]:
        lines += ["dry run: nothing stored or posted. The comment would be:", "", r["comment"]]
    else:
        lines.append("stored: " + r["stored"])
        lines += r["actions"]
    return "\n".join(lines)


# ------------------------------------------------------------------ queue (phase 1c)

GITHUB_REMOTE_RE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")
OPEN_PRS_JQ = (".[] | {number, title, url: .html_url, head_sha: .head.sha, created_at, "
               "author: .user.login, draft} | @json")


def github_repo(remote):
    """owner/name for a GitHub remote URL (https, ssh or scp-style), else None."""
    m = GITHUB_REMOTE_RE.match((remote or "").strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def queue_repos():
    """([{repo, project}], [{project, reason}]): one entry per GitHub repo of the registered projects.
    A repo two projects share is listed once, under the first project by name."""
    from . import projects
    repos, skipped, seen = [], [], set()
    for p in sorted(projects.list_projects(), key=lambda p: ((p.get("name") or p.get("key") or "").lower(),
                                                              p.get("key") or "")):
        name = p.get("name") or p.get("key") or "?"
        repo = github_repo(p.get("remote"))
        if not repo:
            skipped.append({"project": name, "reason": "no GitHub remote"})
            continue
        if repo.lower() in seen:
            continue
        seen.add(repo.lower())
        repos.append({"repo": repo, "project": name})
    return repos, skipped


def open_prs(gh, repo) -> list:
    return [x for x in _lines(gh, f"repos/{repo}/pulls?state=open&per_page=100", OPEN_PRS_JQ)
            if isinstance(x, dict) and isinstance(x.get("number"), int)]


def stored_state(repo, number, head_sha):
    """(state, stored tier or None, recorded head or None): unclassified, stale or classified."""
    doc = read_json(store_file(repo, number), None)
    latest = doc.get("latest") if isinstance(doc, dict) else None
    heads = doc.get("heads") if isinstance(doc, dict) and isinstance(doc.get("heads"), dict) else {}
    entry = heads.get(latest) if latest else None
    tier = ((entry or {}).get("risk") or {}).get("tier") if isinstance(entry, dict) else None
    if not latest or tier not in rp.TIERS:
        return "unclassified", None, None
    if (head_sha or "").lower() != latest.lower():
        return "stale", tier, latest
    return "classified", tier, latest


def _waited(created, now):
    from .util import parse_iso
    t = parse_iso(created)
    if not t:
        return "?"
    s = max(0, int((now - t).total_seconds()))
    if s >= 86400:
        return f"{s // 86400}d"
    if s >= 3600:
        return f"{s // 3600}h"
    return f"{s // 60}m"


def queue(gh=None, now=None) -> dict:
    """Open PRs in registered repos, ordered by tier (critical first), then project, then oldest first.

    Unclassified PRs show as high (docs/risk-review.md section 4). A stale PR (new commits since its
    record) shows at its recorded tier or high, whichever is higher: the new commits are unreviewed.
    `next` lists the unclassified and stale non-draft PRs, in queue order, for worker-risk."""
    import datetime
    gh = gh or _default_gh
    now = now or datetime.datetime.now(datetime.timezone.utc)
    repos, skipped = queue_repos()
    items, errors = [], []
    for r in repos:
        try:
            listed = open_prs(gh, r["repo"])
        except AFError as e:
            errors.append({"repo": r["repo"], "project": r["project"], "error": str(e)[:300]})
            continue
        for p in listed:
            sha = (p.get("head_sha") or "").lower()
            state, stored, recorded = stored_state(r["repo"], p["number"], sha)
            tier = stored if state == "classified" else (rp.higher(stored, "high") if stored else "high")
            items.append({"repo": r["repo"], "number": p["number"], "project": r["project"],
                          "url": p.get("url") or f"https://github.com/{r['repo']}/pull/{p['number']}",
                          "title": p.get("title") or "", "author": p.get("author"),
                          "created_at": p.get("created_at"), "draft": bool(p.get("draft")), "head_sha": sha,
                          "state": state, "tier": tier, "stored_tier": stored, "recorded_head": recorded,
                          "waited": _waited(p.get("created_at"), now)})
    items.sort(key=lambda i: (-rp.rank(i["tier"]), i["project"].lower(), i["created_at"] or "",
                              i["repo"].lower(), i["number"]))
    nxt = [i["url"] for i in items if i["state"] != "classified" and not i["draft"]]
    return {"repos": [r["repo"] for r in repos], "items": items, "next": nxt, "errors": errors,
            "skipped": skipped}


def format_queue(q) -> str:
    lines = []
    if not q["repos"]:
        lines.append("No registered project has a GitHub remote.")
    elif q["errors"] and not q["items"]:
        n = len(q["errors"])
        lines.append(f"Could not list {n} of {len(q['repos'])} registered repositories; the queue is unknown.")
    elif not q["items"]:
        n = len(q["repos"])
        lines.append(f"No open pull requests in {n} registered {'repository' if n == 1 else 'repositories'}.")
    for tier in reversed(rp.TIERS):
        group = [i for i in q["items"] if i["tier"] == tier]
        if not group:
            continue
        lines.append(f"{tier} ({len(group)})")
        for i in group:
            state = i["state"] + (f", was {i['stored_tier']}" if i["state"] == "stale" else "")
            draft = "draft, " if i["draft"] else ""
            title = re.sub(r"\s+", " ", i["title"]).strip()
            title = title if len(title) <= 100 else title[:99] + "…"
            lines.append(f"  {i['project']}: {title} ({draft}{state}, waited {i['waited']}) "
                         f"{i['url']}")
    if q["errors"] and q["items"]:
        lines.append(f"partial: {len(q['errors'])} of {len(q['repos'])} repositories could not be listed")
    if q["next"]:
        lines.append("worker-risk next: " + " ".join(q["next"]))
    for e in q["errors"]:
        lines.append(f"error: could not list {e['repo']}: {e['error']}")
    for s in q["skipped"]:
        lines.append(f"skipped: {s['project']} ({s['reason']})")
    return "\n".join(lines)
