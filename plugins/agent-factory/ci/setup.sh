#!/usr/bin/env bash
# Installs a pinned, checksum-verified gh CLI for the CI risk review into a fresh folder and puts it on the
# job's PATH. Always a fresh copy: on a shared self-hosted runner, a gh left by an earlier job isn't trusted.
set -euo pipefail
GH_VERSION="${GH_VERSION:-2.106.1}"
case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64|arm64) arch=arm64 ;;
  *) echo "unsupported arch $(uname -m)"; exit 1 ;;
esac
dest="$(mktemp -d "${RUNNER_TEMP:-/tmp}/af-gh.XXXXXX")"
name="gh_${GH_VERSION}_linux_${arch}"
base="https://github.com/cli/cli/releases/download/v${GH_VERSION}"
cd "$dest"
curl -fsSLO "$base/${name}.tar.gz"
curl -fsSL "$base/gh_${GH_VERSION}_checksums.txt" | grep " ${name}.tar.gz$" | sha256sum -c -
tar -xzf "${name}.tar.gz"
echo "$dest/${name}/bin" >> "$GITHUB_PATH"
"$dest/${name}/bin/gh" --version | head -1
