#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

# Check the committed release tree, not a contributor's private working files.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/source"
git archive HEAD | tar -x -C "$tmp/source"
if [[ -n $(git ls-files -ci --exclude-per-directory=.gitignore) ]]; then
  echo 'Tracked files match repository ignore rules. Check git ls-files -ci --exclude-per-directory=.gitignore.' >&2
  exit 1
fi
scanner=$(command -v gitleaks || true)
if [[ -z $scanner ]]; then
  [[ $(uname -sm) == 'Linux x86_64' ]] || { echo 'Install Gitleaks to run this check.' >&2; exit 1; }
  archive=gitleaks_8.30.1_linux_x64.tar.gz
  curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/$archive" -o "$tmp/$archive"
  echo "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb  $tmp/$archive" | sha256sum -c -
  tar -xzf "$tmp/$archive" -C "$tmp" gitleaks
  scanner="$tmp/gitleaks"
fi
"$scanner" dir --redact --no-banner --config "$tmp/source/.gitleaks.toml" "$tmp/source"
