#!/usr/bin/env bash
# mini-runner.sh: ephemeral GitHub Actions runners for private repositories on the Mac Mini, so their CI uses
# no GitHub-hosted minutes (docs/risk-review.md section 9; Linear DEV-252).
#
# Each job runs in a fresh Linux VM (Apple's `container`), registered for that one job with a just-in-time
# config from the GitHub API and removed when the job ends. Only the opt-in image pool shares a host
# directory between jobs (the repository's writable /af-cache). Neither pool gets the Mac's gh login.
#
#   mini-runner.sh build                 build the runner image af-runner:<runner version>
#   mini-runner.sh run OWNER/REPO        loop: register one ephemeral runner, run one job in a new VM, repeat;
#                                        halts and notifies after 5 runners in a row exit without a job
#   mini-runner.sh check OWNER/REPO      report, with a notification, when GitHub is about to stop serving the
#                                        pinned runner version or a newer release has been out over 14 days
#   mini-runner.sh install OWNER/REPO    copy this folder to ~/.local/share/af-runner, keep `run` going with a
#                                        launchd agent, and run `check` weekly (logs in ~/Library/Logs/af-runner/)
#   mini-runner.sh uninstall OWNER/REPO  remove this pool and, after the last pool, the weekly check
#   mini-runner.sh status                all pools, halted runners, running runner VMs, and the image
#
# Append --pool mac-mini-image to install, run or uninstall for a separate mac-mini-image runner with Rosetta,
# nested Docker capabilities and a persistent cache. Example: mini-runner.sh install OWNER/REPO --pool mac-mini-image
# AF_RUNNER_MIN_FREE_GIB sets its free-space floor at install or run (default 12, plus cache growth).
#
# The runner version is pinned in two places: RUNNER_VERSION below and the ARG in the Dockerfile. To bump it,
# change both, then reinstall each enabled pool (docs/risk-review.md section 9).
#
# Needs, on the Mini: Apple's `container`, and `gh` logged in with admin access to the repository (it creates
# the just-in-time configs; the token itself never enters the VM). Plain runners get self-hosted, Linux,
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
IMAGE_POOL="mac-mini-image"
MIN_FREE_GIB="${AF_RUNNER_MIN_FREE_GIB:-12}"
CACHE_GIB=10  # Worker image creates /af-cache/docker.ext4 with this capacity.
FAST_SECS="${AF_RUNNER_FAST_SECS:-120}"   # a runner that exits sooner than this without a job is a fast exit
MAX_FAST="${AF_RUNNER_MAX_FAST:-5}"       # fast exits in a row before `run` halts
HALT_SECS="${AF_RUNNER_HALT_SECS:-3600}"  # while halted, retry after 5 min, 15 min, then this often
RENOTIFY_SECS=86400                       # while halted, the notification repeats at most daily
DEPRECATION_DAYS=30                       # `check` alerts when GitHub's cut-off for the pinned version is nearer
RELEASE_DAYS=14                           # `check` alerts when a newer release has been out longer than this

