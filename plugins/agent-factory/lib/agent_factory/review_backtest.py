"""`agent-factory review backtest`: run the floor over recent closed pull requests (docs/risk-review.md
section 7, phase 1d; phase 3's calibration reuses it).

Each PR's diff and its base-side repo policy (at the base commit the PR was opened against) are
fetched once, read-only, and cached under <data>/backtest/prs/, so a re-run after a pattern change
re-floors the identical set with no network. User labels, the ground truth, live in
<data>/backtest/labels.json as {"owner/repo#n": {"tier": ..., "category": <category id> | null}}.

Rows name files, lines and pattern ids only, never matched text. Standard library only."""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote

from . import paths
from . import review_policy as rp
from .util import AFError, now_iso, read_json, write_json

HIGH = rp.rank("high")


def backtest_dir() -> Path:
    return paths.data_dir() / "backtest"


def cache_file(repo, number) -> Path:
    stem = re.sub(r"[^a-z0-9._-]", "-", f"{repo.replace('/', '-')}-{int(number)}".lower())
    return backtest_dir() / "prs" / f"{stem}.json"


def labels_file() -> Path:
    return backtest_dir() / "labels.json"


def key(repo, number) -> str:
    return f"{repo}#{int(number)}"


# ------------------------------------------------------------------ fetching (read-only GitHub calls)

def recent_closed(gh, repo, limit):
    """The `limit` most recently closed PRs (merged or not), newest first. GitHub can't sort by
    closed_at, so the last 100 created are fetched and sorted here."""
    items = json.loads(gh([f"repos/{repo}/pulls?state=closed&sort=created&direction=desc&per_page=100"]))
    items = [p for p in items if isinstance(p, dict) and isinstance(p.get("number"), int) and p.get("closed_at")]
    items.sort(key=lambda p: (p["closed_at"], p["number"]), reverse=True)
    return items[:limit]


def fetch_pr(gh, repo, p) -> dict:
    """Cache entry for one listed PR: metadata, diff and base-side policy, or an error."""
    n = p["number"]
    base = p.get("base") or {}
    entry = {"repo": repo, "number": n, "url": p.get("html_url") or f"https://github.com/{repo}/pull/{n}",
             "title": p.get("title") or "", "author": (p.get("user") or {}).get("login"),
             "merged": bool(p.get("merged_at")), "created_at": p.get("created_at"), "closed_at": p.get("closed_at"),
             "base_ref": base.get("ref"), "base_sha": base.get("sha"),
             "head_sha": (p.get("head") or {}).get("sha"), "fetched_at": now_iso()}
    try:
        entry["diff"] = gh(["-H", "Accept: application/vnd.github.v3.diff", f"repos/{repo}/pulls/{n}"])
    except AFError as e:
        entry["error"] = f"diff: {str(e)[:300]}"
        return entry
    ref = entry["base_sha"] or entry["base_ref"] or "main"
    try:
        entry["policy_text"] = gh(["-H", "Accept: application/vnd.github.raw",
                                   f"repos/{repo}/contents/{rp.REPO_POLICY_PATH}?ref={quote(ref, safe='/')}"])
        entry["policy_where"] = f"{repo}@{ref[:12]}:{rp.REPO_POLICY_PATH}"
    except AFError as e:
        if "404" not in str(e) and "Not Found" not in str(e):
            entry["error"] = f"repo policy: {str(e)[:300]}"
            return entry
        entry["policy_text"], entry["policy_where"] = None, None
    return entry


def fetch(gh, repos, limit=30, refresh=False) -> dict:
    """Lists and caches each repo's last `limit` closed PRs. Cached entries without an error are
    reused unless refresh. Returns {repo: {"listed": [numbers], "error": str|None}}."""
    out = {}
    for r in repos:
        repo = r["repo"]
        try:
            listed = recent_closed(gh, repo, limit)
        except AFError as e:
            out[repo] = {"project": r["project"], "listed": [], "error": str(e)[:300]}
            continue
        for p in listed:
            f = cache_file(repo, p["number"])
            cached = read_json(f, None)
            if refresh or not isinstance(cached, dict) or cached.get("error"):
                write_json(f, fetch_pr(gh, repo, p))
        out[repo] = {"project": r["project"], "listed": [p["number"] for p in listed], "error": None}
    write_json(backtest_dir() / "set.json", {"limit": limit, "fetched_at": now_iso(), "repos": out})
    return out


