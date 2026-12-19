"""Risk review phase 3 (docs/risk-review.md section 7): calibration.

The reviews store (<data>/reviews/<owner>-<repo>-<n>.json) is the record; the review_* events are its
log. Everything calibration counts is written to the store under the factory lock:

- `overrides`: a person changed the PR's `risk:<tier>` label away from the recorded tier. Found by
  `review record` (from the label read it makes before replacing the label) and by `review sync`;
- `merge` / `closed`: the PR's outcome, from `review sync` (one read-only GitHub call per open PR);
- `escapes`: reverts and quick fixes of a merged classified PR on its repo's default branch, found in
  the registered project's local clone (vcs.level local or higher) within FIX_WINDOW_DAYS of the merge;
- `audit`: the deterministic 10% pick of low-tier PRs, and the auditor's result (`review audit`).

`calibrate` reads the store only: no GitHub, no writes (plus the offline backtest cache, for the latency
baseline). It reports queue latency by tier (from the PR's creation, `merge.created_at` as `sync` read it from
the pull request it already fetches, or from its first classification when creation isn't stored, to the merge;
merges at an unclassified head are their own bucket) and breaks overrides, low merges and escaped defects down
by project and by risk category. `relax` files a policy relaxation as a
proposed lesson that loosens `skip-review`; accepting it records the user's approval and changes
no floor (nothing reads lessons into the policy).

Everything read from GitHub or git (labels, commit messages) is untrusted text."""
from __future__ import annotations

import datetime
import hashlib
import json
import re

from . import events, paths
from . import review_policy as rp
from .review_packet import EXPERIMENTAL  # the judge's `risk.experimental` tags; never a tier input
from .util import AFError, locked, now_iso, parse_iso, read_json, write_json

AUDIT_SEED = "20261204"
AUDIT_ONE_IN = 10
MIN_SAMPLE = 30
OVERRIDE_TARGET = 0.10
FIX_WINDOW_DAYS = 7
SCAN_GIVE_UP_DAYS = 30
DAY = 86400
FINDINGS = ("none", "low", "medium", "high", "critical")
AUDITORS = ("worker-risk", "worker-reviewer", "user")
LABEL_PREFIX = "risk:"
# A revert's subject, with the " (#n)" GitHub adds when the revert PR is squash-merged.
REVERT_SUBJECT_RE = re.compile(r'^Revert "(.+)"(?:\s*\(#\d+\))?\s*$')
# Files nearly every change touches: sharing one of them alone doesn't make a later fix a fix of this PR.
COMMON_FILES = re.compile(r"(^|/)(package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|"
                          r"Cargo\.lock|go\.sum|poetry\.lock|uv\.lock|Gemfile\.lock|composer\.lock|"
                          r"CHANGELOG(\.md)?|README(\.md)?)$", re.IGNORECASE)


# ------------------------------------------------------------------ pure helpers

def audit_pick(repo, number, seed=AUDIT_SEED) -> bool:
    """Whether a PR is in the 1-in-10 audit sample. Keyed by repo#number, not the head, so a push
    doesn't re-roll the pick."""
    h = hashlib.sha256(f"{seed}:{str(repo).lower()}#{int(number)}".encode()).hexdigest()
    return int(h[:8], 16) % AUDIT_ONE_IN == 0


def label_override(labels, tier):
    """{from, to, direction} when the PR carries exactly one valid risk:<tier> label that differs from
    the recorded tier, else None. No risk label, several, or an unknown tier is unclear, not an override."""
    risk = [str(n)[len(LABEL_PREFIX):] for n in labels or [] if str(n).startswith(LABEL_PREFIX)]
    if tier not in rp.TIERS or len(risk) != 1 or risk[0] not in rp.TIERS or risk[0] == tier:
        return None
    to = risk[0]
    return {"from": tier, "to": to, "direction": "up" if rp.rank(to) > rp.rank(tier) else "down"}


def add_override(doc, head_sha, ov, source, now=None) -> bool:
    """Append an override to a store doc unless the same (head, to) is already there. True if added."""
    lst = doc.get("overrides") if isinstance(doc.get("overrides"), list) else []
    head = (head_sha or "").lower()
    if any(isinstance(o, dict) and o.get("head_sha") == head and o.get("to") == ov["to"] for o in lst):
        return False
    lst.append({"head_sha": head, **ov, "source": source, "detected_at": now or now_iso()})
    doc["overrides"] = lst
    return True


def latest_entry(doc):
    heads = doc.get("heads") if isinstance(doc.get("heads"), dict) else {}
    e = heads.get(doc.get("latest")) if doc.get("latest") else None
    return e if isinstance(e, dict) else None


def latest_tier(doc):
    e = latest_entry(doc)
    t = ((e or {}).get("risk") or {}).get("tier")
    return t if t in rp.TIERS else None


def head_tier(doc, sha):
    heads = doc.get("heads") if isinstance(doc.get("heads"), dict) else {}
    e = heads.get((sha or "").lower())
    t = ((e or {}).get("risk") or {}).get("tier") if isinstance(e, dict) else None
    return t if t in rp.TIERS else None


def project_for(repo):
    from . import projects
    return projects.project_for_repo_slug(projects.slugify(str(repo).replace("/", "-")))


def emit(kind, text, repo, meta):
    """Add a review_* event in the repo's project bucket (or _user). Returns a warning or None:
    the store is the record, so a failed event never fails the command."""
    try:
        events.add_event(kind, text, project=project_for(repo), meta=meta)
        return None
    except (AFError, OSError) as e:
        return f"could not log the {kind} event: {str(e)[:150]}"


