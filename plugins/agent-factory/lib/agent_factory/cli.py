"""agent-factory command line. Exit 0 ok, 1 error (message on stderr), 2 usage."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import datetime
from pathlib import Path

from . import brain_policy, events, lessons, paths, projects, queue_items, status, team
from .util import AFError

PROG = "agent-factory"


# ------------------------------------------------------------------ helpers

def _out(s=""):
    sys.stdout.write(s + ("\n" if s and not s.endswith("\n") else ""))


def _json(data):
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _cwd_key():
    try:
        return projects.project_key(os.getcwd())
    except OSError:
        return None


def _project_arg(given, require_registered=False):
    """--project K when given, else the cwd's project (None when there is none)."""
    if given:
        if given == paths.USER_BUCKET:
            return given
        paths.check_key(given)
        if require_registered and not projects.registered(given):
            raise AFError(f"project {given} is not registered")
        return given
    key = _cwd_key()
    if require_registered:
        if not key:
            raise AFError("not inside a git repository, so there is no project here (pass --project)")
        if not projects.registered(key):
            raise AFError(f"project {key} is not registered; run: {PROG} project init")
    return key


def _registered_cwd():
    key = _cwd_key()
    return key if key and projects.registered(key) else None


def _text_arg(value):
    if value == "-":
        return sys.stdin.read()
    return value


def _lesson_line(l):
    where = l["scope"] if l["scope"] == "user" else f"project:{l.get('project')}"
    roles = ",".join(l["roles"])
    flags = (f" loosens:{l['loosens']}" if l.get("loosens") else " safety") if l.get("safety") else ""
    return f"{l['id']}  {l['status']:<8} {where}  [{roles}]{flags}  {l['rule']}"


def _public(l):
    return {k: v for k, v in l.items()}


# ------------------------------------------------------------------ commands

def cmd_paths(a):
    d = paths.data_dir()
    key = _cwd_key()
    info = {
        "data_dir": str(d),
        "project_key": key,
        "project_dir": str(paths.project_dir(key)) if key else None,
        "registered": projects.registered(key) if key else False,
        "pointer_file": str(paths.pointer_file()),
    }
    if a.json:
        _json(info)
    else:
        for k, v in info.items():
            _out(f"{k}: {'' if v is None else v}")
    return 0