# ------------------------------------------------------------------ flooring (pure, from the cache)

def hit_ids(categories):
    """Every pattern id that fired, e.g. auth:path:**/auth/**, auth:pattern#2, secrets:critical#0."""
    ids = set()
    for c in categories:
        for e in c["evidence"]:
            if e["match"] == "path":
                ids.add(f"{c['id']}:path:{e['pattern']}")
            else:
                kind = "critical" if e["match"] == "critical_pattern" else "pattern"
                ids.add(f"{c['id']}:{kind}#{e['pattern_index']}")
    return sorted(ids)


def floor_entry(entry, global_doc) -> dict:
    row = {"key": key(entry["repo"], entry["number"]), "repo": entry["repo"], "number": entry["number"],
           "url": entry.get("url"), "merged": entry.get("merged")}
    if entry.get("error"):
        return {**row, "error": entry["error"]}
    try:
        repo_doc = rp.parse_policy(entry["policy_text"], entry["policy_where"]) if entry.get("policy_text") else None
        policy, warnings = rp.merge(global_doc, repo_doc)
        r = rp.floor(entry.get("diff") or "", policy, max_evidence=None)
    except AFError as e:
        return {**row, "error": str(e)[:300]}
    return {**row, "floor": r["floor"], "categories": [c["id"] for c in r["categories"]],
            "hits": hit_ids(r["categories"]),
            "evidence": [{"category": c["id"], "file": e["file"], "line": e.get("line"),
                          "pattern": e["pattern"] if e["match"] == "path" else f"{e['match']}#{e['pattern_index']}"}
                         for c in r["categories"] for e in c["evidence"]],
            "files": r["files"], "additions": r["additions"], "deletions": r["deletions"],
            "repo_policy": entry.get("policy_where"), "warnings": warnings}


def run(set_doc, global_path=None) -> list:
    """Floor rows for every PR in the fetched set, in repo order then newest first."""
    g = rp.load_global(global_path)
    rows = []
    for repo, info in set_doc["repos"].items():
        for n in info["listed"]:
            entry = read_json(cache_file(repo, n), None)
            if not isinstance(entry, dict):
                rows.append({"key": key(repo, n), "repo": repo, "number": n, "error": "not cached"})
                continue
            rows.append({**floor_entry(entry, g), "project": info.get("project")})
    return rows


def compare(rows, labels, category_ids) -> dict:
    """Floor rows against user labels. A labeled PR is protected when the user gave high or critical and
    named a policy category; recall is the share of protected PRs whose floor is high or above.
    A false positive is a floor of high or above where the user said low or medium."""
    by_key = {r["key"]: r for r in rows if not r.get("error")}
    labeled = {k: v for k, v in labels.items() if k in by_key and v.get("tier") in rp.TIERS}
    protected, misses, fps, fp_by_hit, critical = [], [], [], {}, {"user_critical": 0, "floor_critical": 0,
                                                                   "both": 0}
    for k, lab in sorted(labeled.items()):
        r = by_key[k]
        user, fl = rp.rank(lab["tier"]), rp.rank(r["floor"])
        if user >= HIGH and lab.get("category") in category_ids:
            protected.append(k)
            if fl < HIGH:
                misses.append({"key": k, "floor": r["floor"], "user": lab["tier"], "category": lab["category"]})
        if fl >= HIGH and user < HIGH:
            fps.append({"key": k, "floor": r["floor"], "user": lab["tier"], "hits": r["hits"]})
            for h in r["hits"]:
                fp_by_hit[h] = fp_by_hit.get(h, 0) + 1
        if fl >= HIGH:
            critical["user_critical"] += lab["tier"] == "critical"
            critical["floor_critical"] += r["floor"] == "critical"
            critical["both"] += lab["tier"] == "critical" and r["floor"] == "critical"
    floor_high = [k for k in labeled if rp.rank(by_key[k]["floor"]) >= HIGH]
    return {"labeled": len(labeled), "protected": len(protected),
            "recall": (len(protected) - len(misses)) / len(protected) if protected else None,
            "misses": misses, "floor_high_labeled": len(floor_high), "false_positives": fps,
            "fp_rate": len(fps) / len(floor_high) if floor_high else None,
            "fp_by_hit": dict(sorted(fp_by_hit.items(), key=lambda kv: (-kv[1], kv[0]))),
            "on_floor_high": critical}