def load_docs(repo=None):
    """Every stored review doc with a repo and number, sorted by repo and number."""
    from . import review
    d = review.reviews_dir()
    out = []
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        doc = read_json(f, None)
        if not isinstance(doc, dict) or not doc.get("repo") or not isinstance(doc.get("number"), int):
            continue
        if repo and doc["repo"].lower() != repo.lower():
            continue
        out.append(doc)
    out.sort(key=lambda x: (x["repo"].lower(), x["number"]))
    return out


def _update_doc(repo, number, fn):
    """Re-read a store doc under the lock, apply fn(doc) -> result, write it when fn returns truthy."""
    from . import review
    f = review.store_file(repo, number)
    paths.ensure_layout()
    with locked(paths.lock_file()):
        doc = read_json(f, None)
        if not isinstance(doc, dict):
            return None
        out = fn(doc)
        if out:
            write_json(f, doc)
        return out


# ------------------------------------------------------------------ sync (read-only GitHub, local writes)

def sync(gh=None, repo=None, now=None) -> dict:
    """For every stored PR not yet merged (closed ones too, since a PR can be reopened): read it once from GitHub and record a label
    override and its merge or close. Then scan merged PRs for escaped defects in the local clone.
    Returns {"lines": [...], "failed": bool}."""
    from . import review
    gh = gh or review._default_gh
    now = now or datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    lines, failed = [], False
    docs = load_docs(repo)
    if not docs:
        return {"lines": ["No classified pull requests stored."], "failed": False}
    for doc in docs:
        r, n = doc["repo"], doc["number"]
        if doc.get("merge"):
            continue  # final
        closed = parse_iso((doc.get("closed") or {}).get("closed_at") or (doc.get("closed") or {}).get("recorded_at"))
        if closed and (now - closed).days > SCAN_GIVE_UP_DAYS:
            continue  # a closed PR is read again for 30 days, in case it is reopened and merged
        try:
            pr = json.loads(gh([f"repos/{r}/pulls/{n}"]))
            if not isinstance(pr, dict):
                raise ValueError("not a pull request object")
        except (AFError, ValueError) as e:
            lines.append(f"{r}#{n}: could not read it from GitHub: {str(e)[:150]}")
            failed = True
            continue
        labels = [x.get("name") for x in pr.get("labels") or [] if isinstance(x, dict)]
        got = _update_doc(r, n, lambda d: _apply_pr(d, pr, labels, stamp))
        if not got:
            continue
        if got.get("override"):
            ov = got["override"]
            lines.append(f"{r}#{n}: label changed to risk:{ov['to']} (recorded {ov['from']}); override recorded")
            w = emit("review_override", f"A person changed {r}#{n}'s risk label from {ov['from']} to {ov['to']}.",
                     r, {"repo": r, "number": n, "url": doc.get("url"), **ov, "head_sha": got["head"],
                         "source": "sync", "trust": "account"})
            if w:
                lines.append(f"{r}#{n}: {w}")
        if got.get("merge"):
            m = got["merge"]
            at = f"at its classified head ({m['tier_at_merge']})" if m["tier_at_merge"] else "at an unclassified head"
            lines.append(f"{r}#{n}: merged {at}")
        if got.get("closed"):
            lines.append(f"{r}#{n}: closed without merging")
    for doc in load_docs(repo):
        if not doc.get("merge") or (doc.get("escape_scan") or {}).get("done"):
            continue
        try:
            res = scan_escapes(doc, now)
        except Exception as e:  # a git error or timeout in one clone must not stop the other PRs
            res = {"note": f"escape scan failed: {str(e)[:200]}", "failed": True, "tracked": True}
        failed = failed or bool(res.get("failed"))
        _update_doc(doc["repo"], doc["number"], lambda d: _apply_scan(d, res, stamp))
        tag = f"{doc['repo']}#{doc['number']}"
        for e in res.get("escapes") or []:
            lines.append(f"{tag}: {e['type']} {e['sha'][:10]} ({e['subject'][:80]}), "
                         f"{e['days_after']} days after the merge; escaped defect recorded")
        if res.get("note"):
            lines.append(f"{tag}: {res['note']}")
    if not lines:
        lines.append(f"{len(docs)} classified pull requests: nothing new")
    return {"lines": lines, "failed": failed}


def _apply_pr(doc, pr, labels, stamp):
    out = {}
    tier = latest_tier(doc)
    head = (doc.get("latest") or "").lower()
    # While a record's own label write is unfinished, the label is ours and stale, not a person's. Once
    # GitHub shows the pending tier, the write happened: clear the mark, and read overrides again.
    pending = doc.get("label_pending")
    if pending and f"{LABEL_PREFIX}{pending}" in labels:
        doc.pop("label_pending", None)
        out["label_confirmed"] = True
        pending = None
    ov = None if pending else label_override(labels, tier)
    if ov and add_override(doc, head, ov, "sync", stamp):
        out.update(override=ov, head=head)
    if pr.get("merged_at") or pr.get("merged"):
        mh = ((pr.get("head") or {}).get("sha") or "").lower()
        doc["merge"] = {"merged_at": pr.get("merged_at"), "merge_commit_sha": pr.get("merge_commit_sha"),
                        "head_sha": mh, "base": (pr.get("base") or {}).get("ref"),
                        # From the pull request object this read already holds (no extra call): queue latency.
                        "created_at": pr.get("created_at"),
                        "tier_at_merge": head_tier(doc, mh), "recorded_at": stamp,
                        # An agent merged it when the review gate ticketed that very head (phase 4).
                        "by_agent": bool(mh) and ((doc.get("agent_merge") or {}).get("head_sha") or "") == mh}
        out["merge"] = doc["merge"]
    elif pr.get("state") == "closed":
        if not doc.get("closed"):
            doc["closed"] = {"closed_at": pr.get("closed_at"), "recorded_at": stamp}
            out["closed"] = doc["closed"]
    elif doc.pop("closed", None):
        out["reopened"] = True
    return out


