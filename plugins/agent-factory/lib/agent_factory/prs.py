"""Tracks the pull requests the factory opened and records the user's decisions on them.

Only gh api is used (never gh pr). Comments carrying the factory marker are the factory's own
and are skipped: agents post as the same GitHub user as the user.

Projects opted in to vcs.level factory-prs (or all) are read in full. Below that (off or local), sync
reads only whether the factory's own PR was merged or closed, and its title, and records that decision
alone. What sync records, as signals for the brain (all text from GitHub is untrusted data):
- pr_outcome: the user's reviews and comments, with inline code context (trust "user"); below
  factory-prs, the decision only (meta.minimal);
- user_commit: commits the user added to a factory PR after the factory's latest handback;
- check_failure: failed CI checks on a handback sha (trust "ci");
- third_party_comment: other people's or bots' comments, only with vcs.third_party on.
`track` also records the PR's head as a handback; run it again after a later factory push.
At every level, an open tracked PR whose head moved past its stored review packet gets the packet
marked stale (review.mark_stale), from the PR already read.
At every level, when a tracked PR is merged, the queue items its body lists as `Resolves-Queue: q-...`
are marked done: the body is the factory's own."""
from __future__ import annotations

import json
import re
import subprocess

from . import events, factory_work, paths, projects
from .projects import project_for_repo_slug, registered, slugify
from .util import AFError, locked, now_iso, read_json, write_json

MARKER = "<!-- agent-factory -->"
MAX_CHARS = 1500
MAX_COMMENTS = 20
MAX_BODY = 500
MAX_FILES = 30
MAX_PATCH = 1500
MAX_REMEMBERED = 300  # shas kept per tracked entry
MAX_CHECKS_PER_SYNC = 10
FAIL_CONCLUSIONS = ("failure", "timed_out")
REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")
SUGGESTION_RE = re.compile(r"```suggestion[^\n]*\n(.*?)```", re.S)
QUEUE_LINE_RE = re.compile(r"^[ \t>*-]*Resolves-Queue:[ \t]*(.+)$", re.M | re.I)
QUEUE_ID_RE = re.compile(r"q-\d{8}-[0-9a-f]+")
URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d+)/?$")


def store_path():
    return paths.state_dir() / "prs.json"


def _load():
    s = read_json(store_path(), {}) or {}
    if not isinstance(s.get("tracked"), dict):
        s["tracked"] = {}
    return s


def parse_url(url: str):
    u = re.split(r"[?#]", url.strip())[0].rstrip("/")
    u = re.sub(r"/(files|commits|checks)$", "", u)
    m = URL_RE.match(u)
    if not m:
        raise AFError(f"not a pull request URL: {url}")
    return m.group(1), m.group(2), int(m.group(3)), u


