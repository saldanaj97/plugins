"""Risk review phase 4 (docs/risk-review.md section 7): the merge gate.

`gate` answers one question for lead-eng: may an agent merge this pull request now, without asking the
user? It reads GitHub (read-only) and the reviews store, and when every check passes it writes a merge
ticket for the PR's current head. The guard lets lead-eng run `gh pr merge` only with a fresh ticket
that matches the PR and the head named by `--match-head-commit`, so the merge itself stays a visible
command and a repository's own hooks still run on it.

The ticket folder is protected by the guard: no factory role may write there except through this CLI.

The refresh fails closed: when the project's clone is missing, the fetch fails, the sync fails, or a low-tier or
agent merge still inside its revert window has no escaped-defect tracking (vcs.level off, clone missing, merge
commit not on the default branch), the gate waits for the user with that reason, because a revert of that merge
could not be seen. Nothing but the chief's `review sync` refreshed these records before, and it never fetched.

What the gate requires, in order (the first failures are all reported, so one run shows every reason):
1. The PR is the factory's own: `prs track` recorded it.
2. Auto-merge is allowed for the project (`project set auto_merge=off|low`, default low), and no
   tripwire fired since the user last set it: a revert of a low-tier merge, or an audit that found a
   high finding, in the same repository.
3. The PR is open, not a draft, and GitHub calls it mergeable without conflicts or blocked rules.
4. The stored classification covers this head and base ref and meets the current floor.
5. Its tier and floor are low and no protected category matched. Neither gate can authenticate chat
   messages, so neither can authorize an automatic merge that requires Juan's direct approval.
6. No critical or high concern in the packet.
7. CI is green on the head and every check required by the base policy for the changed paths passed.
8. Every review thread is resolved.
9. The PR is not waiting on its 10% audit: only the main session records audits.

Everything read from GitHub is untrusted text."""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
from time import monotonic

from . import paths, review_checks, review_policy
from .util import AFError, atomic_write, locked, now_iso, parse_iso, read_json, write_json

TICKET_TTL_SECONDS = 15 * 60
RECHECK_SECONDS = 7  # leave room for the rest of the 10-second guard hook
MODES = ("off", "low", "medium")
DEFAULT_MODE = "low"
MERGEABLE = ("clean", "has_hooks")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)$")
THREADS_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
                 "pullRequest(number:$number){reviewThreads(first:100){totalCount nodes{isResolved}}}}}")


def tickets_dir():
    return paths.state_dir() / "merge-tickets"


def ticket_file(repo, number):
    # "--" can't occur in a GitHub owner, so owner--name--number names one PR only.
    owner, name = repo.lower().split("/", 1)
    return tickets_dir() / f"{owner}--{name}--{int(number)}.json"


def parse_url(url):
    m = URL_RE.match((url or "").strip().rstrip("/"))
    if not m:
        raise AFError("give the pull request's full URL: https://github.com/<owner>/<repo>/pull/<number>")
    owner, name, number = m.group(1), m.group(2), int(m.group(3))
    return f"{owner}/{name}", number, f"https://github.com/{owner}/{name}/pull/{number}"


def project_mode(project):
    """(mode, set_at) for a project: auto_merge off, low or medium (default low)."""
    from . import projects
    data = projects.load_project(project) if project else None
    if not isinstance(data, dict):
        return DEFAULT_MODE, None
    mode = data.get("auto_merge") or DEFAULT_MODE
    return (mode if mode in MODES else "off"), data.get("auto_merge_set_at")


def merge_floor_reason(risk):
    """Fixed across local tickets and CI, including legacy medium settings and accepted lessons."""
    if risk.get("tier") == "low" and risk.get("floor") == "low" and risk.get("categories") == []:
        return None
    return ("Only unprotected low-risk PRs can merge automatically. An agent needs Juan's own message "
            "typed in the merging agent's thread for this PR and head. The gate cannot verify it, "
            "so Juan must merge manually.")


def _after(stamp, since):
    if not since:
        return True
    a, b = parse_iso(stamp), parse_iso(since)
    return a is None or b is None or a >= b


