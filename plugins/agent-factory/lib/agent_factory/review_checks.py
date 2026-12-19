"""Additional merge requirements shared by the local and hosted review gates."""
from __future__ import annotations

import json

from .review_policy import path_matches
from .util import AFError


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


def _paths(gh, repo, number, pr, head):
    count = _number(pr, "changed_files")
    endpoint = f"repos/{repo}/pulls/{number}"
    pages = json.loads(gh([f"{endpoint}/files?per_page=100", "--slurp"], paginate=True))
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
        raise AFError("invalid PR files response")
    files = [row for page in pages for row in page]
    names = [_string(row, "filename") for row in files]
    distinct = len(set(names))
    if len(files) != count or distinct != count:
        raise AFError(f"expected {count} changed files, read {len(files)} ({distinct} distinct)")
    for row in files:
        if row.get("status") == "renamed" or "previous_filename" in row:
            names.append(_string(row, "previous_filename"))

    # The files endpoint takes a PR number, not a SHA. Refuse a moving target, even at the same count.
    current = json.loads(gh([endpoint]))
    if (_string(current["head"], "sha").lower() != head or current["base"]["ref"] != pr["base"]["ref"]
            or _number(current, "changed_files") != count):
        raise AFError("the PR changed while reading its files")
    return names


def _run_state(run):
    if _string(run, "status") != "completed":
        return "still running"
    conclusion = _string(run, "conclusion")
    return "failed" if conclusion == "failure" else conclusion


def _all_success(runs):
    if not runs:
        return "missing"
    for run in runs:
        state = _run_state(run)
        if state != "success":
            return state
    return "success"


def _state(check, head, read):
    if check.startswith("workflow:"):
        runs = read(f"actions/runs?head_sha={head}&event=pull_request", "workflow_runs")
        matches = [r for r in runs if _string(r, "event") == "pull_request"
                   and _string(r, "head_sha").lower() == head
                   and _string(r, "path").split("@")[0] == check[len("workflow:"):]]
        if not matches:
            return "missing"
        latest = max(matches, key=lambda r: _number(r, "id", 1))
        state = _run_state(latest)
        if state != "success":
            return state
        suite = _number(latest, "check_suite_id", 1)
        jobs = read(f"check-suites/{suite}/check-runs?filter=all", "check_runs")
        return _all_success(jobs)

    if check.startswith("status:"):
        # The combined status endpoint returns only the latest state per context.
        statuses = read(f"commits/{head}/status", "statuses")
        matches = [s for s in statuses if _string(s, "context") == check[len("status:"):]]
        if len(matches) > 1:
            raise AFError("duplicate status context")
        return _string(matches[0], "state") if matches else "missing"

    runs = read(f"commits/{head}/check-runs?filter=all", "check_runs")
    if check.startswith("app:"):
        return _all_success([r for r in runs if _string(r.get("app"), "slug") == check[len("app:"):]])
    return _all_success([r for r in runs if _string(r, "name") == check])


def block_reasons(gh, repo, number, pr, head, requirements):
    """A success can only remove its own veto. CI state and the risk tier are decided separately."""
    if not requirements:
        return []
    try:
        paths = _paths(gh, repo, number, pr, head)
    except (AFError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        return [f"could not establish changed files for required checks: {e}"]

    cache = {}

    def read(endpoint, key):
        if endpoint not in cache:
            sep = "&" if "?" in endpoint else "?"
            data = json.loads(gh([f"repos/{repo}/{endpoint}{sep}per_page=100"]))
            total = _number(data, "total_count")
            rows = data.get(key)
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows) or len(rows) != total:
                raise AFError(f"incomplete or malformed {key} response")
            if key == "check_runs" and any("head_sha" in r and _string(r, "head_sha").lower() != head for r in rows):
                raise AFError("check run for another head")
            if key == "statuses" and "sha" in data and _string(data, "sha").lower() != head:
                raise AFError("statuses for another head")
            cache[endpoint] = rows
        return cache[endpoint]

    reasons = []
    for entry in requirements:
        path = next((p for p in paths if any(path_matches(p, g) for g in entry["paths"])), None)
        if path is None:
            continue
        check = entry["check"]
        try:
            state = _state(check, head, read)
        except (AFError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
            state = f"could not verify ({e})"
        if state != "success":
            reasons.append(f"required check {check} for {path!r}: {state}")
    return reasons