def _apply_scan(doc, res, stamp):
    lst = doc.get("escapes") if isinstance(doc.get("escapes"), list) else []
    have = {e.get("sha") for e in lst if isinstance(e, dict)}
    for e in res.get("escapes") or []:
        if e["sha"] not in have:
            lst.append({**e, "detected_at": stamp})
            have.add(e["sha"])
    doc["escapes"] = lst
    doc["escape_scan"] = {"done": bool(res.get("done")), "checked_at": stamp,
                          "note": res.get("note"), "tracked": bool(res.get("tracked", True))}
    return True


# ------------------------------------------------------------------ escaped defects (local clone)

def _clone_for(repo):
    """(project root, vcs level) of the registered project for repo, or (None, level/None)."""
    from . import projects
    key = project_for(repo)
    if not key:
        return None, None
    data = projects.load_project(key) or {}
    return data.get("root"), projects.vcs_settings(key)["level"]


def scan_escapes(doc, now) -> dict:
    """Reverts and quick fixes of one merged PR on the default branch's first-parent history, within
    FIX_WINDOW_DAYS of the merge. Returns {escapes, done, note, tracked, failed}.

    A revert names the merge commit (or the PR's head) in "This reverts commit", or its subject is
    Revert "<the merge commit's subject>". A quick fix has a fix word in its subject and touches a file
    the merge touched, or names the PR (#n) with a fix word. `done` once the window is over and the clone
    has history past it (or SCAN_GIVE_UP_DAYS after it ends, so an unfetched clone isn't scanned forever)."""
    from . import vcs_local as vl
    from pathlib import Path
    m = doc["merge"]
    t0 = parse_iso(m.get("merged_at"))
    sha = (m.get("merge_commit_sha") or "").lower()
    if not t0 or not sha:
        return {"done": True, "tracked": False, "note": "no merge commit recorded; escaped defects not tracked"}
    root, level = _clone_for(doc["repo"])
    if not root:
        return {"done": False, "tracked": False, "note": "no registered project for this repo; "
                                                          "escaped defects not tracked"}
    if level not in ("local", "factory-prs", "all"):
        return {"done": False, "tracked": False,
                "note": f"vcs.level {level or 'off'}: escaped defects are tracked from local or higher"}
    if not Path(str(root)).is_dir() or not vl._ok(root, "rev-parse", "--git-dir"):
        return {"done": False, "tracked": False, "note": f"the project's clone is missing ({root})"}
    end = int(t0.timestamp()) + FIX_WINDOW_DAYS * DAY
    nowt = int(now.timestamp())
    give_up = nowt > end + SCAN_GIVE_UP_DAYS * DAY
    if not vl._existing(root, [sha]):
        return {"done": give_up, "tracked": not give_up,
                "note": "the merge commit is not in the local clone yet; fetch it"
                        + (" (gave up: the window ended over 30 days ago)" if give_up else "")}
    _name, refs = vl._default_refs(root)
    if not refs:
        return {"done": False, "tracked": True, "note": "no default branch (main or master) in the clone"}
    ref = refs[0]
    if not vl._is_ancestor(root, sha, ref):
        return {"done": give_up, "tracked": not give_up,
                "note": f"the merge commit is not on {ref} in the clone; fetch it"}
    merge_rows = vl._log(root, "-1", sha)
    msub = merge_rows[0]["subject"] if merge_rows else ""
    mfiles = set(vl._files(root, merge_rows[0])) if merge_rows else set()
    pr_head = (m.get("head_sha") or "").lower()
    pr_ref = re.compile(rf"(?<![\w/])#{int(doc['number'])}\b")
    rows = vl._log(root, "--first-parent", f"--until={end}", f"-n{vl.MAX_COMMITS}", f"{sha}..{ref}")
    capped = len(rows) >= vl.MAX_COMMITS
    rows.reverse()
    escapes = []
    reverts_pr = re.compile(rf"^Reverts\s+{re.escape(doc['repo'])}#{int(doc['number'])}\b", re.M | re.I)
    for c in rows:
        if c["time"] > end:
            continue
        days = vl._days(c["time"], int(t0.timestamp()))
        rv = vl.REVERT_SHA_RE.search(c["body"])
        reverted = bool(rv) and any(x and (x.startswith(rv.group(1).lower()) or rv.group(1).lower().startswith(x))
                                    for x in (sha, pr_head))
        sm = REVERT_SUBJECT_RE.match(c["subject"])
        texts = [c]
        if len(c["parents"]) >= 2:  # a merge-commit revert PR: the revert is on the merged branch
            texts += vl._log(root, "-n50", f"{c['parents'][0]}..{c['parents'][1]}")
        for b in texts[1:]:
            rv2 = vl.REVERT_SHA_RE.search(b["body"])
            sm2 = REVERT_SUBJECT_RE.match(b["subject"])
            if (rv2 and any(x and (x.startswith(rv2.group(1).lower()) or rv2.group(1).lower().startswith(x))
                            for x in (sha, pr_head))) or (sm2 and msub and sm2.group(1) == msub) \
                    or reverts_pr.search(b["body"]):
                reverted = True
        if reverted or (sm and msub and sm.group(1) == msub) or reverts_pr.search(c["body"]):
            escapes.append({"type": "revert", "sha": c["sha"], "subject": c["subject"][:200],
                            "days_after": days, "files": sorted(mfiles)[:vl.MAX_FILES]})
            continue
        if sm or not vl.FIX_RE.search(c["subject"]):
            continue  # a revert of some other change is not a fix of this one
        shared = sorted(f for f in set(vl._files(root, c)) & mfiles if not COMMON_FILES.search(f))
        names_pr = bool(pr_ref.search(c["subject"] + "\n" + c["body"])) and not c["subject"].endswith(
            f"(#{doc['number']})")
        if shared or names_pr:
            escapes.append({"type": "fix", "sha": c["sha"], "subject": c["subject"][:200], "days_after": days,
                            "files": shared[:vl.MAX_FILES]})
    tip_rows = vl._log(root, "-1", ref)
    past = bool(tip_rows) and tip_rows[0]["time"] > end
    if capped and not give_up:
        return {"escapes": escapes, "done": False, "tracked": True, "failed": True,
                "note": f"more than {vl.MAX_COMMITS} commits in the window; the scan is incomplete"}
    return {"escapes": escapes, "done": (nowt > end and past) or give_up, "tracked": True}