def _version(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None, None
    return r.returncode, (r.stdout or r.stderr).strip()


def cmd_doctor(a):
    bad = False
    v = sys.version_info
    ok = v >= (3, 9)
    bad |= not ok
    _out(f"{'ok  ' if ok else 'FAIL'} python {v.major}.{v.minor}.{v.micro}{'' if ok else ' (needs 3.9 or later)'}")
    rc, txt = _version(["git", "--version"])
    if rc == 0:
        _out(f"ok   git {txt.replace('git version', '').strip()}")
    else:
        bad = True
        _out("FAIL git not found")
    rc, txt = _version(["gh", "--version"])
    if rc is None:
        _out("warn gh not installed (needed for pull requests and vcs levels factory-prs and all)")
    else:
        ver = txt.splitlines()[0].replace("gh version", "").strip() if txt else ""
        arc, _ = _version(["gh", "auth", "status"])
        if arc == 0:
            _out(f"ok   gh {ver} (signed in)")
        else:
            _out(f"warn gh {ver} not signed in (run gh auth login for pull requests and vcs sync)")
    d = paths.data_dir()
    try:
        paths.ensure_layout(d)
        probe = d / "state" / f".doctor-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        _out(f"ok   data dir {d} (writable)")
    except OSError as e:
        bad = True
        _out(f"FAIL data dir {d} not writable: {e.strerror or e}")
    key = _cwd_key()
    if key and projects.registered(key):
        _out(f"ok   project {key} registered")
    elif key:
        _out(f"info project {key} not registered (run {PROG} project init, or /agent-factory:setup)")
    else:
        _out("info not inside a git repository")
    return 1 if bad else 0


def cmd_project(a):
    if a.pcmd == "init":
        tracker = None
        if a.tracker or a.linear_team or a.linear_project:
            tracker = {}
            if a.tracker:
                tracker["kind"] = a.tracker
            if a.linear_team:
                tracker["linear_team"] = a.linear_team
            if a.linear_project:
                tracker["linear_project"] = a.linear_project
        vcs = None
        if a.vcs_level or a.vcs_third_party:
            vcs = {}
            if a.vcs_level:
                vcs["level"] = a.vcs_level
            if a.vcs_third_party:
                vcs["third_party"] = a.vcs_third_party
        existed = False
        key = _cwd_key()
        if key:
            existed = projects.registered(key)
        data = projects.init_project(os.getcwd(), name=a.name, about=a.about, tracker=tracker, vcs=vcs)
        _out(f"{'updated' if existed else 'registered'} project {data['key']}")
        return 0
    if a.pcmd == "show":
        key = _project_arg(None, require_registered=True)
        data = projects.load_project(key)
        if a.json:
            _json(data)
        else:
            _print_project(data)
        return 0
    if a.pcmd == "list":
        ps = projects.list_projects()
        if a.json:
            _json(ps)
        else:
            for p in ps:
                _out(f"{p.get('key')}  {p.get('root')}  {p.get('about') or ''}".rstrip())
        return 0
    if a.pcmd == "set":
        key = _project_arg(None, require_registered=True)
        if "=" not in a.assignment:
            raise AFError("usage: project set <field>=<value>")
        field, _, value = a.assignment.partition("=")
        projects.set_field(key, field.strip(), value)
        _out(f"{key}: {field.strip()} set")
        return 0
    if a.pcmd == "remove":
        key = _project_arg(a.project) or None
        if not key:
            raise AFError("not inside a git repository, so there is no project here (pass --project)")
        removed = projects.remove_project(key, purge=a.purge)
        if a.purge:
            _out(f"removed project {key} with its lessons, queue and signals")
        else:
            _out(f"unregistered project {key}; its lessons, queue and signals are kept "
                 f"({PROG} project init brings it back, --purge deletes them)")
        for p in removed:
            _out(f"  deleted {p}")
        return 0
    return 2


def _print_project(p):
    t = p.get("tracker") or {}
    for k in ("key", "name", "root", "remote", "about", "created"):
        _out(f"{k}: {'' if p.get(k) is None else p.get(k)}")
    _out(f"tracker: {t.get('kind')}"
         + (f" (team {t.get('linear_team')})" if t.get("linear_team") else "")
         + (f" (project {t.get('linear_project')})" if t.get("linear_project") else ""))
    v = projects.vcs_settings(p)
    _out(f"vcs: {v['level']}" + (" (with third-party comments)" if v["third_party"] else ""))


def cmd_lesson(a):
    c = a.lcmd
    if c == "add":
        scope = a.scope
        project = None
        if a.project:
            project = paths.check_key(a.project)
            scope = scope or "project"
        if scope is None:
            project = _registered_cwd()
            scope = "project" if project else "user"
        elif scope == "project" and not project:
            project = _project_arg(None, require_registered=True)
        roles = lessons.norm_roles(a.roles)
        unknown = lessons.unknown_roles(roles)
        if unknown:
            sys.stderr.write(f"{PROG}: warning: unknown roles: {', '.join(unknown)}\n")
        evidence = [e.strip() for e in (a.evidence or "").split(",") if e.strip()]
        lid = lessons.add_lesson(
            a.rule, why=a.why, scope=scope, project=project if scope == "project" else None,
            roles=roles, source=a.source, status=a.status, safety=a.safety, evidence=evidence,
            loosens=a.loosens,
        )
        _out(lid)
        return 0
    if c == "list":
        project = a.project or (None if a.all_projects else _cwd_key())
        if project:
            paths.check_key(project)
        ls = lessons.list_lessons(scope=a.scope, status=a.status, role=a.role,
                                  project=project, all_projects=a.all_projects)
        if a.json:
            _json([_public(l) for l in ls])
        else:
            for l in ls:
                _out(_lesson_line(l))
        return 0
    if c == "export":
        project = a.project or _cwd_key()
        if project:
            paths.check_key(project)
        bullets = lessons.export_markdown(project)
        if a.write:
            lessons.write_export(a.write, bullets)
            n = len(bullets.splitlines()) if bullets else 0
            _out(f"wrote {n} lesson{'' if n == 1 else 's'} to {a.write}")
        elif bullets:
            _out(bullets)
        return 0
    if c == "show":
        l = lessons.get_lesson(a.id)
        if a.json:
            _json(_public(l))
        else:
            sys.stdout.write(Path(l["path"]).read_text(encoding="utf-8"))
        return 0
    if c == "set":
        if a.status is None and a.rule is None and a.why is None and a.roles is None:
            raise AFError("nothing to set (give --status, --rule, --why or --roles)")
        _, msg = lessons.set_lesson(a.id, status=a.status, rule=a.rule, why=a.why,
                                    roles=a.roles, by_user=a.by_user)
        _out(msg)
        return 0
    if c == "confirm":
        _, msg = lessons.confirm(a.id, a.evidence)
        _out(msg)
        return 0
    if c == "contradict":
        _, msg = lessons.contradict(a.id, a.evidence)
        _out(msg)
        return 0
    if c == "accept":
        _, msg = lessons.accept(a.id)
        _out(msg)
        return 0
    if c == "forget":
        lessons.forget(a.id)
        _out(f"{a.id}: retired")
        return 0
    if c == "promote":
        l = lessons.promote(a.id)
        _out(f"{l['id']}: now a user lesson ({l['status']})")
        return 0
    return 2


def cmd_context(a):
    project = a.project or _registered_cwd()
    text = lessons.context_text(a.role, project)
    if text:
        _out(text)
    return 0


def cmd_event(a):
    meta = None
    if a.meta:
        try:
            meta = json.loads(a.meta)
        except ValueError as e:
            raise AFError(f"--meta is not JSON: {e}")
    project = a.project if a.project else _registered_cwd()
    if project == paths.USER_BUCKET:
        project = None
    eid = events.add_event(a.kind, _text_arg(a.text), project=project, session_id=a.session,
                           agent_type=a.agent_type, meta=meta)
    _out(eid)
    return 0


def _bucket_list(project, all_):
    if all_:
        return events.buckets()
    if project:
        return [events.bucket_name(project)]
    key = _registered_cwd()
    return [key] if key else events.buckets()


def cmd_events(a):
    if a.ecmd == "pending":
        evs = events.pending(_bucket_list(a.project, a.all), limit=a.limit)
        if a.json:
            _json(evs)
        else:
            for e in evs:
                text = " ".join(str(e.get("text") or "").split())
                if len(text) > 300:
                    text = text[:297] + "..."
                who = f" {e['agent_type']}" if e.get("agent_type") else ""
                proj = e.get("project") or paths.USER_BUCKET
                _out(f"{e['id']}  {e.get('ts')}  {e.get('kind')}  {proj}{who}  {text}")
        return 0
    if a.ecmd == "mark-done":
        project = a.project
        if project and project != paths.USER_BUCKET:
            paths.check_key(project)
        bucket, moved, remaining = events.mark_done(a.upto, project)
        if moved:
            _out(f"{bucket}: done up to {a.upto}, {remaining} pending")
        else:
            _out(f"{bucket}: cursor is already past {a.upto}, {remaining} pending")
        return 0
    if a.ecmd == "count-pending":
        _out(str(events.count_pending(_bucket_list(a.project, False))))
        return 0
    return 2


def cmd_status(a):
    proj = _registered_cwd()
    info = status.status_info(proj)
    if a.json:
        _json(info)
    elif info["line"]:
        _out(info["line"])
    if a.mark_seen:
        status.mark_seen(proj)
    return 0


def cmd_brain(a):
    proj = _registered_cwd()
    if a.bcmd == "due":
        d = brain_policy.due(proj)
        if a.json:
            _json(d)
        else:
            _out(brain_policy.due_line(proj))
        return 0
    if a.bcmd == "setting":
        _out(brain_policy.setting())
        return 0
    return 2


def cmd_queue(a):
    project = _project_arg(a.project, require_registered=True)
    if a.qcmd == "add":
        qid = queue_items.add_item(project, a.title, kind=a.kind, body=_text_arg(a.body) if a.body else "")
        _out(qid)
        return 0
    if a.qcmd == "list":
        items = queue_items.list_items(project, include_done=a.all)
        for i in items:
            i["age"] = queue_items.age_label(i.get("created"))
        if a.json:
            _json(items)
        else:
            for i in items:
                _out(f"{i['id']}  {i.get('status'):<5} {i.get('kind'):<8} {i['age']:<4} {i.get('title')}")
        return 0
    if a.qcmd == "show":
        i = queue_items.show_item(project, a.id)
        sys.stdout.write(Path(i["path"]).read_text(encoding="utf-8"))
        return 0
    if a.qcmd == "done":
        queue_items.done_item(project, a.id)
        _out(f"{a.id}: done")
        return 0
    return 2


def cmd_prs(a):
    from . import prs
    if a.prcmd == "track":
        _out(prs.track(a.url, project=_registered_cwd()))
        return 0
    if a.prcmd == "list":
        t = prs.tracked()
        if not t:
            _out("No pull requests tracked.")
        for k, v in sorted(t.items()):
            _out(f"{v.get('url')}  {v.get('project') or ''}".rstrip())
        return 0
    if a.prcmd == "sync":
        lines, failed = prs.sync(project=a.project)
        for line in lines:
            _out(line)
        return 1 if failed else 0
    return 2


def cmd_review_ci(a):
    """`review ci`: the GitHub Actions entry point (docs/risk-review.md section 9)."""
    from . import review_ci as rci
    if a.ccmd == "prepare":
        r = rci.prepare(a.pr, a.out, fix=not a.no_fix, workspace=a.workspace)
        rci.write_outputs(a.github_output, {k: r[k] for k in ("model", "fix_allowed", "floor", "head_sha", "judge",
                                                              "allowed_tools", "prompt", "schema", "draft",
                                                              "security", "security_prompt", "security_schema")})
        _out(f"{r['repo']}#{r['number']} at {r['head_sha'][:12]}: floor {r['floor']}, model {r['model']}, "
             f"fix {'allowed' if r['fix_allowed'] else 'not allowed'}, security review "
             f"{'yes' if r['security'] else 'no'}")
        return 0
    if a.ccmd == "collect":
        text = sys.stdin.read() if a.structured == "-" else (Path(a.structured).read_text(encoding="utf-8")
                                                              if Path(a.structured).is_file() else a.structured)
        sec = None
        if a.security_wanted and a.security and Path(a.security).is_file():
            sec = Path(a.security).read_text(encoding="utf-8")
        r = rci.collect(text, a.inp, a.out, workspace=a.workspace, fix_allowed=a.fix_allowed, model=a.model,
                        run_id=a.run_id, security=sec, security_wanted=a.security_wanted)
        _out(f"collected: judge tier {r['tier']}, {r['findings']} finding(s) (worst {r['max_severity']}), "
             f"review {'complete' if r['complete'] else 'partial'}, fix patch {'yes' if r['patch'] else 'no'}"
             + (f"; security review: {len(r['security']['findings'])} finding(s)" if r["security"]["ran"]
                else f"; security review: {r['security']['error']}" if r["security"]["wanted"] else ""))
        return 0
    if a.ccmd == "gate":
        repo = a.repo
        number, why = (a.pr, None) if a.pr else rci.pr_from_event(a.event, repo)
        if not number:
            _out(f"nothing to gate: {why}")
            rci.write_outputs(a.github_output, {"action": "none"})
            return 0
        r = rci.gate(repo, number, a.review_workflow, mode=a.mode, exclude=a.exclude or (),
                     not_validation=a.not_validation or (), ci_checks=a.ci_check or (),
                     wait_reason=a.wait_reason,
                     cleared_at=a.tripwire_cleared_at, merge_method=a.merge_method, allow_fix=not a.no_fix,
                     fix_note=a.fix_note, dry_run=a.dry_run, workdir=a.workdir, artifact=a.artifact,
                     record_only=a.record_only)
        rci.write_outputs(a.github_output, {"action": r["action"], "pr": r["number"], "head_sha": r.get("head_sha"),
                                            "branch": r.get("branch"), "patch": r.get("patch"),
                                            "fix_summary": r.get("fix_summary"), "merge_method": r["merge_method"],
                                            "tier": r.get("tier"), "verdict": r.get("verdict")})
        if a.json:
            _json(r)
        else:
            if r.get("skipped"):
                _out(f"{repo}#{number}: skipped: {r['skipped']}")
            else:
                _out(f"{repo}#{number} at {r['head_sha'][:12]}: action {r['action']}"
                     + (f", risk {r['tier']} (floor {r['floor']}, judge said {r['claimed_tier']}), CI {r['ci']}, "
                        f"{r['verdict']}" if r.get("tier") else ""))
                for e in r.get("escalations") or []:
                    _out("raised: " + e)
                for x in r["reasons"]:
                    _out("- " + x)
                for w in r["writes"]:
                    _out(w)
                if a.dry_run and r.get("comment"):
                    _out("dry run: nothing written. The comment would be:\n\n" + r["comment"])
        return 0
    if a.ccmd == "fix-skipped":
        _out(rci.record_fix_skip(a.repo, a.pr, a.head, a.reason, dry_run=a.dry_run))
        return 0
    if a.ccmd == "apply-fix":
        r = rci.apply_fix(a.clone, a.patch, a.head, a.summary, a.run_url)
        _out(f"fix committed: {r['commit']} ({r['files']} file(s))")
        rci.write_outputs(a.github_output, {"commit": r["commit"]})
        return 0
    if a.ccmd == "unmark":
        _out(rci.unmark(a.repo, a.pr))
        return 0
    if a.ccmd == "mark-merged":
        for line in rci.mark_merged(a.repo, a.pr, merge_sha=a.merge_sha, dry_run=a.dry_run):
            _out(line)
        return 0
    if a.ccmd == "post-merge":
        r = rci.post_merge(a.repo, a.sha, hub=a.hub, decisions_db=a.decisions_db, dry_run=a.dry_run,
                           linear_key=os.environ.get("LINEAR_API_KEY") or None,
                           notion_token=os.environ.get("NOTION_TOKEN") or None)
        if a.json:
            _json(r)
        else:
            if r.get("skipped"):
                _out(f"skipped: {r['skipped']}")
            for line in r["lines"]:
                _out(line)
            for line in r["failed"]:
                _out("FAILED " + line)
        return 1 if r["failed"] else 0
    return 2


def cmd_review(a):
    from . import review
    if a.rcmd == "ci":
        return cmd_review_ci(a)
    if a.rcmd == "floor":
        sources = [bool(a.diff), bool(a.base), bool(a.pr), bool(a.paths)]
        if sum(sources) != 1:
            raise AFError("give exactly one of --diff, --base, --pr or --paths")
        info, planned, text = None, None, None
        if a.paths:
            planned = review.read_planned(a.paths)
            pol_text, where = review.local_policy(a.policy_ref)
        elif a.diff:
            text = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text(encoding="utf-8")
            pol_text, where = None, None
        elif a.base:
            text, pol_text, where = review.local_source(a.base, a.head)
        else:
            text, pol_text, where, info = review.pr_source(a.pr)
        if a.no_repo_policy:
            pol_text, where = None, None
        elif a.repo_policy:
            pol_text, where = Path(a.repo_policy).read_text(encoding="utf-8"), a.repo_policy
        r = review.floor_report(text, pol_text, where, planned=planned)
        if info:
            r["pr"] = info
        if a.json:
            _json(r)
        else:
            _out(review.format_floor(r))
        return 0
    if a.rcmd == "record":
        r = review.record(review.load_packet(a.packet), a.pr, dry_run=a.dry_run)
        if a.json:
            _json(r)
        else:
            _out(review.format_record(r))
        return 0
    if a.rcmd == "queue":
        q = review.queue()
        if a.json:
            _json(q)
        else:
            _out(review.format_queue(q))
        return 0
    if a.rcmd == "backtest":
        from . import review_backtest as rb
        b = rb.backtest(limit=a.limit, refresh=a.refresh, offline=a.offline)
        if a.json:
            _json(b)
        else:
            _out(rb.format_backtest(b))
        return 0
    from . import review_calibrate as rc
    if a.rcmd == "sync":
        r = rc.sync(repo=a.repo)
        if a.json:
            _json(r)
        else:
            for line in r["lines"]:
                _out(line)
        return 1 if r["failed"] else 0
    if a.rcmd == "calibrate":
        c = rc.calibrate(days=a.days)
        if a.json:
            _json(c)
        else:
            _out(rc.format_calibrate(c))
        return 0
    if a.rcmd == "audit":
        if not a.pr:
            if a.packet or a.tier or a.max_finding:
                raise AFError("give --pr with the audit result")
            items = rc.audit_list()
            if a.json:
                _json(items)
            elif not items:
                _out("No pull requests sampled for audit.")
            else:
                for i in items:
                    res = i["result"]
                    _out(f"{i['status']:<8} {i['url'] or i['repo'] + '#' + str(i['number'])}"
                         + (f"  auditor's tier {res['tier']}, highest finding {res['max_finding']} ({res['by']})"
                            if res else ""))
            return 0
        packet = review.load_packet(a.packet) if a.packet else None
        if packet is not None and (a.tier or a.max_finding):
            raise AFError("give --packet or --tier with --max-finding, not both")
        r = rc.audit_record(a.pr, packet=packet, tier=a.tier, max_finding=a.max_finding, by=a.by, note=a.note)
        if a.json:
            _json(r)
        else:
            res = r["result"]
            _out(f"{r['repo']}#{r['number']}: audit recorded: auditor's tier {res['tier']}, highest finding "
                 f"{res['max_finding']} ({res['by']})" + ("; a high finding: tighten" if res["high_finding"] else ""))
            for w in r["warnings"]:
                _out("warning: " + w)
        return 0
    if a.rcmd == "gate":
        from . import review_gate
        r = review_gate.gate(a.pr)
        if a.json:
            _json(r)
        else:
            _out(review_gate.format_gate(r))
        return 0 if r["allowed"] else 1
    if a.rcmd == "relax":
        r = rc.relax(a.scope, a.rule, why=a.why)
        if a.json:
            _json(r)
        else:
            _out(f"proposed lesson {r['lesson']}: relaxation for {r['scope']} ({r['prs']} classified PRs, "
                 f"{r['merges_tracked']} merges tracked). It waits for the user: agent-factory lesson accept "
                 f"{r['lesson']}")
        return 0
    return 2


def cmd_vcs(a):
    from . import factory_work, vcs
    if a.vcmd == "sync":
        if a.all:
            keys = [p.get("key") for p in projects.list_projects() if p.get("key")]
        else:
            keys = [_project_arg(a.project, require_registered=True)]
        lines, failed = vcs.sync(keys, fetch=a.fetch)
        for line in lines:
            _out(line)
        return 1 if failed else 0
    if a.vcmd == "handback":
        key = _project_arg(a.project, require_registered=True)
        branch = a.branch
        if not branch:
            r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL)
            branch = r.stdout.strip() if r.returncode == 0 else ""
            if not branch or branch == "HEAD":
                raise AFError("pass --branch: the current folder is not on a branch")
        sha = a.sha
        if not sha:
            r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", branch + "^{commit}"],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL)
            sha = r.stdout.strip()
            if r.returncode != 0 or not sha:
                raise AFError(f"no commit for branch {branch} here; pass --sha")
        h = factory_work.record_handback(key, branch, sha, pr=a.pr, role=a.role)
        _out(f"handback recorded: {h['branch']} at {h['sha'][:12]}")
        return 0
    if a.vcmd == "show":
        key = _project_arg(a.project, require_registered=True)
        v = projects.vcs_settings(key)
        info = {"project": key, **v,
                "handbacks": len(factory_work.handbacks(key)), "merges": len(factory_work.merges(key))}
        if a.json:
            _json(info)
        else:
            for k, val in info.items():
                _out(f"{k}: {val}")
        return 0
    return 2


