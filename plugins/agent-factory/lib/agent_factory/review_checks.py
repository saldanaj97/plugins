"""Additional workflow requirements shared by the hosted gate, local gate and merge ticket."""
from __future__ import annotations

import datetime
import json
import re
from urllib.parse import urlencode

from .review_policy import path_matches
from .util import AFError

BASE_CHANGES = {"base_ref_changed", "automatic_base_change_succeeded", "base_ref_force_pushed"}
FILE_STATES = {"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"}
READ_ERRORS = (AFError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError)


def _string(row, field):
    value = row.get(field) if isinstance(row, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise AFError(f"missing or invalid {field}")
    return value


def _number(row, field, minimum=0):
    value = row.get(field) if isinstance(row, dict) else None
    if type(value) is not int or value < minimum:
        raise AFError(f"missing or invalid {field}")
    return value


def _time(row, field):
    stamp = _string(row, field)
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", stamp):
        raise AFError(f"invalid {field} timestamp")
    return datetime.datetime.fromisoformat(stamp[:-1] + "+00:00")


def _pages(gh, endpoint):
    sep = "&" if "?" in endpoint else "?"
    pages = json.loads(gh([f"{endpoint}{sep}per_page=100", "--slurp"], paginate=True))
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
        raise AFError(f"invalid paginated response for {endpoint}")
    return [row for page in pages for row in page]


def _counted(gh, endpoint, key):
    data = json.loads(gh([f"{endpoint}&per_page=100"]))
    total = _number(data, "total_count")
    rows = data.get(key)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows) or len(rows) != total:
        raise AFError(f"incomplete or malformed {key} response")
    return rows


def _paths(gh, repo, base_sha, head):
    # The first compare page contains the file list, capped at 300 even with pagination.
    if not re.fullmatch(r"[0-9a-fA-F]{40}", head):
        raise AFError("invalid head commit")
    diff = json.loads(gh([f"repos/{repo}/compare/{base_sha}...{head}?per_page=1&page=1"]))
    if _string(diff["base_commit"], "sha").lower() != base_sha.lower():
        raise AFError("comparison returned the wrong base commit")
    if not re.fullmatch(r"[0-9a-fA-F]{40}", _string(diff["merge_base_commit"], "sha")):
        raise AFError("invalid merge base commit")
    files = diff.get("files")
    if not isinstance(files, list):
        raise AFError("missing or invalid comparison file list")
    if len(files) >= 300:
        raise AFError("too many changed files to verify")
    names = [_string(row, "filename") for row in files]
    if len(set(names)) != len(files):
        raise AFError("duplicate filename in comparison")
    for row in files:
        status = _string(row, "status")
        if status not in FILE_STATES:
            raise AFError("invalid file status in comparison")
        if status in ("renamed", "copied") or "previous_filename" in row:
            names.append(_string(row, "previous_filename"))
    return names


def _last_base_change(gh, repo, number):
    changes = {}
    for event in _pages(gh, f"repos/{repo}/issues/{number}/events"):
        if _string(event, "event") in BASE_CHANGES:
            event_id = _number(event, "id", 1)
            if event_id in changes:
                raise AFError("duplicate base-change event")
            changes[event_id] = _time(event, "created_at")
    return max(changes.values(), default=None)


def _other_pr_windows(gh, repo, number, branch):
    # The run's pull_requests field reflects today's open PRs, not those open at creation.
    query = urlencode({"state": "all", "head": f"{repo.split('/')[0]}:{branch}"})
    pulls = _pages(gh, f"repos/{repo}/pulls?{query}")
    windows = []
    seen = set()
    for pull in pulls:
        other = _number(pull, "number", 1)
        if other in seen:
            raise AFError("duplicate PR in the head branch listing")
        seen.add(other)
        if other == number:
            continue
        opened = _time(pull, "created_at")
        closed = None if pull["closed_at"] is None else _time(pull, "closed_at")
        if closed is not None and closed < opened:
            raise AFError("invalid PR lifetime on the head branch")
        windows.append((opened, closed))
    if number not in seen:
        raise AFError("head branch listing did not include this PR")
    return windows


def _run_state(run):
    if _string(run, "status") != "completed":
        return "still running"
    conclusion = _string(run, "conclusion")
    return "failed" if conclusion == "failure" else conclusion


def _state(gh, repo, pr, head, path, runs, last_change, others):
    matches = [r for r in runs if _string(r, "event") == "pull_request"
               and _string(r, "head_sha").lower() == head
               and _string(r, "head_branch") == pr["head"]["ref"]
               and _string(r["head_repository"], "full_name").lower() == repo.lower()
               and re.fullmatch(re.escape(path) + r"(?:@refs/\S+)?", _string(r, "path"))]
    if not matches:
        return "missing"
    # Select before checking provenance. Never fall back to an older, more convenient success.
    latest = max(matches, key=lambda r: _number(r, "id", 1))
    created = _time(latest, "created_at")
    if created < _time(pr, "created_at"):
        return "ran before this PR opened: push a new commit"
    if last_change is not None and created <= last_change:
        return "ran before or at the PR's last base change: push a new commit"
    if any(start <= created and (end is None or created <= end) for start, end in others):
        return "another PR from this branch was open at run creation: push a new commit with only this PR open"
    state = _run_state(latest)
    if state != "success":
        return state
    suite = _number(latest, "check_suite_id", 1)
    jobs = _counted(gh, f"repos/{repo}/check-suites/{suite}/check-runs?filter=latest", "check_runs")
    if not jobs:
        return "missing jobs"
    for job in jobs:
        if _string(job, "head_sha").lower() != head or _number(job["check_suite"], "id", 1) != suite:
            raise AFError("check run for another head or suite")
        state = _run_state(job)
        if state != "success":
            return state
    return "success"


def _matches(path, pattern):
    # Keep newline handling local: it may add a requirement, never widen low eligibility.
    return path_matches(path, pattern) or ("\n" in path and path_matches(path.replace("\n", "_"), pattern))


def block_reasons(gh, repo, number, pr, base_sha, head, requirements):
    """A success can only remove its own veto. CI state and the risk tier are decided separately."""
    if not requirements:
        return []
    try:
        paths = _paths(gh, repo, base_sha, head)
    except READ_ERRORS as e:
        return [f"could not establish changed files for required checks: {e}"]

    matched = {}
    for entry in requirements:
        path = next((p for p in paths if any(_matches(p, g) for g in entry["paths"])), None)
        if path is not None:
            matched.setdefault(entry["check"], path)
    if not matched:
        return []

    try:
        if _string(pr["head"]["repo"], "full_name").lower() != repo.lower():
            raise AFError("cannot verify workflows for a fork")
        last_change = _last_base_change(gh, repo, number)
        runs = _counted(gh, f"repos/{repo}/actions/runs?head_sha={head}&event=pull_request", "workflow_runs")
        others = _other_pr_windows(gh, repo, number, _string(pr["head"], "ref"))
    except READ_ERRORS as e:
        return [f"required check {check} for {path!r}: could not verify ({e})" for check, path in matched.items()]

    reasons = []
    for check, path in matched.items():
        try:
            state = _state(gh, repo, pr, head, check[len("workflow:"):], runs, last_change, others)
        except READ_ERRORS as e:
            state = f"could not verify ({e})"
        if state != "success":
            reasons.append(f"required check {check} for {path!r}: {state}")
    return reasons