die() { echo "mini-runner.sh: $*" >&2; exit 1; }
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
check_repo() { [[ "${1:-}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "give OWNER/REPO"; }
lowercase() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
slug() { lowercase "$1" | tr '/' '-'; }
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

# Keep plain identifiers stable. A dot separates owner and repo for the shared cache because both
# may contain hyphens. The cache must stay outside INSTALL_DIR, the runner image's build context.
select_pool() {
  check_repo "${1:-}"
  local key image_key
  key="$(slug "$1")"
  POOL_LABEL=mini
  AGENT="$AGENT_PREFIX.$key"
  CHECK_AGENT="$AGENT_PREFIX-check.$key"
  image_key="$(lowercase "${1/\//.}")"
  OTHER_AGENT="$AGENT_PREFIX-$IMAGE_POOL.$image_key"
  LOG_KEY="$key"
  if (( $# == 1 )); then return; fi
  [[ $# == 3 && $2 == --pool && $3 == "$IMAGE_POOL" ]] || die "expected OWNER/REPO [--pool $IMAGE_POOL]"
  [[ "$MIN_FREE_GIB" =~ ^[1-9][0-9]{0,5}$ ]] || die "AF_RUNNER_MIN_FREE_GIB must be a positive integer (max 999999)"
  POOL_LABEL="$IMAGE_POOL"
  AGENT="$OTHER_AGENT"
  OTHER_AGENT="$AGENT_PREFIX.$key"
  LOG_KEY="$POOL_LABEL.$image_key"
  CACHE="$HOME/.local/share/af-runner-cache/$LOG_KEY"
}

# df reports KiB on the host volume. macOS stat reports allocated 512-byte blocks, even for a
# sparse file. Fail closed on measurement errors. Never follow links left by a previous VM.
cache_blocks() {
  local file="$CACHE/docker.ext4"
  [[ ! -L "$file" ]] || return 1
  if [[ ! -e "$file" ]]; then echo 0; return; fi
  [[ -f "$file" ]] && stat -f %b "$file"
}

wait_for_space() {
  local free blocks growth need reason pause=0
  while :; do
    reason="cannot measure host free space or cache allocation"
    if free="$(df -Pk "$CACHE" | awk 'NR == 2 {print $4}')" && [[ "$free" =~ ^[0-9]+$ ]] &&
       blocks="$(cache_blocks)" && [[ "$blocks" =~ ^[0-9]+$ ]]; then
      growth=$(( CACHE_GIB * 1048576 - blocks / 2 ))
      if (( growth < 0 )); then growth=0; fi
      need=$(( MIN_FREE_GIB * 1048576 + growth ))
      if (( free >= need )); then
        if (( pause )); then log "$LOG_KEY: enough disk space, resuming"; fi
        return 0
      fi
      reason="$free KiB free, need $need KiB including remaining cache growth"
    fi
    if (( pause == 0 )); then
      notify "$IMAGE_POOL runner waiting for disk" "$1" "$reason"
      pause=300
    elif (( pause == 300 )); then pause=900
    else pause=3600
    fi
    log "$LOG_KEY: $reason, retrying in ${pause}s"
    sleep "$pause"
  done
}

cmd_run() {
  local repo="$1" fails=0 fast=0 halted=0 notified=0 pause=0 name jit rc out started cause halt_file
  local vm install_args="" flags=(--memory "$MEMORY" --cpus "$CPUS")
  halt_file="${LOGS:?}/$LOG_KEY.halted"
  mkdir -p "$LOGS"
  if [[ "$POOL_LABEL" == "$IMAGE_POOL" ]]; then
    mkdir -p "$CACHE"
    exec 9>"$LOGS/$LOG_KEY.lock"
    lockf -t 0 9 || die "$IMAGE_POOL pool already running for $repo"
    flags+=(--rosetta --cap-add SYS_ADMIN --cap-add NET_ADMIN --cap-add SYS_PTRACE --volume "$CACHE:/af-cache")
    install_args=" --pool $POOL_LABEL"
  fi
  rm -f -- "$halt_file"
  ensure_system
  container image inspect "$IMAGE" >/dev/null 2>&1 || cmd_build
  out="$(mktemp "${TMPDIR:-/tmp}/af-runner.XXXXXX")"
  # shellcheck disable=SC2064  # expanded now on purpose: $out is local and gone by the time the trap runs
  trap "rm -f -- '$out'" EXIT
  while :; do
    if [[ "$POOL_LABEL" == "$IMAGE_POOL" ]]; then wait_for_space "$repo"; fi
    name="$POOL_LABEL-$(slug "$repo")-$(date +%s)"
    vm="$name"
    # A surviving VM after a loop crash must also exclude a second cache writer.
    if [[ "$POOL_LABEL" == "$IMAGE_POOL" ]]; then vm="$LOG_KEY"; fi
    if ! jit="$(gh api -X POST "repos/$repo/actions/runners/generate-jitconfig" \
          -f name="$name" -F runner_group_id=1 -f work_folder=_work \
          -f 'labels[]=self-hosted' -f 'labels[]=Linux' -f 'labels[]=ARM64' -f "labels[]=$POOL_LABEL" \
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
    printf '%s\n' "$jit" | container run --rm -i --name "$vm" "${flags[@]}" "$IMAGE" \
      bash -c 'IFS= read -r JIT; exec ./run.sh --jitconfig "$JIT"' 2>&1 | tee "$out"
    rc="${PIPESTATUS[1]}"
    set -e
    jit=""
    log "$name: done (exit $rc)"

    # A runner that took a job, or waited a while for one, is healthy.
    if grep -q 'Running job:' "$out" || (( $(date +%s) - started >= FAST_SECS )); then
      if (( halted )); then
        log "$name: a runner is healthy again; resuming"
        notify "Mini runner recovered" "$repo$install_args" "A runner is taking jobs again."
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
        "is deprecated, bump it (docs/risk-review.md section 9) and run: mini-runner.sh install $repo$install_args"
      printf '%s halted after %s runners in a row exited without a job\ncause: %s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$fast" "$cause" > "$halt_file"
      notify "Mini runner halted" "$repo$install_args" "$cause"
    else
      pause=$(( pause < 900 ? 900 : HALT_SECS ))
      log "still halted. Cause: $cause"
      if (( $(date +%s) - notified >= RENOTIFY_SECS )); then
        notified="$(date +%s)"
        notify "Mini runner still halted" "$repo$install_args" "$cause"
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
  select_pool "$repo"
  log "check: bump the runner (docs/risk-review.md section 9), then reinstall each enabled pool"
  if [[ -f "$HOME/Library/LaunchAgents/$AGENT.plist" ]]; then log "mini-runner.sh install $repo"; fi
  if [[ -f "$HOME/Library/LaunchAgents/$OTHER_AGENT.plist" ]]; then log "mini-runner.sh install $repo --pool $IMAGE_POOL"; fi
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

# The weekly agent keeps its original name, so a-b/c and a/b-c share a slug. Never take over
# another repository's check on install or remove it on uninstall.
check_weekly_owner() {
  local plist="$HOME/Library/LaunchAgents/$CHECK_AGENT.plist" owner
  [[ -f "$plist" ]] || return 0
  owner="$(plutil -extract ProgramArguments.3 raw -o - "$plist")" || die "cannot identify the repository in $plist"
  [[ "$(lowercase "$owner")" == "$(lowercase "$1")" ]] || die "$CHECK_AGENT already belongs to $owner"
}

cmd_install() {
  local repo="$1" label="$AGENT" plist check_plist pool_args="" env_xml="" tmp
  check_weekly_owner "$repo"
  if [[ "$POOL_LABEL" == "$IMAGE_POOL" ]]; then
    pool_args="<string>--pool</string><string>$POOL_LABEL</string>"
    env_xml="<key>EnvironmentVariables</key><dict><key>AF_RUNNER_MIN_FREE_GIB</key><string>$MIN_FREE_GIB</string></dict>"
  fi
  plist="$HOME/Library/LaunchAgents/$label.plist"
  check_plist="$HOME/Library/LaunchAgents/$CHECK_AGENT.plist"
  mkdir -p "$INSTALL_DIR" "$LOGS" "$HOME/Library/LaunchAgents"
  if [[ "$HERE" != "$INSTALL_DIR" ]]; then
    cp "$HERE/Dockerfile" "$INSTALL_DIR/"
    # Another pool can still be reading the installed script.
    tmp="$(mktemp "$INSTALL_DIR/mini-runner.XXXXXX")"
    cp "$HERE/mini-runner.sh" "$tmp"
    chmod 755 "$tmp"
    mv "$tmp" "$INSTALL_DIR/mini-runner.sh"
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
  <array><string>/bin/bash</string><string>$INSTALL_DIR/mini-runner.sh</string><string>run</string><string>$repo</string>$pool_args</array>
  $env_xml
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOGS/$LOG_KEY.log</string>
  <key>StandardErrorPath</key><string>$LOGS/$LOG_KEY.log</string>
</dict>
</plist>
PLIST
  load_agent "$label" "$plist"
  log "installed $label; log: $LOGS/$LOG_KEY.log"
  # Adding the image pool leaves an existing weekly agent alone.
  if [[ "$POOL_LABEL" == "$IMAGE_POOL" && -f "$check_plist" ]] &&
     launchctl print "gui/$(id -u)/$CHECK_AGENT" >/dev/null 2>&1; then return; fi
  # The weekly version check: Mondays at 09:00 local time (or on wake, if the Mac was asleep then).
  cat > "$check_plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$CHECK_AGENT</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$INSTALL_DIR/mini-runner.sh</string><string>check</string><string>$repo</string></array>
  <key>StartCalendarInterval</key>
  <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>$LOGS/$(slug "$repo")-check.log</string>
  <key>StandardErrorPath</key><string>$LOGS/$(slug "$repo")-check.log</string>
</dict>
</plist>
PLIST
  load_agent "$CHECK_AGENT" "$check_plist"
  log "installed $CHECK_AGENT (Mondays 09:00); log: $LOGS/$(slug "$repo")-check.log"
  "$INSTALL_DIR/mini-runner.sh" check "$repo" || true
}

cmd_uninstall() {
  local label labels=("$AGENT")
  check_weekly_owner "$1"
  if [[ ! -f "$HOME/Library/LaunchAgents/$OTHER_AGENT.plist" ]]; then
    labels+=("$CHECK_AGENT")
  fi
  for label in "${labels[@]}"; do
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    rm -f -- "${HOME:?}/Library/LaunchAgents/$label.plist"
    log "removed $label"
  done
  rm -f -- "${LOGS:?}/$LOG_KEY.halted"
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
  container list 2>/dev/null | grep -E "^(ID|mini-|${IMAGE_POOL}[.])" || true
  container image list 2>/dev/null | grep -E '^(NAME|af-runner)' || true
}

case "${1:-}" in
  build) cmd_build ;;
  run|install|uninstall)
    action="$1"
    shift
    select_pool "$@"
    "cmd_$action" "$1" ;;
  check) cmd_check "${2:-}" ;;
  status) cmd_status ;;
  *) sed -n '2,/^set -/ { /^#/p; }' "$0"; exit 2 ;;
esac
