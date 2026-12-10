#!/usr/bin/env bash
# mini-runner.sh: ephemeral GitHub Actions runners for private repositories on the Mac Mini, so their CI uses
# no GitHub-hosted minutes (docs/risk-review.md section 9; Linear DEV-252).
#
# Each job runs in a fresh Linux VM (Apple's `container`), registered for that one job with a just-in-time
# config from the GitHub API, and removed when the job ends: nothing a job leaves behind reaches the next,
# and a job never sees this Mac's files, keychain or GitHub login.
#
#   mini-runner.sh build                 build the runner image af-runner:<runner version>
#   mini-runner.sh run OWNER/REPO        loop: register one ephemeral runner, run one job in a new VM, repeat;
#                                        halts and notifies after 5 runners in a row exit without a job
#   mini-runner.sh check OWNER/REPO      report, with a notification, when GitHub is about to stop serving the
#                                        pinned runner version or a newer release has been out over 14 days
#   mini-runner.sh install OWNER/REPO    copy this folder to ~/.local/share/af-runner, keep `run` going with a
#                                        launchd agent, and run `check` weekly (logs in ~/Library/Logs/af-runner/)
#   mini-runner.sh uninstall OWNER/REPO  stop and remove both launchd agents
#   mini-runner.sh status                agents, halted runners, running runner VMs, and the image
#
# The runner version is pinned in two places: RUNNER_VERSION below and the ARG in the Dockerfile. To bump it,
# change both, then run `mini-runner.sh install OWNER/REPO` again (docs/risk-review.md section 9).
#
# Needs, on the Mini: Apple's `container`, and `gh` logged in with admin access to the repository (it creates
# the just-in-time configs; the token itself never enters the VM). Runners get the labels self-hosted, Linux,
# ARM64 and mini, so a caller workflow selects them with runs_on '["self-hosted", "mini"]'. The config reaches
# the VM on stdin, never in an argument, the environment or the container's stored config.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
HERE="$(cd "$(dirname "$0")" && pwd)"
RUNNER_VERSION="${AF_RUNNER_VERSION:-2.339.0}"
IMAGE="af-runner:${RUNNER_VERSION}"
MEMORY="${AF_RUNNER_MEMORY:-4g}"
CPUS="${AF_RUNNER_CPUS:-4}"
INSTALL_DIR="$HOME/.local/share/af-runner"
LOGS="$HOME/Library/Logs/af-runner"
AGENT_PREFIX="dev.agent-factory.runner"
FAST_SECS="${AF_RUNNER_FAST_SECS:-120}"   # a runner that exits sooner than this without a job is a fast exit
MAX_FAST="${AF_RUNNER_MAX_FAST:-5}"       # fast exits in a row before `run` halts
HALT_SECS="${AF_RUNNER_HALT_SECS:-3600}"  # while halted, retry after 5 min, 15 min, then this often
RENOTIFY_SECS=86400                       # while halted, the notification repeats at most daily
DEPRECATION_DAYS=30                       # `check` alerts when GitHub's cut-off for the pinned version is nearer
RELEASE_DAYS=14                           # `check` alerts when a newer release has been out longer than this