# ------------------------------------------------------------------ audit

def audit_status(doc):
    a = doc.get("audit") if isinstance(doc.get("audit"), dict) else {}
    if not a.get("sampled"):
        return None
    return "done" if isinstance(a.get("result"), dict) else "pending"


def audit_list() -> list:
    out = []
    for doc in load_docs():
        st = audit_status(doc)
        if st:
            a = doc["audit"]
            out.append({"repo": doc["repo"], "number": doc["number"], "url": doc.get("url"), "status": st,
                        "head_sha": a.get("head_sha"), "picked_at": a.get("picked_at"),
                        "result": a.get("result")})
    return out


def audit_record(url, packet=None, tier=None, max_finding=None, by=None, note=None, now=None) -> dict:
    """Record the audit of a sampled PR: from a fresh worker-risk packet (its judged tier and its
    highest concern), or from --tier and --max-finding given by a reviewer or the user."""
    from . import prs, review_packet as rpk
    owner, name, number, clean = prs.parse_url(url)
    repo = f"{owner}/{name}"
    head = None
    if packet is not None:
        rpk.validate(packet)
        if packet["pr"]["repo"].lower() != repo.lower() or packet["pr"]["number"] != number:
            raise AFError(f"the packet is for {packet['pr']['repo']}#{packet['pr']['number']}, not {repo}#{number}")
        tier = packet["risk"]["tier"]
        sev = [c["severity"] for c in packet.get("concerns") or []]
        max_finding = max(sev, key=lambda s: FINDINGS.index(s)) if sev else "none"
        head = packet["pr"]["head_sha"].lower()
        by = by or "worker-risk"
    if tier not in rp.TIERS:
        raise AFError(f"give --packet, or --tier ({'|'.join(rp.TIERS)}) and --max-finding")
    if max_finding not in FINDINGS:
        raise AFError(f"--max-finding must be one of {', '.join(FINDINGS)}")
    by = by or "user"
    if by not in AUDITORS:
        raise AFError(f"--by must be one of {', '.join(AUDITORS)}")
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    severe = rp.rank(max_finding) >= rp.rank("high") if max_finding != "none" else False
    result = {"tier": tier, "max_finding": max_finding, "high_finding": severe, "by": by,
              "head_sha": head, "note": (note or "")[:500] or None, "recorded_at": stamp}

    def fn(doc):
        if audit_status(doc) is None:
            raise AFError(f"{repo}#{number} is not in the audit sample; only sampled low-tier PRs are audited, "
                          f"so the sample stays random")
        doc["audit"]["result"] = result
        return result
    warns = []

    def fn_checked(doc):
        current = {(doc.get("latest") or "").lower(), ((doc.get("merge") or {}).get("head_sha") or "").lower()}
        current.discard("")
        older = {h.lower() for h in (doc.get("heads") or {})} - current
        same = lambda h: h.startswith(head) or head.startswith(h)  # noqa: E731
        if head and not any(same(h) for h in current):
            if any(same(h) for h in older):
                raise AFError(f"the audit packet judged {head[:12]}, an older classified head; audit the current head")
            warns.append(f"the audit judged {head[:12]}, a head newer than the classification; recorded as is")
        return fn(doc)
    if _update_doc(repo, number, fn_checked) is None:
        raise AFError(f"{repo}#{number} has no stored classification")
    warn = emit("review_audit", f"Audit of {repo}#{number}: auditor's tier {tier}, highest finding {max_finding}.",
                repo, {"repo": repo, "number": number, "url": clean, "action": "result", **result})
    return {"repo": repo, "number": number, "result": result, "warnings": warns + ([warn] if warn else [])}


# ------------------------------------------------------------------ calibrate (read-only)

def _rate(k, n):
    return k / n if n else None


def _judge(n, target_n=MIN_SAMPLE):
    return f"{n} of {target_n}, too small to judge" if n < target_n else None


