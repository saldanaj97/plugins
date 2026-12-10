#!/usr/bin/env bash
# mini-runner.sh: ephemeral GitHub Actions runners for private repositories on the Mac Mini, so their CI uses
# no GitHub-hosted minutes (docs/risk-review.md section 9; Linear DEV-252).
#
# Each job runs in a fresh Linux VM (Apple's `container`), registered for that one job with a just-in-time
# config from the GitHub API, and removed when the job ends: nothing a job leaves behind reaches the next,
# and a job never sees this Mac's files, keychain or GitHub login.
#
#   mini-runner.sh build                 build the runner image af-runner:<runner version>
#   mini-runner.sh run OWNER/REPO        loop: register one ephemeral runner, run one job in a new VM, repeat
#   mini-runner.sh install OWNER/REPO    copy this folder to ~/.local/share/af-runner and keep `run` going
#                                        with a launchd agent (logs in ~/Library/Logs/af-runner/)
#   mini-runner.sh uninstall OWNER/REPO  stop and remove that launchd agent
#   mini-runner.sh status                agents, running runner VMs, and the image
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

die() { echo "mini-runner.sh: $*" >&2; exit 1; }
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
check_repo() { [[ "${1:-}" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "give OWNER/REPO"; }
slug() { printf '%s' "$1" | tr '/' '-' | tr '[:upper:]' '[:lower:]'; }
ensure_system() { container system status >/dev/null 2>&1 || container system start; }

cmd_build() {
  ensure_system
  container build --platform linux/arm64 --build-arg "RUNNER_VERSION=$RUNNER_VERSION" \
    --tag "$IMAGE" --file "$HERE/Dockerfile" "$HERE"
}

cmd_run() {
  local repo="$1" fails=0 name jit rc
  check_repo "$repo"
  ensure_system
  container image inspect "$IMAGE" >/dev/null 2>&1 || cmd_build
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
    rc=0
    printf '%s\n' "$jit" | container run --rm -i --name "$name" --memory "$MEMORY" --cpus "$CPUS" "$IMAGE" \
      bash -c 'IFS= read -r JIT; exec ./run.sh --jitconfig "$JIT"' || rc=$?
    jit=""
    log "$name: done (exit $rc)"
    if (( rc != 0 )); then sleep 10; fi
  done
}

cmd_install() {
  local repo="$1" label plist
  check_repo "$repo"
  label="$AGENT_PREFIX.$(slug "$repo")"
  plist="$HOME/Library/LaunchAgents/$label.plist"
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
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$plist"
  log "installed $label; log: $LOGS/$(slug "$repo").log"
}

cmd_uninstall() {
  local repo="$1" label
  check_repo "$repo"
  label="$AGENT_PREFIX.$(slug "$repo")"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  rm -f "$HOME/Library/LaunchAgents/$label.plist"
  log "removed $label (registered idle runners expire on GitHub's side)"
}

cmd_status() {
  launchctl list | grep -F "$AGENT_PREFIX" || echo "no runner agents"
  container list 2>/dev/null | grep -E '^(ID|mini-)' || true
  container image list 2>/dev/null | grep -E '^(NAME|af-runner)' || true
}

case "${1:-}" in
  build) cmd_build ;;
  run) cmd_run "${2:-}" ;;
  install) cmd_install "${2:-}" ;;
  uninstall) cmd_uninstall "${2:-}" ;;
  status) cmd_status ;;
  *) sed -n '2,17p' "$0"; exit 2 ;;
esac