die() { echo "mini-runner.sh: $*" >&2; exit 1; }
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
check_repo() { [[ "${1:-}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "give OWNER/REPO"; }
slug() { printf '%s' "$1" | tr '/' '-' | tr '[:upper:]' '[:lower:]'; }
ensure_system() { container system status >/dev/null 2>&1 || container system start; }

# A macOS notification, sent the way the Rex and background-session watchers send theirs (osascript, listed
# as Script Editor in System Settings > Notifications). Best effort: a failure is logged, never fatal.
notify() {
  osascript -e 'on run argv' \
    -e 'display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)' \
    -e 'end run' "$1" "$2" "$3" >/dev/null 2>&1 || log "notification failed: $1"
}

cmd_build() {
  ensure_system
  container build --platform linux/arm64 --build-arg "RUNNER_VERSION=$RUNNER_VERSION" \
    --tag "$IMAGE" --file "$HERE/Dockerfile" "$HERE"
}

cmd_run() {
  local repo="$1" fails=0 fast=0 halted=0 notified=0 pause=0 name jit rc out started cause halt_file
  check_repo "$repo"
  halt_file="${LOGS:?}/$(slug "$repo").halted"
  mkdir -p "$LOGS"
  rm -f -- "$halt_file"
  ensure_system
  container image inspect "$IMAGE" >/dev/null 2>&1 || cmd_build
  out="$(mktemp "${TMPDIR:-/tmp}/af-runner.XXXXXX")"
  # shellcheck disable=SC2064  # expanded now on purpose: $out is local and gone by the time the trap runs
  trap "rm -f -- '$out'" EXIT
  while :; do
    name="mini-$(slug "$repo")-$(date +%s)"
    if ! jit="$(gh api -X POST "repos/$repo/actions/runners/generate-jitconfig" \
          -f name="$name" -F runner_group_id=1 -f work_folder=_work \
          -f 'labels[]=self-hosted' -f 'labels[]=Linux' -f 'labels[]=ARM64' -f 'labels[]=mini' \
          --jq .encoded_jit_config 2>/dev/null)" || [[ -z "$jit" ]]; then
      fails=$((fails + 1))
      log "could not register a runner for $repo (attempt $fails); retrying"
      sleep $(( fails < 10 ? 30 * fails : 300 ))
      continue
    fi
    fails=0
    log "$name: waiting for a job"
    started="$(date +%s)"
    # The runner's output still goes to the log, and also to $out, which is read below.
    set +e
    # shellcheck disable=SC2016  # $JIT expands inside the VM
    printf '%s\n' "$jit" | container run --rm -i --name "$name" --memory "$MEMORY" --cpus "$CPUS" "$IMAGE" \
      bash -c 'IFS= read -r JIT; exec ./run.sh --jitconfig "$JIT"' 2>&1 | tee "$out"
    rc="${PIPESTATUS[1]}"
    set -e
    jit=""
    log "$name: done (exit $rc)"

    # A runner that took a job, or waited a while for one, is healthy.
    if grep -q 'Running job:' "$out" || (( $(date +%s) - started >= FAST_SECS )); then
      if (( halted )); then
        log "$name: a runner is healthy again; resuming"
        notify "Mini runner recovered" "$repo" "A runner is taking jobs again."
      fi
      fast=0 halted=0
      rm -f -- "$halt_file"
      if (( rc != 0 )); then sleep 10; fi
      continue
    fi

    # It exited within FAST_SECS without a job: GitHub refused it (a deprecated runner version does this) or
    # it broke. Re-registering every few seconds would go on forever while jobs sit queued, so after MAX_FAST
    # in a row, halt: say why, notify, and try again after 5 minutes, 15 minutes, then every HALT_SECS, until
    # a runner takes a job (the short first waits get past a brief GitHub or network outage quickly).
    fast=$((fast + 1))
    if (( fast < MAX_FAST )); then
      log "$name: exited without a job ($fast of $MAX_FAST in a row before halting)"
      sleep 10
      continue
    fi
    cause="$(grep -m1 'cannot receive messages' "$out" | cut -c1-300 || true)"
    [[ -n "$cause" ]] || cause="$(grep -v '^[[:space:]]*$' "$out" | tail -n 1 | cut -c1-300 || true)"
    [[ -n "$cause" ]] || cause="no output (exit $rc)"
    if (( ! halted )); then
      halted=1 pause=300
      notified="$(date +%s)"
      log "HALTED: $fast runners in a row exited without a job. Cause: $cause"
      log "HALTED: trying again in 5 minutes, 15 minutes, then every ${HALT_SECS}s. If the runner version" \
        "is deprecated, bump it (docs/risk-review.md section 9) and run: mini-runner.sh install $repo"
      printf '%s halted after %s runners in a row exited without a job\ncause: %s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$fast" "$cause" > "$halt_file"
      notify "Mini runner halted" "$repo" "$cause"
    else
      pause=$(( pause < 900 ? 900 : HALT_SECS ))
      log "still halted. Cause: $cause"
      if (( $(date +%s) - notified >= RENOTIFY_SECS )); then
        notified="$(date +%s)"
        notify "Mini runner still halted" "$repo" "$cause"
      fi
    fi
    if (( pause > HALT_SECS )); then pause="$HALT_SECS"; fi
    log "next try in ${pause}s"
    sleep "$pause"
  done
}

# GitHub's cut-off dates for the pinned version that are under DEPRECATION_DAYS away (or past), one per line.
DEPRECATION_JQ='
  [ {what: "stops sending jobs to", at: .runtime_deprecates_at},
    {what: "stops registering", at: .registration_deprecates_at} ]
  | map(select(.at != null)
        | .days = (((.at | sub("\\.[0-9]+"; "") | fromdateiso8601) - now) / 86400 | floor)
        | select(.days < __DAYS__))
  | .[]
  | "GitHub \(.what) runner __VERSION__ on \(.at[0:10]) "
    + (if .days < 0 then "(\(-.days) days ago)" else "(in \(.days) days)" end)'

# The oldest stable actions/runner release newer than the pinned version, if it is over RELEASE_DAYS old.
# shellcheck disable=SC2016  # jq variables, not shell ones
RELEASE_JQ='
  def v: ltrimstr("v") | split(".") | map(tonumber? // 0);
  [ .[] | select((.draft | not) and (.prerelease | not))
        | select((.tag_name | v) > ("__VERSION__" | v)) ]
  | sort_by(.tag_name | v) as $newer
  | ($newer | map(.days = ((now - (.published_at | fromdateiso8601)) / 86400 | floor))
            | map(select(.days > __DAYS__))) as $old
  | if ($old | length) > 0 then
      "runner \($old[0].tag_name), newer than the pinned __VERSION__, has been out \($old[0].days) days;"
      + " the newest stable is \($newer[-1].tag_name)"
    else empty end'

# Reports and changes nothing: no bump, no rebuild. Exit 0 all clear, 1 something to act on, 2 check failed.
cmd_check() {
  local repo="$1" prog dep rel findings line err
  check_repo "$repo"
  # gh's stderr (errors, upgrade notices) is kept apart, so a notice can never read as a finding.
  err="$(mktemp "${TMPDIR:-/tmp}/af-runner-check.XXXXXX")"
  # shellcheck disable=SC2064  # expanded now on purpose, as in cmd_run
  trap "rm -f -- '$err'" EXIT
  prog="${DEPRECATION_JQ//__VERSION__/$RUNNER_VERSION}"
  if ! dep="$(gh api "repos/$repo/actions/runners/deprecations/$RUNNER_VERSION" \
        --jq "${prog//__DAYS__/$DEPRECATION_DAYS}" 2>"$err")"; then
    log "check failed: could not read GitHub's cut-off dates for runner $RUNNER_VERSION: $dep $(cat "$err")"
    notify "Mini runner check failed" "$repo" "Could not read GitHub's cut-off dates for runner $RUNNER_VERSION."
    return 2
  fi
  prog="${RELEASE_JQ//__VERSION__/$RUNNER_VERSION}"
  if ! rel="$(gh api "repos/actions/runner/releases?per_page=50" --jq "${prog//__DAYS__/$RELEASE_DAYS}" 2>"$err")"; then
    log "check failed: could not read actions/runner releases: $rel $(cat "$err")"
    notify "Mini runner check failed" "$repo" "Could not read actions/runner releases."
    return 2
  fi
  findings="$(printf '%s\n%s\n' "$dep" "$rel" | grep -v '^[[:space:]]*$' || true)"
  if [[ -z "$findings" ]]; then
    log "check ok: runner $RUNNER_VERSION has no GitHub cut-off within $DEPRECATION_DAYS days," \
      "and no newer release has been out over $RELEASE_DAYS days"
    return 0
  fi
  while IFS= read -r line; do log "check: $line"; done <<< "$findings"
  log "check: bump the runner (docs/risk-review.md section 9), then run: mini-runner.sh install $repo"
  notify "Mini runner needs a version bump" "$repo" "$(head -n 1 <<< "$findings")"
  return 1
}

# (Re)loads the launchd agent whose plist is already at $2.
load_agent() {
  local label="$1" plist="$2" _
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  # bootout returns before the old job is gone, and bootstrapping too soon fails with an I/O error.
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 || break
    sleep 1
  done
  launchctl bootstrap "gui/$(id -u)" "$plist"
}

cmd_install() {
  local repo="$1" label plist check_label check_plist
  check_repo "$repo"
  label="$AGENT_PREFIX.$(slug "$repo")"
  plist="$HOME/Library/LaunchAgents/$label.plist"
  check_label="$AGENT_PREFIX-check.$(slug "$repo")"
  check_plist="$HOME/Library/LaunchAgents/$check_label.plist"
  mkdir -p "$INSTALL_DIR" "$LOGS" "$HOME/Library/LaunchAgents"
  if [[ "$HERE" != "$INSTALL_DIR" ]]; then
    cp "$HERE/Dockerfile" "$HERE/mini-runner.sh" "$INSTALL_DIR/"
    chmod +x "$INSTALL_DIR/mini-runner.sh"
  fi
  [[ "$(gh api "repos/$repo" --jq .permissions.admin)" == true ]] || die "gh has no admin access to $repo"
  "$INSTALL_DIR/mini-runner.sh" build
  cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$INSTALL_DIR/mini-runner.sh</string><string>run</string><string>$repo</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/$(slug "$repo").log</string>
  <key>StandardErrorPath</key><string>$LOGS/$(slug "$repo").log</string>
</dict>
</plist>
PLIST
  # The weekly version check: Mondays at 09:00 local time (or on wake, if the Mac was asleep then).
  cat > "$check_plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$check_label</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$INSTALL_DIR/mini-runner.sh</string><string>check</string><string>$repo</string></array>
  <key>StartCalendarInterval</key>
  <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>$LOGS/$(slug "$repo")-check.log</string>
  <key>StandardErrorPath</key><string>$LOGS/$(slug "$repo")-check.log</string>
</dict>
</plist>
PLIST
  load_agent "$label" "$plist"
  load_agent "$check_label" "$check_plist"
  log "installed $label; log: $LOGS/$(slug "$repo").log"
  log "installed $check_label (Mondays 09:00); log: $LOGS/$(slug "$repo")-check.log"
  "$INSTALL_DIR/mini-runner.sh" check "$repo" || true
}

cmd_uninstall() {
  local repo="$1" label
  check_repo "$repo"
  for label in "$AGENT_PREFIX.$(slug "$repo")" "$AGENT_PREFIX-check.$(slug "$repo")"; do
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    rm -f -- "${HOME:?}/Library/LaunchAgents/$label.plist"
    log "removed $label"
  done
  rm -f -- "${LOGS:?}/$(slug "$repo").halted"
  log "registered idle runners expire on GitHub's side"
}

cmd_status() {
  local f
  launchctl list | grep -F "$AGENT_PREFIX" || echo "no runner agents"
  for f in "$LOGS"/*.halted; do
    [[ -e "$f" ]] || continue
    echo "HALTED $(basename "$f" .halted):"
    sed 's/^/  /' "$f"
  done
  container list 2>/dev/null | grep -E '^(ID|mini-)' || true
  container image list 2>/dev/null | grep -E '^(NAME|af-runner)' || true
}

case "${1:-}" in
  build) cmd_build ;;
  run) cmd_run "${2:-}" ;;
  check) cmd_check "${2:-}" ;;
  install) cmd_install "${2:-}" ;;
  uninstall) cmd_uninstall "${2:-}" ;;
  status) cmd_status ;;
  *) sed -n '2,25p' "$0"; exit 2 ;;
esac