def calibrate(now=None, days=7) -> dict:
    """Section 8's criteria from the reviews store. Reads only; no GitHub, no writes."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(days=days)
    docs = load_docs()
    classified = [d for d in docs if latest_tier(d)]
    tiers = {t: 0 for t in rp.TIERS}
    for d in classified:
        tiers[latest_tier(d)] += 1
    recent = sum(1 for d in classified if (parse_iso((latest_entry(d) or {}).get("recorded_at")) or now) >= since)

    # Overrides: a PR counts once, by its last override.
    ov_prs = [d for d in classified if d.get("overrides")]
    ups = sum(1 for d in ov_prs if d["overrides"][-1].get("direction") == "up")
    by_cat = {}
    for d in ov_prs:
        cats = [c.get("id") for c in ((latest_entry(d) or {}).get("risk") or {}).get("categories") or []] or ["none"]
        for c in cats:
            by_cat.setdefault(c, {"up": 0, "down": 0})[d["overrides"][-1].get("direction", "up")] += 1
    overrides = {"prs": len(classified), "overridden": len(ov_prs), "up": ups, "down": len(ov_prs) - ups,
                 "rate": _rate(len(ov_prs), len(classified)), "target": OVERRIDE_TARGET,
                 "too_small": _judge(len(classified)), "by_category": by_cat}
    if overrides["rate"] is not None and not overrides["too_small"]:
        overrides["met"] = overrides["rate"] <= OVERRIDE_TARGET

    # Merges and escaped defects.
    merged = [d for d in classified if d.get("merge")]
    low_merges = [d for d in merged if d["merge"].get("tier_at_merge") == "low"]
    untracked = [d for d in merged if not (d.get("escape_scan") or {}).get("tracked", False)]
    scanning = [d for d in merged if (d.get("escape_scan") or {}).get("tracked")
                and not d["escape_scan"].get("done")]

    def esc(ds):
        rev = sum(1 for d in ds for e in d.get("escapes") or [] if e.get("type") == "revert")
        fix = sum(1 for d in ds for e in d.get("escapes") or [] if e.get("type") == "fix")
        return {"prs": sum(1 for d in ds if d.get("escapes")), "reverts": rev, "fixes": fix}
    scanned = [d for d in low_merges if (d.get("escape_scan") or {}).get("tracked") and d["escape_scan"].get("done")]
    agent = [d for d in merged if d["merge"].get("by_agent")]
    low = {"merges": len(low_merges), "scanned": len(scanned), **esc(low_merges),
           "agent_merges": len(agent), "agent_escapes": esc(agent)["prs"],
           "untracked": sum(1 for d in low_merges if d in untracked)}
    # Zero tolerance: an escape fails the criterion at any n. Otherwise only finished scans count.
    if low["prs"]:
        low["met"] = False
    elif len(scanned) < MIN_SAMPLE:
        low["too_small"] = _judge(len(scanned))
    else:
        low["met"] = True
    by_tier = {t: {"merges": sum(1 for d in merged if d["merge"].get("tier_at_merge") == t),
                   **esc([d for d in merged if d["merge"].get("tier_at_merge") == t])} for t in rp.TIERS}
    unclassified_merges = sum(1 for d in merged if not d["merge"].get("tier_at_merge"))

    # Audit.
    sampled = [d for d in docs if audit_status(d)]
    done = [d for d in sampled if audit_status(d) == "done"]
    high = [d for d in done if d["audit"]["result"].get("high_finding")]
    raised = [d for d in done if rp.rank(d["audit"]["result"].get("tier", "low")) > rp.rank("low")]
    audit = {"low_classified": sum(1 for d in docs if any(
        ((e or {}).get("risk") or {}).get("tier") == "low" for e in (d.get("heads") or {}).values())),
             "sampled": len(sampled), "done": len(done), "pending": len(sampled) - len(done),
             "high_findings": len(high), "auditor_raised": len(raised),
             "pending_urls": [d.get("url") for d in sampled if audit_status(d) == "pending"]}
    audit["met"] = (len(high) == 0) if done else None

    # Experimental low candidates, tracked apart.
    exp = {}
    for cls in EXPERIMENTAL:
        ds = [d for d in classified if ((latest_entry(d) or {}).get("risk") or {}).get("experimental") == cls]
        lm = [d for d in ds if d.get("merge") and d["merge"].get("tier_at_merge") == "low"]
        exp[cls] = {"prs": len(ds), "tiers": {t: sum(1 for d in ds if latest_tier(d) == t) for t in rp.TIERS},
                    "overridden": sum(1 for d in ds if d.get("overrides")),
                    "low_merges": len(lm), "escapes": esc(lm)["prs"]}

    # Confidence data for the deferred 1d rule (low confidence on a protected category gives critical).
    conf = {c: 0 for c in ("high", "medium", "low")}
    protected_low = []
    for d in classified:
        r = (latest_entry(d) or {}).get("risk") or {}
        if r.get("confidence") in conf:
            conf[r["confidence"]] += 1
        if r.get("confidence") == "low" and rp.rank(r.get("floor", "low")) >= rp.rank("high"):
            protected_low.append({"pr": f"{d['repo']}#{d['number']}", "tier": latest_tier(d),
                                  "overridden_to": (d.get("overrides") or [{}])[-1].get("to")})
    confidence = {"judge": conf, "protected_low_confidence": protected_low,
                  "critical_from_rule": sum(1 for p in protected_low if p["tier"] == "critical"),
                  "critical_overridden_down": sum(1 for p in protected_low if p["tier"] == "critical"
                                                  and p["overridden_to"] in rp.TIERS
                                                  and rp.rank(p["overridden_to"]) < rp.rank("critical"))}

    tighten = _tighten(classified, low_merges, high)
    latency = _latency(merged)
    breakdown = _breakdown(classified)
    return {"generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "classified": len(classified),
            "recent_days": days, "recent": recent, "tiers": tiers, "overrides": overrides,
            "low_tier": low, "escapes_by_tier": by_tier, "unclassified_merges": unclassified_merges,
            "escape_tracking": {"merged": len(merged), "untracked": len(untracked), "scanning": len(scanning)},
            "audit": audit, "experimental": exp, "confidence": confidence, "tighten": tighten,
            "latency": latency, "breakdown": breakdown, "backtest": _backtest_line()}


UNCLASSIFIED = "unclassified"  # latency bucket for a merge at a head with no recorded tier
LATENCY_BUCKETS = tuple(reversed(rp.TIERS)) + (UNCLASSIFIED,)


def _first_classified(doc):
    """The earliest time the PR was classified: its first history entry, else the earliest stored head."""
    times = [parse_iso(h.get("recorded_at")) for h in doc.get("history") or [] if isinstance(h, dict)]
    times += [parse_iso((e or {}).get("recorded_at")) for e in (doc.get("heads") or {}).values()
              if isinstance(e, dict)]
    times = [t for t in times if t]
    return min(times) if times else None


def _median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2


def _latency(merged) -> dict:
    """Queue latency by tier: hours from the PR's creation (`merge.created_at`, stored by `sync`) or, when
    that isn't stored, from its first classification, to the merge. A merge at an unclassified head is the
    `unclassified` bucket. Each bucket needs MIN_SAMPLE PRs before its median is judged against the baseline
    (the offline backtest cache's median time to merge over all tiers, when it holds creation times)."""
    from . import review_backtest as rb
    buckets = {b: [] for b in LATENCY_BUCKETS}
    sources = {b: {"created": 0, "first_classification": 0} for b in LATENCY_BUCKETS}
    skipped = 0
    for d in merged:
        m = d["merge"]
        end = parse_iso(m.get("merged_at"))
        start, src = parse_iso(m.get("created_at")), "created"
        if not start:
            start, src = _first_classified(d), "first_classification"
        if not end or not start:
            skipped += 1
            continue
        b = m.get("tier_at_merge") if m.get("tier_at_merge") in rp.TIERS else UNCLASSIFIED
        buckets[b].append(max(0.0, (end - start).total_seconds() / 3600))
        sources[b][src] += 1
    base = rb.latency_baseline()
    out = {"baseline": base, "skipped": skipped, "unit": "hours", "by_tier": {}}
    for b in LATENCY_BUCKETS:
        xs = buckets[b]
        row = {"prs": len(xs), "median_hours": _median(xs), "sources": sources[b], "too_small": _judge(len(xs))}
        if b in ("low", "medium") and not row["too_small"] and base.get("median_hours") is not None:
            row["lower_than_baseline"] = row["median_hours"] < base["median_hours"]
        out["by_tier"][b] = row
    allx = [x for xs in buckets.values() for x in xs]
    out["all"] = {"prs": len(allx), "median_hours": _median(allx), "too_small": _judge(len(allx))}
    return out


def _breakdown(classified) -> dict:
    """Overrides, low merges and escaped defects per project and per risk category, from the latest
    classification. Project is the registered project for the repo, else the repo; a PR with no category
    counts under "none", and a PR with several counts under each."""
    def blank():
        return {"prs": 0, "overrides": {"up": 0, "down": 0}, "low_merges": 0,
                "escapes": {"prs": 0, "reverts": 0, "fixes": 0}, "low_escapes": 0}
    by_project, by_category, projects = {}, {}, {}
    for d in classified:
        cats = [c.get("id") for c in ((latest_entry(d) or {}).get("risk") or {}).get("categories") or []] or ["none"]
        if d["repo"] not in projects:
            projects[d["repo"]] = project_for(d["repo"]) or d["repo"]
        proj = projects[d["repo"]]
        revs = sum(1 for e in d.get("escapes") or [] if e.get("type") == "revert")
        fixes = sum(1 for e in d.get("escapes") or [] if e.get("type") == "fix")
        low_merge = bool(d.get("merge")) and d["merge"].get("tier_at_merge") == "low"
        for group, k in [(by_project, proj)] + [(by_category, c) for c in dict.fromkeys(cats)]:
            g = group.setdefault(k, blank())
            g["prs"] += 1
            if d.get("overrides"):
                g["overrides"][d["overrides"][-1].get("direction", "up")] += 1
            g["low_merges"] += low_merge
            g["escapes"]["prs"] += bool(d.get("escapes"))
            g["escapes"]["reverts"] += revs
            g["escapes"]["fixes"] += fixes
            g["low_escapes"] += low_merge and bool(d.get("escapes"))
    return {"by_project": dict(sorted(by_project.items())), "by_category": dict(sorted(by_category.items()))}


def _tighten(classified, low_merges, audit_high):
    """Recommendations only (section 8): one severe failure, or two repeated ones, in a category."""
    out = []
    for d in low_merges:
        if any(e.get("type") == "revert" for e in d.get("escapes") or []):
            out.append(f"{d['repo']}#{d['number']}: a low-tier merge was reverted (one severe failure)")
    for d in audit_high:
        out.append(f"{d['repo']}#{d['number']}: the audit found a high finding on a low-tier PR")
    per = {}
    for d in classified:
        fail = any(e.get("type") == "fix" for e in d.get("escapes") or []) or any(
            o.get("direction") == "up" for o in d.get("overrides") or [])
        if not fail:
            continue
        r = (latest_entry(d) or {}).get("risk") or {}
        keys = [c.get("id") for c in r.get("categories") or []] or ["no category"]
        if r.get("experimental"):
            keys.append("experimental:" + r["experimental"])
        for k in keys:
            per.setdefault(k, []).append(f"{d['repo']}#{d['number']}")
    for k, prs_ in sorted(per.items()):
        if len(prs_) >= 2:
            out.append(f"{k}: {len(prs_)} repeated failures (raised overrides or quick fixes): {', '.join(prs_[:5])}")
    return out


def _backtest_line():
    """The floor's recall and false-positive rate on the labeled backtest set, from the offline cache
    (pure reads), or None when no cache exists."""
    from . import review_backtest as rb
    if not (rb.backtest_dir() / "set.json").exists():
        return None
    try:
        b = rb.backtest(offline=True)
    except (AFError, OSError, ValueError) as e:
        return {"error": str(e)[:200]}
    c = b.get("comparison") or {}
    return {"prs": sum(v["listed"] for v in b["set"].values()), "labeled": c.get("labeled", 0),
            "recall": c.get("recall"), "fp_rate": c.get("fp_rate"), "misses": len(c.get("misses") or [])}


def _pct(x):
    return "n/a" if x is None else f"{x * 100:.0f}%"


def format_calibrate(c) -> str:
    o, low, a = c["overrides"], c["low_tier"], c["audit"]
    lines = [f"Risk review calibration, {c['generated_at'][:10]}"]
    if not c["classified"]:
        lines.append("No classified pull requests yet: nothing is measured. Every criterion below needs "
                     f"{MIN_SAMPLE} or more.")
    lines.append(f"classified: {c['classified']} ({c['recent']} in the last {c['recent_days']} days)  "
                 + "  ".join(f"{t} {n}" for t, n in c["tiers"].items()))

    def verdict(d, ok):
        if d.get("too_small"):
            return d["too_small"]
        return {True: "met", False: "NOT met", None: "n/a"}[d.get("met")] if "met" in d else ok
    lines.append(f"overrides: {o['overridden']} of {o['prs']} PRs ({_pct(o['rate'])}; up {o['up']}, down "
                 f"{o['down']}); target at most {_pct(o['target'])} over {MIN_SAMPLE}+: {verdict(o, 'n/a')}")
    for cat, v in sorted(o["by_category"].items()):
        lines.append(f"  {cat}: up {v['up']}, down {v['down']}")
    lines.append(f"low-tier merges: {low['merges']} ({low['scanned']} with a finished scan), with escaped defects {low['prs']} (reverts {low['reverts']}, "
                 f"quick fixes {low['fixes']}); target none over {MIN_SAMPLE}+: {verdict(low, 'n/a')}"
                 + (f"; {low['untracked']} not tracked" if low["untracked"] else ""))
    if low.get("agent_merges"):
        lines.append(f"  merged by an agent through the review gate: {low['agent_merges']}, with escaped defects "
                     f"{low['agent_escapes']}")
    lines.append("breakdown (overrides up/down; low merges; PRs with escaped defects, of which low merges):")
    if not c["breakdown"]["by_project"]:
        lines.append("  none")
    for title, grp in (("project", c["breakdown"]["by_project"]), ("category", c["breakdown"]["by_category"])):
        for k, v in grp.items():
            lines.append(f"  {title} {k}: {v['prs']} PRs, overrides up {v['overrides']['up']}/down "
                         f"{v['overrides']['down']}, low merges {v['low_merges']}, escapes {v['escapes']['prs']} "
                         f"({v['low_escapes']} low)")
    lt = c["latency"]
    lines.append("queue latency (hours from creation, else from first classification, to merge; median by "
                 "tier at merge):")
    for b, v in lt["by_tier"].items():
        if not v["prs"]:
            continue
        s = v["sources"]
        if v["too_small"]:
            row = f"  {b}: {v['too_small']} (median so far {v['median_hours']:.1f}h)"
        else:
            row = f"  {b}: median {v['median_hours']:.1f}h over {v['prs']} PRs"
        row += f" [{s['created']} from creation, {s['first_classification']} from first classification]"
        if "lower_than_baseline" in v:
            row += "; " + ("lower" if v["lower_than_baseline"] else "NOT lower") + " than baseline"
        lines.append(row)
    if not any(v["prs"] for v in lt["by_tier"].values()):
        lines.append("  no merges recorded yet")
    bl = lt["baseline"]
    lines.append(f"  baseline: median {bl['median_hours']:.1f}h over {bl['prs']} merged PRs (backtest cache, all "
                 f"tiers)" if bl.get("median_hours") is not None else f"  baseline not available: {bl['note']}")
    if lt["skipped"]:
        lines.append(f"  {lt['skipped']} merges have no creation or classification time and are left out")
    et = c["escape_tracking"]
    lines.append(f"escape tracking: {et['merged']} merged, {et['scanning']} still in the "
                 f"{FIX_WINDOW_DAYS}-day window, {et['untracked']} not tracked (vcs.level off, no clone, or not "
                 f"fetched); {c['unclassified_merges']} merged at an unclassified head")
    for t, v in c["escapes_by_tier"].items():
        if v["merges"]:
            lines.append(f"  {t}: {v['merges']} merges, {v['prs']} with escaped defects")
    ok = {True: "no high finding", False: "a high finding: tighten", None: "nothing audited yet"}[a["met"]]
    lines.append(f"audit (1 in {AUDIT_ONE_IN} low-tier PRs): {a['sampled']} sampled of {a['low_classified']} "
                 f"classified low, {a['done']} done, {a['pending']} pending; {ok}"
                 + (f"; auditor raised the tier on {a['auditor_raised']}" if a["auditor_raised"] else ""))
    for u in a["pending_urls"]:
        lines.append(f"  pending: {u}")
    tagged = {k: v for k, v in c["experimental"].items() if v["prs"]}
    if tagged:
        lines.append("experimental low candidates (tracked apart):")
        for k, v in tagged.items():
            lines.append(f"  {k}: {v['prs']} PRs (" + ", ".join(f"{t} {n}" for t, n in v["tiers"].items() if n)
                         + f"), {v['overridden']} overridden, {v['low_merges']} low merges, "
                           f"{v['escapes']} with escaped defects")
    else:
        lines.append("experimental low candidates: none tagged yet")
    cf = c["confidence"]
    lines.append("judge confidence: " + ", ".join(f"{k} {v}" for k, v in cf["judge"].items())
                 + f"; low confidence on a protected category: {len(cf['protected_low_confidence'])} PRs, "
                   f"{cf['critical_from_rule']} made critical, {cf['critical_overridden_down']} of those "
                   f"overridden down (data for the deferred 1d rule; the rule is unchanged)")
    bt = c.get("backtest")
    if bt and not bt.get("error"):
        lines.append(f"backtest (offline cache): {bt['prs']} PRs, {bt['labeled']} labeled, floor recall "
                     f"{_pct(bt['recall'])}, false positives {_pct(bt['fp_rate'])}")
    elif bt:
        lines.append(f"backtest: {bt['error']}")
    if c["tighten"]:
        lines.append("tighten (recommendations; the user decides, and policy files change by PR):")
        lines += [f"  {t}" for t in c["tighten"]]
    lines.append("review minutes: not captured (deferred; docs/risk-review.md section 3)")
    return "\n".join(lines)


# ------------------------------------------------------------------ relaxations as proposed lessons

RELAX_PREFIX = "Risk review relaxation"
RELAX_TIERS = ("low", "medium")


def relax(scope, rule, why=None, now=None) -> dict:
    """File a policy relaxation for `scope` (a tier `low` or `medium`, an experimental class, or a repo-only
    category id seen in a stored classification)
    as a proposed lesson that loosens skip-review. Refused below the section 8 evidence bar, for a global
    floor category, and when one for the scope was already filed (retired or forgotten ones included)."""
    from . import lessons
    scope = (scope or "").strip()
    rule = " ".join((rule or "").split())
    if not scope or not rule:
        raise AFError("give --scope and --rule")
    global_cats = set(rp.load_global()["categories"]) | {rp.CONTROL_CHARACTER_PATH}
    if scope in global_cats:
        raise AFError(f"{scope} is a global floor category; global floors are never lowered")
    tag = f"{RELAX_PREFIX} ({scope}):"
    for l in lessons.list_lessons(all_projects=True):
        if str(l.get("rule") or "").startswith(tag):
            raise AFError(f"a relaxation for {scope} was already filed: {l['id']} ({l.get('status')})")
    docs = [d for d in load_docs() if latest_tier(d)]
    seen_cats = {c.get("id") for d in docs for c in ((latest_entry(d) or {}).get("risk") or {}).get("categories") or []}
    if scope in RELAX_TIERS:
        ds = [d for d in docs if latest_tier(d) == scope]
    elif scope in EXPERIMENTAL:
        ds = [d for d in docs if ((latest_entry(d) or {}).get("risk") or {}).get("experimental") == scope]
    elif scope in seen_cats:
        ds = [d for d in docs if any(c.get("id") == scope
                                     for c in ((latest_entry(d) or {}).get("risk") or {}).get("categories") or [])]
    else:
        raise AFError(f"unknown scope {scope!r}: give {', '.join(RELAX_TIERS)}, an experimental class "
                      f"({', '.join(EXPERIMENTAL)}) or a repo category id from a stored classification")
    # Evidence is a merge at a classified head (at the scope's tier, for a tier scope).
    lm = [d for d in ds if d.get("merge") and d["merge"].get("tier_at_merge")
          and (scope not in RELAX_TIERS or d["merge"]["tier_at_merge"] == scope)]
    tracked = [d for d in lm if (d.get("escape_scan") or {}).get("tracked") and d["escape_scan"].get("done")]
    problems = []
    if len(ds) < MIN_SAMPLE:
        problems.append(f"{len(ds)} classified PRs in {scope}, need {MIN_SAMPLE}")
    ov = sum(1 for d in ds if any(o.get("direction") == "up" for o in d.get("overrides") or []))
    if ds and ov / len(ds) > OVERRIDE_TARGET:
        problems.append(f"{ov} of {len(ds)} were raised by a person (more than {_pct(OVERRIDE_TARGET)})")
    if len(tracked) < MIN_SAMPLE:
        problems.append(f"{len(tracked)} merges with a finished escaped-defect scan, need {MIN_SAMPLE}")
    if any(d.get("escapes") for d in lm):
        problems.append("an escaped defect on a merge in scope")
    sampled = [d for d in ds if audit_status(d)]
    if any(audit_status(d) == "pending" for d in sampled):
        problems.append("an audit in scope is still pending")
    if any(((d.get("audit") or {}).get("result") or {}).get("high_finding") for d in sampled):
        problems.append("an audit in scope found a high finding")
    if problems:
        raise AFError("not enough evidence to relax " + scope + ": " + "; ".join(problems))
    evidence = [f"{d['repo']}#{d['number']}" for d in ds][:50]
    if scope in RELAX_TIERS:
        # Phase 4: the review gate reads an active medium relaxation as merge authority, so say so here.
        rule += (f" Accepting this lets lead-eng merge {scope}-tier pull requests without asking, through the "
                 "review gate (agent-factory review gate).")
    lid = lessons.add_lesson(f"{tag} {rule}", why=why or f"calibration evidence over {len(ds)} classified PRs",
                             scope="user", roles=("chief", "lead-eng", "worker-risk"), source="inferred",
                             loosens="skip-review", evidence=evidence)
    return {"lesson": lid, "scope": scope, "prs": len(ds), "merges_tracked": len(tracked)}