def summary(rows) -> dict:
    per = {}
    for r in rows:
        s = per.setdefault(r["repo"], {"prs": 0, "errors": 0, "low": 0, "medium": 0, "high": 0, "critical": 0})
        s["prs"] += 1
        if r.get("error"):
            s["errors"] += 1
        else:
            s[r["floor"]] += 1
    hits = {}
    for r in rows:
        for h in r.get("hits", []):
            hits[h] = hits.get(h, 0) + 1
    return {"per_repo": per, "hits": dict(sorted(hits.items(), key=lambda kv: (-kv[1], kv[0])))}


def backtest(gh=None, limit=30, refresh=False, offline=False, global_path=None) -> dict:
    from . import review
    if offline:
        set_doc = read_json(backtest_dir() / "set.json", None)
        if not isinstance(set_doc, dict):
            raise AFError("no cached backtest set; run review backtest without --offline first")
    else:
        repos, _skipped = review.queue_repos()
        fetch(gh or review._default_gh, repos, limit=limit, refresh=refresh)
        set_doc = read_json(backtest_dir() / "set.json", {})
    rows = run(set_doc, global_path)
    labels = read_json(labels_file(), {}) or {}
    cats = set(rp.load_global(global_path)["categories"]) | {rp.CONTROL_CHARACTER_PATH}
    out = {"set": {repo: {"listed": len(i["listed"]), "error": i.get("error")} for repo, i in set_doc["repos"].items()},
           "rows": rows, **summary(rows)}
    if labels:
        out["comparison"] = compare(rows, labels, cats)
    return out


def latency_baseline() -> dict:
    """Median hours from creation to merge over the cached merged PRs (all tiers), for calibrate's latency
    comparison. Pure reads. Entries cached before `created_at` was stored (refresh to add it) don't count;
    with none usable the baseline is unavailable and says why."""
    from .util import parse_iso
    d = backtest_dir() / "prs"
    hours, cached = [], 0
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        e = read_json(f, None)
        if not isinstance(e, dict) or e.get("error"):
            continue
        cached += 1
        a, b = parse_iso(e.get("created_at")), parse_iso(e.get("closed_at"))
        if e.get("merged") and a and b:
            hours.append(max(0.0, (b - a).total_seconds() / 3600))
    if not hours:
        why = ("no offline backtest cache" if not cached else
               f"the offline backtest cache holds {cached} PRs but none with a creation time and a merge "
               f"(run review backtest --refresh to store it)")
        return {"available": False, "prs": 0, "median_hours": None, "note": why}
    hours.sort()
    mid = len(hours) // 2
    med = hours[mid] if len(hours) % 2 else (hours[mid - 1] + hours[mid]) / 2
    return {"available": True, "prs": len(hours), "median_hours": med, "note": None}


def _pct(x):
    return "n/a" if x is None else f"{x * 100:.0f}%"


def format_backtest(b) -> str:
    lines = ["repo                                   prs  err  low  med  high crit"]
    for repo, s in b["per_repo"].items():
        lines.append(f"{repo:<38} {s['prs']:>3} {s['errors']:>4} {s['low']:>4} {s['medium']:>4} {s['high']:>5} "
                     f"{s['critical']:>4}")
    for repo, s in b["set"].items():
        if s.get("error"):
            lines.append(f"error: could not list {repo}: {s['error']}")
    for r in b["rows"]:
        if r.get("error"):
            lines.append(f"error: {r['key']}: {r['error']}")
    if b["hits"]:
        lines.append("pattern hits (PRs):")
        lines += [f"  {n:>3}  {h}" for h, n in b["hits"].items()]
    c = b.get("comparison")
    if c:
        lines.append(f"labeled {c['labeled']}; protected {c['protected']}; floor recall {_pct(c['recall'])}; "
                     f"false positives {len(c['false_positives'])} of {c['floor_high_labeled']} floor-high "
                     f"({_pct(c['fp_rate'])})")
        lines += [f"  miss: {m['key']} floor {m['floor']}, user {m['user']} ({m['category']})" for m in c["misses"]]
        lines += [f"  fp {n:>3}  {h}" for h, n in c["fp_by_hit"].items()]
    return "\n".join(lines)