def cmd_worktrees(a):
    from . import worktrees
    rows, notes = worktrees.clean(os.getcwd(), dry_run=a.dry_run)
    if a.json:
        _json({"worktrees": rows, "notes": notes})
        return 0
    if not rows:
        _out("No implementer worktrees under .claude/worktrees.")
    for r in rows:
        _out(f"{r['action']:<12} {r['path']}  ({r['branch'] or 'detached'}): {r['reason']}")
    for n in notes:
        _out(f"note: {n}")
    return 0


def cmd_team(a):
    if a.once or not sys.stdout.isatty():
        _out(team.once())
        return 0
    return team.watch()


def cmd_export(a):
    d = paths.data_dir()
    if not d.is_dir():
        raise AFError(f"no data at {d}")
    if a.out:
        out = Path(os.path.abspath(os.path.expanduser(a.out)))
    else:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        out = Path(os.getcwd()) / f"agent-factory-export-{stamp}"
    try:
        out.relative_to(d)
        raise AFError("the export folder can't be inside the data dir")
    except ValueError:
        pass
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise AFError(f"{out} exists and is not empty")
    shutil.copytree(str(d), str(out), dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".lock", "*.tmp"))
    _out(str(out))
    return 0


def cmd_import_legacy(a, argv):
    try:
        from . import legacy
    except ImportError as e:
        raise AFError(f"import-legacy is not available in this install ({e})")
    rc = legacy.main(argv)
    return 0 if rc is None else int(rc)