def tripwires(repo, since):
    """Calibration failures in this repo since the user last set auto_merge: they stop agent merges.
    A revert counts for a low-tier merge and for any merge an agent made through the gate."""
    from .review_calibrate import load_docs
    out = []
    for d in load_docs(repo):
        tag = f"{d.get('repo')}#{d.get('number')}"
        m = d.get("merge") or {}
        if m.get("tier_at_merge") == "low" or m.get("by_agent"):
            for e in d.get("escapes") or []:
                if e.get("type") == "revert" and _after(e.get("detected_at"), since):
                    out.append(f"{tag}: a {m.get('tier_at_merge') or 'classified'}-tier merge"
                               f"{' by an agent' if m.get('by_agent') else ''} was reverted")
        res = (d.get("audit") or {}).get("result") or {}
        if res.get("high_finding") and _after(res.get("recorded_at"), since):
            out.append(f"{tag}: its audit found a high finding")
    return out


def _threads_resolved(gh, repo, number):
    owner, name = repo.split("/", 1)
    got = json.loads(gh(["graphql", "-f", f"query={THREADS_QUERY}", "-f", f"owner={owner}",
                         "-f", f"name={name}", "-F", f"number={number}"]))
    t = (((got.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
    nodes = t.get("nodes") or []
    if (t.get("totalCount") or 0) > len(nodes):
        return None  # more threads than one page shows: can't tell
    return sum(1 for n in nodes if not n.get("isResolved"))


def _merge_method(repo_info):
    for key, flag in (("allow_merge_commit", "--merge"), ("allow_squash_merge", "--squash"),
                      ("allow_rebase_merge", "--rebase")):
        if repo_info.get(key, key == "allow_merge_commit"):
            return flag
    return "--merge"


def _fetch_clone(root):
    """git fetch in the project's clone. None on success, else why it failed."""
    from . import vcs_local as vl
    if not vl._ok(root, "remote", "get-url", "origin"):
        return "no origin remote to fetch"
    # Non-interactive: a credential prompt must fail the fetch, not hang the gate. ssh gets BatchMode only
    # when the user has configured no ssh command of their own (env or core.sshCommand).
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if not (env.get("GIT_SSH_COMMAND") or env.get("GIT_SSH") or vl._run(root, "config", "--get", "core.sshCommand",
                                                                       check=False)):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    try:
        r = subprocess.run(["git", "-C", str(root), "fetch", "--quiet"], capture_output=True, text=True,
                           errors="replace", stdin=subprocess.DEVNULL, timeout=180, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        return f"git fetch: {e}"[:200]
    if r.returncode != 0:
        return f"git fetch failed: {(r.stderr or r.stdout).strip()}"[:200]
    return None


def _on_default_branch(root, sha):
    """True when sha is in the clone and an ancestor of its default ref (the one that is ahead)."""
    from . import vcs_local as vl
    if not vl._existing(root, [sha]):
        return False
    _name, refs = vl._default_refs(root)
    return bool(refs) and vl._is_ancestor(root, sha, refs[0])


def _refresh(repo, gh, now_stamp, fetch):
    """Fetch the project's clone and run the repo-scoped sync, so merges and reverts are current before the
    tripwires are read. Returns the reasons (empty when everything is fresh and escaped defects are tracked)."""
    from pathlib import Path
    from . import review_calibrate as rc
    from . import vcs_local as vl
    reasons = []
    at = parse_iso(now_stamp) or datetime.datetime.now(datetime.timezone.utc)
    root, _level = rc._clone_for(repo)
    clone_ok = False
    if not root:
        reasons.append(f"no registered project for {repo}: its clone can't be refreshed, so reverts can't be checked")
    elif not Path(str(root)).is_dir() or not vl._ok(root, "rev-parse", "--git-dir"):
        reasons.append(f"the project's clone is missing or not a git repository ({root}): it can't be refreshed, "
                       "so reverts can't be checked")
    else:
        clone_ok = True
        err = (fetch or _fetch_clone)(root)
        if err:
            reasons.append(f"could not fetch the project's clone ({str(err)[:150]}): reverts since the last "
                           "fetch can't be seen")
    try:
        res = rc.sync(gh=gh, repo=repo, now=at)
        if res.get("failed"):
            lines = "; ".join(str(x)[:150] for x in (res.get("lines") or [])[:3])
            reasons.append(f"could not refresh this repository's merge and revert records (review sync "
                           f"failed): {lines}")
    except Exception as e:  # the refresh must never crash the gate: an unrefreshed store waits for the user
        reasons.append(f"could not refresh this repository's merge and revert records: {str(e)[:150]}")
    for d in rc.load_docs(repo):
        m = d.get("merge") or {}
        sc = d.get("escape_scan") or {}
        if not (m.get("tier_at_merge") == "low" or m.get("by_agent")):
            continue
        t0 = parse_iso(m.get("merged_at"))
        if t0 is None or at > t0 + datetime.timedelta(days=rc.FIX_WINDOW_DAYS):
            continue  # a revert after the window doesn't count, so an untracked old merge doesn't block
        tag = f"{d['repo']}#{d['number']}"
        if not sc.get("tracked"):
            reasons.append(f"escaped defects aren't tracked for {tag} "
                           f"({str(sc.get('note') or 'no scan recorded')[:150]}): a revert of it can't be seen")
        elif clone_ok and not _on_default_branch(root, str(m.get("merge_commit_sha") or "").lower()):
            reasons.append(f"the merge commit of {tag} isn't on the clone's default branch: "
                           "a revert of it can't be seen")
    return reasons


def _requirements(text, where):
    return review_policy.parse_policy(text, where).get("required_checks", []) if text is not None else []


def gate(url, gh=None, now=None, fetch=None) -> dict:
    """Check every condition; write a ticket only when all pass. Never merges and never writes to GitHub.
    `fetch(root)` returns None on success or an error string (tests inject it)."""
    from . import prs, review
    from .review_calibrate import audit_status, latest_entry
    gh = gh or review._default_gh
    repo, number, clean = parse_url(url)
    ticket_file(repo, number).unlink(missing_ok=True)  # a denied or interrupted gate revokes the old ticket
    reasons = []
    out = {"repo": repo, "number": number, "url": clean, "allowed": False, "reasons": reasons}

    if f"{repo}#{number}".lower() not in {k.lower() for k in prs.tracked()}:
        reasons.append("not a factory pull request: `prs track` never recorded it, so the user merges it")
    from .projects import project_for_repo_slug, slugify
    project = project_for_repo_slug(slugify(repo.replace("/", "-")))
    mode, since = project_mode(project)
    tiers = ("low",) if mode in ("low", "medium") else ()
    out.update(project=project, mode=mode, allowed_tiers=list(tiers))
    if not tiers:
        reasons.append("auto-merge is off for this project (`project set auto_merge`)")
    if not reasons:  # already waiting for the user whatever the refresh finds: skip the fetch
        reasons += _refresh(repo, gh, now or now_iso(), fetch)
    trips = tripwires(repo, since)
    if trips:
        reasons += [f"tripwire: {t}; agent merges stay off in this repo until the user sets auto_merge again"
                    for t in trips]

    try:
        pr = json.loads(gh([f"repos/{repo}/pulls/{number}"]))
        head = ((pr.get("head") or {}).get("sha") or "").lower()
        ms = (pr.get("mergeable_state") or "unknown").lower()
        base = (pr.get("base") or {}).get("ref")
    except (AFError, ValueError, AttributeError, TypeError) as e:
        reasons.append(f"could not read the pull request from GitHub: {str(e)[:150]}")
        return out
    out["head_sha"] = head
    if pr.get("state") != "open" or pr.get("merged"):
        reasons.append(f"the pull request is {'merged' if pr.get('merged') else pr.get('state')}, not open")
    if pr.get("draft"):
        reasons.append("the pull request is a draft")
    if ms not in MERGEABLE:
        reasons.append(f"GitHub's merge state is {ms!r}, not clean (conflicts, blocked rules, failing or "
                       "pending checks, or not computed yet: run the gate again in a minute)")

    doc = read_json(review.store_file(repo, number), None)
    entry = None
    if not isinstance(doc, dict) or not doc.get("latest"):
        reasons.append("no stored classification: classify and record it first (lead-eng step 10)")
    else:
        if doc.get("stale"):
            reasons.append("the stored classification is stale: classify and record the new head first")
        if (doc.get("latest") or "").lower() != head:
            reasons.append(f"the stored classification is for {str(doc.get('latest'))[:12]}, "
                           f"not the current head {head[:12]}")
        else:
            entry = latest_entry(doc)
            if not entry:
                reasons.append("missing classification for the current head: classify and record it first")
            else:
                classified_base = (entry.get("pr") or {}).get("base")
                if not classified_base or classified_base != base:
                    reasons.append(f"classified against base {classified_base or '?'}, not {base}: "
                                   "classify and record it again")
    risk = (entry or {}).get("risk") or {}
    tier = risk.get("tier")
    out["tier"] = tier
    if entry and (reason := merge_floor_reason(risk)):
        reasons.append(reason)
    concerns = [c for c in ((entry or {}).get("concerns") or []) if c.get("severity") in ("critical", "high")]
    if concerns:
        reasons.append(f"{len(concerns)} critical or high concern(s) in the packet")
    if isinstance(doc, dict) and audit_status(doc) == "pending":
        reasons.append("picked for the 10% audit and not audited yet: the main session records the audit "
                       "(`review audit --pr`), then the gate can pass")

    if head and SHA_RE.match(head):
        try:
            diff, text, where, info = review.pr_source(clean, gh=gh)
            if (info["head_sha"] or "").lower() != head or info["base"] != base:
                raise AFError("the PR head or base changed while reading the review policy")
            base_sha = info["base_sha"]
            report = review.floor_report(diff, text, where)
            if tier in review_policy.TIERS and review_policy.rank(tier) < review_policy.rank(report["floor"]):
                categories = ", ".join(c["id"] for c in report["categories"])
                reasons.append(f"classified {tier}, but the current floor is {report['floor']} ({categories}): "
                               "classify and record it again")
            reasons += review_checks.block_reasons(gh, repo, number, pr, base_sha, head, _requirements(text, where))
        except review_checks.READ_ERRORS as e:
            reasons.append(f"could not verify the current floor and required checks: {e}")
        try:
            green = review.ci_green(gh, repo, head)
        except (AttributeError, TypeError, ValueError):
            green = False  # malformed run or count
        if not green:
            reasons.append("CI is not green on the head (nothing ran and passed, or a check failed or is pending)")
        try:
            open_threads = _threads_resolved(gh, repo, number)
        except (AFError, ValueError, AttributeError, TypeError) as e:
            open_threads = None
            reasons.append(f"could not read review threads: {str(e)[:150]}")
        else:
            if open_threads is None:
                reasons.append("more than 100 review threads: can't confirm they are resolved")
            elif open_threads:
                reasons.append(f"{open_threads} review thread(s) unresolved")
    else:
        reasons.append("GitHub returned no head commit")

    if reasons:
        return out
    try:
        repo_info = json.loads(gh([f"repos/{repo}"]))
    except (AFError, ValueError):
        repo_info = {}
    method = _merge_method(repo_info if isinstance(repo_info, dict) else {})
    stamp = now or now_iso()
    issued = parse_iso(stamp) or datetime.datetime.now(datetime.timezone.utc)
    expires = (issued + datetime.timedelta(seconds=TICKET_TTL_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ticket = {"repo": repo.lower(), "number": number, "head_sha": head, "base": base, "base_sha": base_sha,
              "tier": tier, "issued_at": stamp, "expires_at": expires}
    paths.ensure_layout()
    with locked(paths.lock_file()):
        tickets_dir().mkdir(parents=True, exist_ok=True)
        f = review.store_file(repo, number)
        previous = f.read_text(encoding="utf-8")
        d = json.loads(previous)
        d["agent_merge"] = {"head_sha": head, "tier": tier, "ticket_at": stamp}
        write_json(f, d)
        target = ticket_file(repo, number)
        try:
            write_json(target, ticket)
        except BaseException:
            target.unlink(missing_ok=True)
            atomic_write(f, previous)
            raise
    out.update(allowed=True, ticket=ticket,
               command=f"gh pr merge {clean} --match-head-commit {head} {method}")
    return out


def check_ticket(repo, number, head_sha, now=None):
    """None when a fresh ticket matches; else the reason. Used by the guard, which blocks on any reason."""
    if not SHA_RE.match((head_sha or "").lower()):
        return "the merge must name the head commit: --match-head-commit <40-character sha>"
    t = read_json(ticket_file(repo, number), None)
    if not isinstance(t, dict):
        return f"no merge ticket for {repo}#{number}: run `agent-factory review gate <url>` first"
    if t.get("repo") != repo.lower() or t.get("number") != int(number):
        return "the merge ticket names another pull request"
    if (t.get("head_sha") or "").lower() != head_sha.lower():
        return "the merge ticket is for another head commit: run the gate again"
    exp = parse_iso(t.get("expires_at"))
    at = parse_iso(now) if now else datetime.datetime.now(datetime.timezone.utc)
    if exp is None or at is None or at >= exp:
        return "the merge ticket expired: run the gate again"
    # An older gate could issue medium tickets. Even a valid low ticket can outlive a reclassification.
    if t.get("tier") != "low":
        return "the merge ticket must be low risk"
    if not isinstance(t.get("base"), str) or not t["base"].strip():
        return "the merge ticket has no base: run the gate again"

    if not isinstance(t.get("base_sha"), str) or not SHA_RE.fullmatch(t["base_sha"].lower()):
        return "the merge ticket has no valid base SHA: run the gate again"

    # All gh calls share one deadline, including pagination. Also check after the last response.
    from . import prs, review
    from .review_calibrate import latest_entry
    deadline = monotonic() + RECHECK_SECONDS

    def classification_problem():
        doc = read_json(review.store_file(repo, number), None)
        if not isinstance(doc, dict) or doc.get("stale") or doc.get("latest") != head_sha.lower():
            return "no current classification for the ticketed head: run the gate again"
        entry = latest_entry(doc) or {}
        if (entry.get("pr") or {}).get("base") != t["base"]:
            return "the classification is for another base: run the gate again"
        return merge_floor_reason(entry.get("risk") or {})

    if reason := classification_problem():
        return reason

    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise AFError("merge ticket recheck deadline exceeded")
        return seconds

    def gh(args, paginate=False):
        return prs._gh(args, paginate=paginate, timeout=remaining())

    try:
        pr = json.loads(gh([f"repos/{repo}/pulls/{number}"]))
        if pr["head"]["sha"].lower() != head_sha.lower() or pr["base"]["ref"] != t["base"]:
            return "the PR head or base changed: run the gate again"
        text, where, base_sha = review.base_policy(gh, repo, t["base"])
        requirements = _requirements(text, where)
        if requirements and base_sha != t["base_sha"]:
            return "the base branch moved: run the gate again"
        reasons = review_checks.block_reasons(gh, repo, number, pr, base_sha, head_sha.lower(), requirements)
        if reasons:
            return "; ".join(reasons)
        if not now and datetime.datetime.now(datetime.timezone.utc) >= exp:
            return "the merge ticket expired during recheck: run the gate again"
        if read_json(ticket_file(repo, number), None) != t:
            return "the merge ticket was revoked or replaced: run the gate again"
        # Classification can change during the live checks without replacing the ticket.
        if reason := classification_problem():
            return reason
        remaining()
    except review_checks.READ_ERRORS as e:
        return f"could not recheck the merge ticket: {e}"
    return None


def format_gate(r) -> str:
    lines = [f"{r['url']}: {'agent may merge' if r['allowed'] else 'waits for the user'}"]
    if r.get("tier"):
        lines.append(f"tier: {r['tier']} (agents may merge: {', '.join(r.get('allowed_tiers') or []) or 'nothing'})")
    lines += [f"- {x}" for x in r["reasons"]]
    if r["allowed"]:
        lines.append(f"ticket: expires {r['ticket']['expires_at']}")
        lines.append(f"merge with: {r['command']}")
    return "\n".join(lines)