def _gh(args, paginate=False, timeout=120):
    cmd = ["gh", "api"] + (["--paginate"] if paginate else []) + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError:
        raise AFError("gh is not installed; the prs commands need the GitHub CLI")
    except subprocess.SubprocessError as e:
        raise AFError(f"gh api failed: {e}")
    if r.returncode != 0:
        raise AFError(f"gh api {' '.join(args[:1])} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def _json(args):
    return json.loads(_gh(args))


def _json_lines(args, jq):
    """Run gh api --paginate with a jq that prints one JSON value per element."""
    out = []
    for line in _gh(list(args) + ["--jq", jq], paginate=True).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            v = json.loads(line)
            if isinstance(v, str):
                v = json.loads(v)
        except ValueError:
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def track(url: str, project=None) -> str:
    owner, name, number, clean = parse_url(url)
    tkey = f"{owner}/{name}#{number}"
    # The project whose remote is this repo wins; else the project the command ran in.
    project = project_for_repo_slug(slugify(f"{owner}-{name}")) or (project if registered(project) else None)
    paths.ensure_layout()
    with locked(paths.lock_file()):
        s = _load()
        if tkey in s["tracked"]:
            msg = f"already tracked: {clean}"
        else:
            s["tracked"][tkey] = {"url": clean, "project": project, "since": now_iso(), "tracked": now_iso()}
            write_json(store_path(), s)
            msg = f"tracking: {clean}"
    if not registered(project):
        return msg + " (no registered project, so no handback recorded)"
    # The PR's head now is what the factory hands back; a later `prs track` records a newer head.
    try:
        pr = _json([f"repos/{owner}/{name}/pulls/{number}"])
        ref, sha = (pr.get("head") or {}).get("ref"), (pr.get("head") or {}).get("sha")
        factory_work.record_handback(project, ref, sha, pr=clean, role="lead-eng")
    except (AFError, ValueError) as e:
        return f"{msg} (could not read the PR from GitHub, so no handback was recorded: {str(e)[:150]})"
    return f"{msg}; handback recorded at {sha[:9]} on {ref}"


def tracked():
    return _load()["tracked"]


def _comments(path, time_field, kind):
    jq = ('.[] | {t: .%s, u: .user.login, ut: .user.type, k: "%s", b: (.body // ""), state: .state, '
          'path: .path, line: (.line // .original_line), hunk: .diff_hunk} | @json' % (time_field, kind))
    return [c for c in _json_lines([path], jq) if c.get("t")]


def _comment_meta(c):
    body = c.get("b") or ""
    m = SUGGESTION_RE.search(body)
    hunk = "\n".join((c.get("hunk") or "").splitlines()[-6:])
    return {"path": c.get("path"), "line": c.get("line"), "diff_hunk": hunk,
            "suggestion": m.group(1) if m else None, "body": body[:MAX_BODY]}


def _user_commits(api, number, url, project, who, entry):
    """The user's commits on a factory PR after the latest handback, not yet reported."""
    hb = factory_work.latest_handback(project, pr=url)
    if not hb or not hb.get("sha"):
        return None
    commits = _json_lines([f"{api}/pulls/{number}/commits"],
                          '.[] | {sha: .sha, msg: .commit.message, login: .author.login, '
                          'parents: (.parents | length)} | @json')
    shas = [c.get("sha") for c in commits]
    if hb["sha"] not in shas:
        return None  # force-pushed away: the boundary is unknown, so claim nothing
    seen = set(entry.get("reported_shas") or [])
    new = []
    for c in commits[shas.index(hb["sha"]) + 1:]:
        if c.get("sha") in seen or (c.get("parents") or 0) > 1:
            continue
        if f"{factory_work.TRAILER}:" in (c.get("msg") or ""):
            continue
        if who and c.get("login") != who:
            continue
        new.append(c)
    return new


def _commit_details(api, new):
    files, patches = [], []
    for c in new[:20]:
        try:
            d = _json([f"{api}/commits/{c['sha']}"])
        except (AFError, ValueError):
            continue
        for f in d.get("files") or []:
            if f.get("filename") and f["filename"] not in files:
                files.append(f["filename"])
            if f.get("patch"):
                patches.append(f"--- {f.get('filename')}\n{f['patch']}")
    return files[:MAX_FILES], "\n".join(patches)[:MAX_PATCH]


def _check_failures(api, number, url, project, title, owner_repo, entry, closed):
    """Returns (events recorded, new checked shas)."""
    hbs = factory_work.handbacks(project, pr=url)
    checked = set(entry.get("checked_shas") or [])
    done, count = [], 0
    for i, h in enumerate(hbs):
        sha = h.get("sha")
        if not sha or sha in checked:
            continue
        if len(done) + count >= MAX_CHECKS_PER_SYNC:
            break
        data = _json([f"{api}/commits/{sha}/check-runs?per_page=100"])
        runs = data.get("check_runs") or []
        if not runs:
            if closed:
                done.append(sha)
            continue  # checks may not have started yet
        if any(r.get("status") != "completed" for r in runs):
            continue  # still running: look again next sync
        done.append(sha)
        bad = [r for r in runs if r.get("conclusion") in FAIL_CONCLUSIONS]
        if not bad:
            continue
        failed = [{"name": r.get("name"), "conclusion": r.get("conclusion"),
                   "title": (r.get("output") or {}).get("title"),
                   "summary": ((r.get("output") or {}).get("summary") or "")[:400]} for r in bad]
        events.add_event(
            "check_failure",
            f"Checks failed on the factory's push to PR #{number} {title} ({owner_repo}): "
            + ", ".join(str(f["name"]) for f in failed),
            project=project,
            meta={"url": url, "repo": owner_repo, "number": int(number), "sha": sha, "failed": failed,
                  "first_push": i == 0, "trust": "ci"},
        )
        count += 1
    return count, done


def _third_party(allc, who, since, project, url, owner_repo, number, title):
    others = sorted(
        (c for c in allc
         if c.get("u") and c.get("u") != who and c["t"] > since and MARKER not in (c.get("b") or "")
         and (c.get("b") or "").strip()),
        key=lambda c: c["t"],
    )
    if not others:
        return 0, None
    bots = {}
    for c in others:
        bots[c["u"]] = bots.get(c["u"], False) or c["u"].endswith("[bot]") or c.get("ut") == "Bot"
    events.add_event(
        "third_party_comment",
        f"{len(others)} comments from {', '.join(bots)} on factory PR #{number} {title} ({owner_repo}): "
        + " / ".join(f"{c['u']}: {' '.join(c['b'].split())[:200]}" for c in others[:5])[:MAX_CHARS],
        project=project,
        meta={"url": url, "repo": owner_repo, "number": int(number), "authors": list(bots), "bot": bots,
              "comments": [{"author": c["u"], "path": c.get("path"), "line": c.get("line"),
                            "body": c["b"][:MAX_BODY]} for c in others[:MAX_COMMENTS]],
              "trust": "bot" if all(bots.values()) else "third_party"},
    )
    return len(others), others[-1]["t"]


def resolved_queue_ids(body):
    """The queue item ids listed on `Resolves-Queue:` lines of a PR body, in order, without repeats."""
    out = []
    for m in QUEUE_LINE_RE.finditer(body or ""):
        for qid in QUEUE_ID_RE.findall(m.group(1)):
            if qid not in out:
                out.append(qid)
    return out


def _resolve_queue(proj, body, number, owner_repo, lines):
    """Marks the queue items a merged PR's body lists as done; unknown ids are reported, never fatal."""
    ids = resolved_queue_ids(body)
    if not ids or not registered(proj):
        return
    from . import queue_items
    done, unknown = [], []
    for qid in ids:
        try:
            if queue_items.show_item(proj, qid).get("status") == "done":
                continue
            queue_items.done_item(proj, qid)
            done.append(qid)
        except (AFError, OSError):
            unknown.append(qid)
    if done:
        lines.append(f"PR {number} {owner_repo}: merged, queue items marked done: {', '.join(done)}")
    if unknown:
        lines.append(f"PR {number} {owner_repo}: merged, but it names queue items that are not in {proj}: "
                     f"{', '.join(unknown)}")


def _review_stale(owner_repo, number, pr, lines):
    """Marks the PR's stored review packet stale when its head moved (docs/risk-review.md, phase 2).
    Uses the PR already read; never fails the sync."""
    from . import review
    head = (pr.get("head") or {}).get("sha")
    try:
        r = review.mark_stale(owner_repo, number, head)
    except (AFError, OSError, ValueError) as e:
        lines.append(f"PR {number} {owner_repo}: could not check its review packet: {str(e)[:150]}")
        return
    if not r:
        return
    if r["action"] == "marked":
        was = f" (was {r['tier']})" if r.get("tier") else ""
        lines.append(f"PR {number} {owner_repo}: new head {r['head_sha'][:9]} since its risk classification at "
                     f"{r['classified'][:9]}{was}; review packet marked stale, reclassify with worker-risk")
    else:
        lines.append(f"PR {number} {owner_repo}: head is back at its classified commit {r['classified'][:9]}; "
                     f"stale mark cleared")


def _minimal_outcome(entry, tkey, pr, lines):
    """Below factory-prs: record only the decision on a merged or closed PR."""
    owner_repo, _, number = tkey.partition("#")
    proj, url = entry.get("project"), entry.get("url")
    title = pr.get("title") or ""
    decision = "merged" if pr.get("merged") else "abandoned"
    events.add_event(
        "pr_outcome", f"PR #{number} {title} ({owner_repo}): {decision}", project=proj,
        meta={"url": url, "repo": owner_repo, "number": int(number), "title": title,
              "decision": decision, "minimal": True, "trust": "user"},
    )
    lines.append(f"PR {number} {owner_repo}: {decision}, decision recorded (learning is below factory-prs, "
                 f"so nothing else was read)")
    if decision == "merged":
        _resolve_queue(proj, pr.get("body"), number, owner_repo, lines)


def sync(project=None):
    """Returns (lines, failed). Projects opted in to factory-prs get the full read; the others only
    the merged or closed decision of their own tracked PRs."""
    s = _load()
    items = dict(s["tracked"])
    if not items:
        return ["No pull requests tracked."], False
    lines, failed, updates, removed = [], False, {}, []
    eligible, minimal = {}, {}
    for tkey, entry in sorted(items.items()):
        p = entry.get("project")
        if project and p != project:
            continue
        if projects.vcs_allows(p, "factory-prs"):
            eligible[tkey] = entry
        elif registered(p):
            minimal[tkey] = entry
        else:
            lines.append(f"PR {tkey.partition('#')[2]} {tkey.partition('#')[0]}: {p or 'no project'} is not a "
                         f"registered project; it stays tracked")
    still_open = 0
    for tkey, entry in minimal.items():
        owner_repo, _, number = tkey.partition("#")
        try:
            pr = _json([f"repos/{owner_repo}/pulls/{number}"])
        except (AFError, ValueError):
            lines.append(f"PR {number} {owner_repo}: could not read it from GitHub, so it stays tracked")
            failed = True
            continue
        if not pr.get("merged") and pr.get("state") != "closed":
            still_open += 1
            _review_stale(owner_repo, number, pr, lines)
            continue
        try:
            _minimal_outcome(entry, tkey, pr, lines)
            removed.append(tkey)
        except AFError as e:
            lines.append(f"PR {number} {owner_repo}: could not record the decision: {str(e)[:150]}")
            failed = True
    if still_open:
        lines.append(f"{still_open} open pull requests stay tracked (their projects have version control "
                     f"learning below factory-prs, so only a merge or close is read)")
    if not eligible:
        if removed:
            with locked(paths.lock_file()):
                s = _load()
                for k in removed:
                    s["tracked"].pop(k, None)
                write_json(store_path(), s)
        return lines or ["No tracked pull requests for that project."], failed
    try:
        me = _gh(["user", "--jq", ".login"]).strip()
    except AFError:
        me = ""
    for tkey, entry in eligible.items():
        owner_repo, _, number = tkey.partition("#")
        api = f"repos/{owner_repo}"
        proj = entry.get("project")
        url = entry.get("url")
        try:
            pr = _json([f"{api}/pulls/{number}"])
            allc = (_comments(f"{api}/issues/{number}/comments", "created_at", "issue")
                    + _comments(f"{api}/pulls/{number}/reviews", "submitted_at", "review")
                    + _comments(f"{api}/pulls/{number}/comments", "created_at", "inline"))
        except (AFError, ValueError):
            lines.append(f"PR {number} {owner_repo}: could not read it from GitHub, so it stays tracked")
            failed = True
            continue
        who = me or (pr.get("user") or {}).get("login") or ""
        since = entry.get("since") or ""
        title = pr.get("title") or ""
        merged = bool(pr.get("merged"))
        closed = pr.get("state") == "closed"
        upd, step_failed = {}, False
        if not merged and not closed:
            _review_stale(owner_repo, number, pr, lines)

        mine = sorted(
            (c for c in allc
             if c.get("u") == who and c["t"] > since and MARKER not in (c.get("b") or "")
             and ((c.get("b") or "").strip()
                  or (c.get("k") == "review" and c.get("state") in ("APPROVED", "CHANGES_REQUESTED")))),
            key=lambda c: c["t"],
        )
        reviews = sorted((c for c in allc if c.get("k") == "review" and c.get("u") == who
                          and c.get("state") in REVIEW_STATES), key=lambda c: c["t"])
        review_state = reviews[-1]["state"] if reviews else None
        rounds = sum(1 for c in reviews if c["state"] == "CHANGES_REQUESTED")
        words = " / ".join(" ".join(c["b"].split()) for c in mine if (c.get("b") or "").strip())[:MAX_CHARS]
        decision = "merged" if merged else ("abandoned" if closed else "feedback")

        # Merge, recorded for the factory-vs-user comparison.
        if merged and registered(proj) and pr.get("merge_commit_sha"):
            try:
                factory_work.record_merge(proj, url, pr["merge_commit_sha"],
                                          head_sha=(pr.get("head") or {}).get("sha"),
                                          base=(pr.get("base") or {}).get("ref"), merged_at=pr.get("merged_at"))
            except AFError as e:
                lines.append(f"PR {number} {owner_repo}: could not record the merge: {str(e)[:150]}")
                step_failed = True

        if merged:
            _resolve_queue(proj, pr.get("body"), number, owner_repo, lines)

        # The user's own commits on top of what the factory handed back.
        if registered(proj):
            try:
                new = _user_commits(api, number, url, proj, who, entry)
                if new:
                    subjects = [(c.get("msg") or "").splitlines()[0][:120] if c.get("msg") else "" for c in new]
                    files, patch = _commit_details(api, new)
                    when = "before merging" if merged else "since the factory's last push"
                    events.add_event(
                        "user_commit",
                        f"The user added {len(new)} commits to factory PR #{number} {title} ({owner_repo}) "
                        f"{when}: " + "; ".join(subjects),
                        project=proj,
                        meta={"url": url, "repo": owner_repo, "number": int(number),
                              "shas": [c["sha"] for c in new], "subjects": subjects, "files": files,
                              "patch_excerpt": patch, "trust": "user", "source": "github"},
                    )
                    upd["reported_shas"] = (list(entry.get("reported_shas") or [])
                                            + [c["sha"] for c in new])[-MAX_REMEMBERED:]
                    lines.append(f"PR {number} {owner_repo}: {len(new)} commits from the user after the "
                                 f"factory's last push recorded")
            except (AFError, ValueError) as e:
                lines.append(f"PR {number} {owner_repo}: could not read its commits: {str(e)[:150]}")
                step_failed = True

            # CI checks on the factory's pushes.
            try:
                n, done = _check_failures(api, number, url, proj, title, owner_repo, entry, closed)
                if done:
                    upd["checked_shas"] = (list(entry.get("checked_shas") or []) + done)[-MAX_REMEMBERED:]
                if n:
                    lines.append(f"PR {number} {owner_repo}: {n} failed check results on the factory's pushes recorded")
            except (AFError, ValueError) as e:
                lines.append(f"PR {number} {owner_repo}: could not read its checks: {str(e)[:150]}")
                step_failed = True

        # Other people's and bots' comments, only when the user switched that on.
        if projects.vcs_allows(proj, "third_party"):
            try:
                n, last = _third_party(allc, who, entry.get("tp_since") or entry.get("tracked") or since,
                                       proj, url, owner_repo, number, title)
                if n:
                    upd["tp_since"] = last
                    lines.append(f"PR {number} {owner_repo}: {n} comments from other people or bots recorded")
            except AFError as e:
                lines.append(f"PR {number} {owner_repo}: could not record third-party comments: {str(e)[:150]}")
                step_failed = True

        # The user's decision and words.
        already = decision != "feedback" and entry.get("closed_recorded")
        if decision == "feedback" and not mine:
            lines.append(f"PR {number} {owner_repo}: open, nothing new from the user")
        elif not already:
            text = f"PR #{number} {title} ({owner_repo}): {decision}"
            if words:
                text += f". The user's comments: {words}"
            meta = {"url": url, "repo": owner_repo, "number": int(number), "title": title,
                    "decision": decision, "review_state": review_state, "rounds": rounds,
                    "comments": [_comment_meta(c) for c in mine if (c.get("b") or "").strip()][:MAX_COMMENTS],
                    "trust": "user"}
            events.add_event("pr_outcome", text, project=proj if registered(proj) else None, meta=meta)
            if decision == "feedback":
                upd["since"] = mine[-1]["t"]
                lines.append(f"PR {number} {owner_repo}: open, {len(mine)} new comments from the user recorded")
            else:
                lines.append(f"PR {number} {owner_repo}: {decision}, recorded with {len(mine)} comments from the user")
        if decision != "feedback":
            if step_failed:
                upd["closed_recorded"] = True  # keep it tracked and retry the failed step next sync
                failed = True
            else:
                removed.append(tkey)
        elif step_failed:
            failed = True
        if upd:
            updates[tkey] = upd
    with locked(paths.lock_file()):
        s = _load()
        for k, u in updates.items():
            if k in s["tracked"]:
                s["tracked"][k].update(u)
        for k in removed:
            s["tracked"].pop(k, None)
        write_json(store_path(), s)
    return lines, failed