# ------------------------------------------------------------------ parser

def build_parser():
    p = argparse.ArgumentParser(prog=PROG, description="The agent-factory data store: lessons, signals, projects, queue.")
    sub = p.add_subparsers(dest="cmd", metavar="<command>")
    sub.required = True

    sp = sub.add_parser("paths", help="data dir, project key, project dir")
    sp.add_argument("--json", action="store_true")

    sub.add_parser("doctor", help="check python, git, gh and the data dir")

    pp = sub.add_parser("project", help="register and describe the cwd's project")
    ps = pp.add_subparsers(dest="pcmd", metavar="<init|show|list|set|remove>")
    ps.required = True
    x = ps.add_parser("init", help="register the cwd's project (updates it when registered)")
    x.add_argument("--name")
    x.add_argument("--about")
    x.add_argument("--tracker", choices=projects.TRACKERS)
    x.add_argument("--linear-team")
    x.add_argument("--linear-project")
    x.add_argument("--vcs-level", choices=projects.VCS_LEVELS,
                   help="how much version control history the factory may learn from (default off)")
    x.add_argument("--vcs-third-party", choices=("yes", "no"),
                   help="also learn from other people's and bots' comments, as evidence only")
    x = ps.add_parser("show")
    x.add_argument("--json", action="store_true")
    x = ps.add_parser("list")
    x.add_argument("--json", action="store_true")
    x = ps.add_parser("set", help="project set <field>=<value>; fields: " + ", ".join(projects.FIELDS))
    x.add_argument("assignment", metavar="<field>=<value>")
    x = ps.add_parser("remove", help="unregister the cwd's project; --purge also deletes its lessons, queue and signals")
    x.add_argument("--project", help="a project key instead of the cwd's project")
    x.add_argument("--purge", action="store_true")

    lp = sub.add_parser("lesson", help="add, list and change lessons")
    ls = lp.add_subparsers(dest="lcmd", metavar="<add|list|show|export|set|confirm|contradict|accept|forget|promote>")
    ls.required = True
    x = ls.add_parser("add", help="add a lesson; prints its id")
    x.add_argument("--rule", required=True)
    x.add_argument("--why")
    x.add_argument("--scope", choices=lessons.SCOPES)
    x.add_argument("--roles", default="all", help="all, or a comma list of roles")
    x.add_argument("--source", choices=lessons.SOURCES, default="stated")
    x.add_argument("--loosens", choices=list(lessons.HARD_LIMITS),
                   help="the hard limit the rule loosens; the lesson waits for the user as proposed. "
                        + "; ".join(f"{k}: {v}" for k, v in lessons.HARD_LIMITS.items()))
    x.add_argument("--safety", action="store_true", help="older form of --loosens with no limit named; prefer --loosens")
    x.add_argument("--evidence", help="comma list of event ids")
    x.add_argument("--status", choices=lessons.STATUSES)
    x.add_argument("--project")
    x = ls.add_parser("list")
    x.add_argument("--scope", choices=lessons.SCOPES)
    x.add_argument("--status", choices=lessons.STATUSES)
    x.add_argument("--role")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--project")
    g.add_argument("--all-projects", action="store_true")
    x.add_argument("--json", action="store_true")
    x = ls.add_parser("show")
    x.add_argument("id")
    x.add_argument("--json", action="store_true")
    x = ls.add_parser("export", help="print active lessons as Markdown bullets for an AGENTS.md Standing rules section")
    x.add_argument("--project", help="a project key instead of the cwd's project")
    x.add_argument("--write", metavar="PATH", help="put the bullets between the agent-factory markers in this file")
    x = ls.add_parser("set")
    x.add_argument("id")
    x.add_argument("--status", choices=lessons.STATUSES)
    x.add_argument("--rule")
    x.add_argument("--why")
    x.add_argument("--roles")
    x.add_argument("--by-user", action="store_true", help="only on the user's explicit words, from the main session")
    for name in ("confirm", "contradict"):
        x = ls.add_parser(name)
        x.add_argument("id")
        x.add_argument("--evidence")
    for name in ("accept", "forget", "promote"):
        x = ls.add_parser(name)
        x.add_argument("id")

    x = sub.add_parser("context", help="the learned-preferences text for a role")
    x.add_argument("--role", required=True)
    x.add_argument("--project")

    x = sub.add_parser("event", help="record a signal")
    es = x.add_subparsers(dest="evcmd", metavar="<add>")
    es.required = True
    x = es.add_parser("add")
    x.add_argument("--kind", required=True, choices=events.ADDABLE_KINDS)
    x.add_argument("--text", required=True, help="the text, or - to read stdin")
    x.add_argument("--meta")
    x.add_argument("--agent-type")
    x.add_argument("--session")
    x.add_argument("--project")

    ep = sub.add_parser("events", help="signals the brain hasn't processed")
    es = ep.add_subparsers(dest="ecmd", metavar="<pending|mark-done|count-pending>")
    es.required = True
    x = es.add_parser("pending")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--project")
    g.add_argument("--all", action="store_true")
    x.add_argument("--limit", type=int)
    x.add_argument("--json", action="store_true")
    x = es.add_parser("mark-done")
    x.add_argument("--upto", required=True)
    x.add_argument("--project")
    x = es.add_parser("count-pending")
    x.add_argument("--project")

    x = sub.add_parser("status", help="one line of what is new; empty when nothing is")
    x.add_argument("--json", action="store_true")
    x.add_argument("--mark-seen", action="store_true")

    bp = sub.add_parser("brain", help="whether the brain should run now, under the brain_runs option")
    bs = bp.add_subparsers(dest="bcmd", metavar="<due|setting>")
    bs.required = True
    x = bs.add_parser("due", help="'due: ...' or 'not due: ...' for the cwd's project, with the reason")
    x.add_argument("--json", action="store_true")
    bs.add_parser("setting", help="the brain_runs setting in force: " + ", ".join(brain_policy.SETTINGS))

    qp = sub.add_parser("queue", help="items for the user's review")
    qs = qp.add_subparsers(dest="qcmd", metavar="<add|list|show|done>")
    qs.required = True
    x = qs.add_parser("add")
    x.add_argument("--title", required=True)
    x.add_argument("--kind", choices=queue_items.KINDS, default="note")
    x.add_argument("--body", help="the body, or - to read stdin")
    x.add_argument("--project")
    x = qs.add_parser("list")
    x.add_argument("--json", action="store_true")
    x.add_argument("--all", action="store_true", help="include done items")
    x.add_argument("--project")
    for name in ("show", "done"):
        x = qs.add_parser(name)
        x.add_argument("id")
        x.add_argument("--project")

    pr = sub.add_parser("prs", help="track the factory's pull requests (gh api only)")
    prs_ = pr.add_subparsers(dest="prcmd", metavar="<track|list|sync>")
    prs_.required = True
    x = prs_.add_parser("track")
    x.add_argument("url")
    prs_.add_parser("list")
    x = prs_.add_parser("sync", help="record merges, closes and the user's new comments as pr_outcome events "
                                    "(below vcs.level factory-prs only the merge or close), and mark the "
                                    "queue items a merged PR resolves as done; mark an open PR's review packet stale "
                                    "when its head moved")
    x.add_argument("--project", help="only this project's pull requests")

    rv = sub.add_parser("review", help="risk-adaptive review (docs/risk-review.md)")
    rvs = rv.add_subparsers(dest="rcmd", metavar="<floor|record|queue|backtest|sync|calibrate|audit|gate|relax|ci>")
    rvs.required = True
    x = rvs.add_parser("floor", help="the lowest risk tier a change can get under the global and repo policy")
    x.add_argument("--diff", help="a unified diff file, or - for stdin")
    x.add_argument("--base", help="diff base...head in this repository; the repo policy is read from base")
    x.add_argument("--head", default="HEAD")
    x.add_argument("--pr", help="a GitHub pull request URL; the repo policy is read from its base branch")
    x.add_argument("--paths", help="planned paths, one per line (a file, or - for stdin): the preliminary floor "
                                   "before a diff exists, from path globs only")
    x.add_argument("--policy-ref", default="HEAD",
                   help="with --paths, read the repo policy at this ref of the current repository (default HEAD)")
    x.add_argument("--repo-policy", help="use this repo policy file instead of the repository's")
    x.add_argument("--no-repo-policy", action="store_true", help="apply the global policy only")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("record", help="validate a review packet, raise its tier to the floor and the rules, store "
                                      "it per head sha, and set the PR's risk:<tier> label and review comment")
    x.add_argument("--packet", required=True, help="the packet JSON file, or - for stdin")
    x.add_argument("--pr", required=True, help="the GitHub pull request URL the packet classifies")
    x.add_argument("--dry-run", action="store_true", help="print the result and the comment; store and post nothing (and never show the audit pick)")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("queue", help="open pull requests in registered repos by risk tier (critical first), then "
                                     "project, oldest first; marks each classified, stale or unclassified")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("backtest", help="floor the last closed pull requests of every registered repo (read-only), "
                                        "cache them, and compare against labels in <data>/backtest/labels.json")
    x.add_argument("--limit", type=int, default=30, help="closed pull requests per repo (default 30)")
    x.add_argument("--refresh", action="store_true", help="fetch cached pull requests again")
    x.add_argument("--offline", action="store_true", help="re-floor the cached set; no GitHub calls")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("sync", help="read each classified PR not yet merged once (read-only GitHub): record a person's change of "
                                    "its risk label as an override and its merge or close; then find reverts and "
                                    "quick fixes of merged ones in the local clone (vcs.level local or higher)")
    x.add_argument("--repo", help="only this owner/name")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("calibrate", help="the weekly calibration report from the stored classifications: overrides, "
                                         "escaped defects on low-tier merges, audits, experimental low candidates, "
                                         "queue latency by tier, and the breakdown by project and risk "
                                         "category (reads only; run review sync first)")
    x.add_argument("--days", type=int, default=7, help="the recent window for new classifications (default 7)")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("audit", help="list the low-tier PRs sampled for the random audit, or with --pr record one's "
                                     "result from a fresh worker-risk packet or --tier and --max-finding")
    x.add_argument("--pr", help="the sampled pull request URL")
    x.add_argument("--packet", help="a fresh worker-risk packet for it (file, or - for stdin)")
    x.add_argument("--tier", choices=("low", "medium", "high", "critical"), help="the auditor's tier")
    x.add_argument("--max-finding", choices=("none", "low", "medium", "high", "critical"),
                   help="the most severe finding")
    x.add_argument("--by", choices=("worker-risk", "worker-reviewer", "user"), help="who audited (default: "
                                                                                    "worker-risk with --packet, else user)")
    x.add_argument("--note", help="one line about the result")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("gate", help="whether lead-eng may merge its own pull request without asking (fetches the "
                                    "project's clone and refreshes the repository's merge and revert records first, "
                                    "then reads GitHub; never writes to it); when it may, writes a 15-minute merge ticket the guard checks and "
                                    "prints the merge command. Exit 1 when the user merges")
    x.add_argument("pr", help="the pull request URL")
    x.add_argument("--json", action="store_true")
    x = rvs.add_parser("relax", help="file a policy relaxation as a proposed lesson that loosens skip-review; refused "
                                     "without the evidence docs/risk-review.md section 8 asks for")
    x.add_argument("--scope", required=True, help="a tier (low or medium), an experimental class (bug_fix, "
                                                  "dependency_update, refactor, cosmetic_ui, ui_behavior), or a "
                                                  "repo-only category id")
    x.add_argument("--rule", required=True, help="the relaxation, one line")
    x.add_argument("--why", help="the reason")
    x.add_argument("--json", action="store_true")

    x = rvs.add_parser("ci", help="the GitHub Actions entry point: prepare and collect (untrusted pull_request job), "
                                  "gate, fix-skipped, apply-fix, mark-merged and post-merge (trusted jobs from the "
                                  "default branch). See docs/risk-review.md section 9")
    cis = x.add_subparsers(dest="ccmd", metavar="<prepare|collect|gate|fix-skipped|apply-fix|mark-merged|unmark|post-merge>")
    cis.required = True
    y = cis.add_parser("prepare", help="read the PR and its floor; write the review's inputs, prompt and schema")
    y.add_argument("--pr", required=True)
    y.add_argument("--out", required=True, help="folder for pr.json, pr.diff, floor.json, prompt.md, schema.json")
    y.add_argument("--workspace", help="the PR checkout: the inputs folder is added to its .git/info/exclude")
    y.add_argument("--no-fix", action="store_true", help="the review may not edit files")
    y.add_argument("--github-output", help="append outputs to this file ($GITHUB_OUTPUT)")
    y = cis.add_parser("collect", help="check Claude's structured output and write the review artifact")
    y.add_argument("--in", dest="inp", required=True, help="the prepare folder")
    y.add_argument("--out", required=True, help="the artifact folder")
    y.add_argument("--structured", required=True, help="the structured output: a file, - for stdin, or the JSON")
    y.add_argument("--workspace", default=".", help="the PR checkout (for the fix patch)")
    y.add_argument("--fix-allowed", action="store_true")
    y.add_argument("--model")
    y.add_argument("--run-id")
    y.add_argument("--security", help="the security review's structured output (a file)")
    y.add_argument("--security-wanted", action="store_true", help="prepare said this floor needs a security review")
    y = cis.add_parser("gate", help="record the review of the PR's head (comment, label, inline findings) and "
                                    "decide: fix, merge or wait; prints action=<fix|merge|none>")
    y.add_argument("--repo", required=True, help="owner/name")
    g = y.add_mutually_exclusive_group(required=True)
    g.add_argument("--pr", type=int)
    g.add_argument("--event", help="$GITHUB_EVENT_PATH of a workflow_run or workflow_dispatch run")
    y.add_argument("--review-workflow", required=True, help="the caller workflow path of the review, e.g. "
                                                            ".github/workflows/risk-review.yml")
    y.add_argument("--exclude", action="append", help="another workflow path whose checks don't count as CI")
    y.add_argument("--not-validation", action="append", help="a check name, or app:<slug>, that must not fail but "
                                                              "doesn't make CI green (a secret scanner)")
    y.add_argument("--ci-check", action="append", help="a check that validates behavior (name, app:<slug>, "
                                                        "workflow:<path> or status:<context>); when given, only "
                                                        "these make CI green")
    y.add_argument("--wait-reason", help="one more reason to wait, such as a failed merge")
    y.add_argument("--mode", help="AF_AUTO_MERGE: off, dry-run (default) or low. Legacy medium allows only low.")
    y.add_argument("--tripwire-cleared-at", help="AF_TRIPWIRE_CLEARED_AT: reverts before it don't count")
    y.add_argument("--merge-method", default="squash", choices=("squash", "merge", "rebase"))
    y.add_argument("--no-fix", action="store_true", help="record without pushing a fix")
    y.add_argument("--fix-note", help="why the fix was not applied (recorded so later runs don't retry)")
    y.add_argument("--record-only", action="store_true", help="record and gate, but never answer merge")
    y.add_argument("--artifact", help="a folder already holding the review artifact (local dry runs)")
    y.add_argument("--workdir")
    y.add_argument("--dry-run", action="store_true", help="read only: print the comment, write nothing")
    y.add_argument("--github-output")
    y.add_argument("--json", action="store_true")
    y = cis.add_parser("fix-skipped", help="record on the review comment that a head's fix patch did not apply")
    y.add_argument("--repo", required=True)
    y.add_argument("--pr", type=int, required=True)
    y.add_argument("--head", required=True)
    y.add_argument("--reason", required=True)
    y.add_argument("--dry-run", action="store_true")
    y = cis.add_parser("apply-fix", help="check and commit a fix patch in a fresh clone at the reviewed head (no push)")
    y.add_argument("--clone", required=True)
    y.add_argument("--patch", required=True)
    y.add_argument("--head", required=True)
    y.add_argument("--summary", default="")
    y.add_argument("--run-url")
    y.add_argument("--github-output")
    y = cis.add_parser("mark-merged", help="label a PR the pipeline merged af:auto-merged and update its comment")
    y.add_argument("--repo", required=True)
    y.add_argument("--pr", type=int, required=True)
    y.add_argument("--merge-sha")
    y.add_argument("--dry-run", action="store_true")
    y = cis.add_parser("unmark", help="take af:auto-merged off a PR whose CI merge failed")
    y.add_argument("--repo", required=True)
    y.add_argument("--pr", type=int, required=True)
    y = cis.add_parser("post-merge", help="for a push to the default branch: the Linear recap, the Notion Shipped "
                                          "line and Decisions rows (LINEAR_API_KEY, NOTION_TOKEN from the env)")
    y.add_argument("--repo", required=True)
    y.add_argument("--sha", required=True)
    y.add_argument("--hub", help="the Notion project hub page id")
    y.add_argument("--decisions-db", help="the Notion Project Decisions database id")
    y.add_argument("--dry-run", action="store_true")
    y.add_argument("--json", action="store_true")

    vp = sub.add_parser("vcs", help="learn from version control history (opt-in per project: vcs.level)")
    vs = vp.add_subparsers(dest="vcmd", metavar="<sync|handback|show>")
    vs.required = True
    x = vs.add_parser("sync", help="record what is new in the project's history as signals")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--project")
    g.add_argument("--all", action="store_true", help="every registered project")
    x.add_argument("--fetch", action="store_true", help="git fetch first, so remote branches are current")
    x = vs.add_parser("handback", help="record that the factory handed back a branch at its current commit")
    x.add_argument("--branch", help="default: the current branch")
    x.add_argument("--sha", help="default: the branch's head")
    x.add_argument("--pr", help="the pull request URL, when there is one")
    x.add_argument("--role", help="the role handing back, such as lead-eng")
    x.add_argument("--project")
    x = vs.add_parser("show", help="the project's vcs settings and what the factory has recorded")
    x.add_argument("--project")
    x.add_argument("--json", action="store_true")

    wp = sub.add_parser("worktrees", help="remove finished implementer worktrees")
    ws = wp.add_subparsers(dest="wcmd", metavar="<clean>")
    ws.required = True
    x = ws.add_parser("clean", help="remove clean, unlocked worktrees under .claude/worktrees whose work is merged")
    x.add_argument("--dry-run", action="store_true")
    x.add_argument("--json", action="store_true")

    x = sub.add_parser("team", help="every running chief and its roles, live (1-9 fold a chief, q quits)")
    x.add_argument("--once", action="store_true", help="print the view once and exit")

    x = sub.add_parser("export", help="copy the data dir")
    x.add_argument("--out")

    sub.add_parser("import-legacy", help="import a legacy factory (import-legacy <dir> [--project K] [--dry-run])",
                   add_help=False)
    return p


HANDLERS = {
    "paths": cmd_paths, "doctor": cmd_doctor, "project": cmd_project, "lesson": cmd_lesson,
    "context": cmd_context, "event": cmd_event, "events": cmd_events, "status": cmd_status, "brain": cmd_brain,
    "queue": cmd_queue, "prs": cmd_prs, "review": cmd_review, "vcs": cmd_vcs, "worktrees": cmd_worktrees, "team": cmd_team,
    "export": cmd_export,
}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv and argv[0] == "import-legacy":
            return cmd_import_legacy(None, argv[1:])
        args = build_parser().parse_args(argv)
        return HANDLERS[args.cmd](args)
    except AFError as e:
        sys.stderr.write(f"{PROG}: {e}\n")
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except OSError as e:
        sys.stderr.write(f"{PROG}: {e}\n")
        return 1
