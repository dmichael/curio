#!/usr/bin/env bash
# Qualification of the shipped appliance without privileged host mutation.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf -- "$TMP"' EXIT
fail() { echo "test-appliance: $*" >&2; exit 1; }
for command in python3 tar sha256sum; do command -v "$command" >/dev/null || fail "$command is required"; done
grep -q 'RESOLVER_TRUSTED_PROXY_CIDRS: ${CURIO_TRUSTED_PROXY_CIDRS:-}' "$ROOT/appliance/compose.yaml" || fail 'Compose does not map trusted proxy CIDRs'
grep -q -- '--entrypoint /nodejs/bin/node' "$ROOT/appliance/install.sh" || fail 'Installer does not use the pinned Core image node path'

# Bootstrap checksum and requested-version verification must happen before the
# embedded installer runs. A fake installer records that it was reached.
release_dir="$TMP/releases/download/v0.2.0"
mkdir -p "$release_dir" "$TMP/tree/curio/appliance" "$TMP/tree/curio/resolver" "$TMP/bin"
printf '[project]\nversion = "0.2.0"\n' >"$TMP/tree/curio/resolver/pyproject.toml"
cat >"$TMP/tree/curio/appliance/install.sh" <<EOF
#!/bin/sh
printf reached >"$TMP/reached"
EOF
chmod +x "$TMP/tree/curio/appliance/install.sh"
cat >"$TMP/bin/uname" <<'EOF'
#!/bin/sh
echo Linux
EOF
chmod +x "$TMP/bin/uname"
tar -czf "$release_dir/curio-appliance.tar.gz" -C "$TMP/tree" curio
(cd "$release_dir" && sha256sum curio-appliance.tar.gz >curio-appliance.tar.gz.sha256)
PATH="$TMP/bin:$PATH" CURIO_RELEASE_BASE_URL="file://$TMP/releases" CURIO_VERSION=v0.2.0 "$ROOT/install.sh" >/dev/null
[[ $(<"$TMP/reached") == reached ]] || fail "verified bootstrap did not invoke release installer"
mkdir -p "$TMP/releases/latest/download"
printf 'v0.2.0\n' >"$TMP/releases/latest/download/VERSION"
rm "$TMP/reached"
PATH="$TMP/bin:$PATH" CURIO_RELEASE_BASE_URL="file://$TMP/releases" "$ROOT/install.sh" >/dev/null
[[ $(<"$TMP/reached") == reached ]] || fail "latest bootstrap did not resolve VERSION to an immutable release"
printf '%064d  curio-appliance.tar.gz\n' 0 >"$release_dir/curio-appliance.tar.gz.sha256"
if PATH="$TMP/bin:$PATH" CURIO_RELEASE_BASE_URL="file://$TMP/releases" CURIO_VERSION=v0.2.0 "$ROOT/install.sh" >/dev/null 2>&1; then fail "bootstrap accepted bad checksum"; fi

# Render the three-service graph when Compose is available. AR.IO has one
# persistent Core; resolver and Kubo are its only peers in this graph.
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  DATA="$TMP/data"; APP="$TMP/app"; mkdir -p "$DATA/ar-io" "$APP/current"
  printf 'START_HEIGHT=0\n' >"$DATA/ar-io/start-height.env"
  cat >"$TMP/curio.env" <<EOF
CURIO_APP_ROOT=$APP
CURIO_DATA_ROOT=$DATA
CURIO_HOST_UID=$(id -u)
CURIO_HOST_GID=$(id -g)
EOF
  docker compose --project-name curio-qualification --env-file "$TMP/curio.env" --file "$ROOT/appliance/compose.yaml" config --format json >"$TMP/compose.json"
  python3 - "$TMP/compose.json" "$DATA" <<'PY'
import json, pathlib, sys
c=json.loads(pathlib.Path(sys.argv[1]).read_text()); s=c['services']; data=pathlib.Path(sys.argv[2])
assert set(s)=={'resolver','kubo','ar-io-core'}
assert s['resolver']['depends_on']['ar-io-core']['condition']=='service_healthy'
assert s['resolver']['healthcheck']['test'][0] == 'CMD'
core=s['ar-io-core']['environment']
for key in ('RUN_OBSERVER','TRUSTED_GATEWAYS_URLS','ON_DEMAND_RETRIEVAL_ORDER','ANS104_UNBUNDLE_FILTER','ANS104_INDEX_FILTER','ENABLE_BACKGROUND_DATA_VERIFICATION','CHAIN_CACHE_TYPE','ENABLE_CHUNK_DATA_CACHE_CLEANUP'):
    assert key in core, key
assert core['RUN_OBSERVER']=='false'
assert core['START_WRITERS']=='false'
assert core['ENABLE_BACKGROUND_DATA_VERIFICATION']=='false'
assert core['TRUSTED_NODE_URL']=='https://arweave.net'
assert core['CHAIN_CACHE_TYPE']=='lmdb'
assert core['ENABLE_CHUNK_DATA_CACHE_CLEANUP']=='false'
assert 'REDIS_CACHE_URL' not in core and 'CONTIGUOUS_DATA_CACHE_CLEANUP_THRESHOLD' not in core
assert core['ON_DEMAND_RETRIEVAL_ORDER'].split(',')[0]=='trusted-gateways'
assert 'https://arweave.net' in core['TRUSTED_GATEWAYS_URLS']
assert s['ar-io-core']['user'] == f'{__import__("os").getuid()}:{__import__("os").getgid()}'
assert not s['ar-io-core'].get('ports', [])
ports=[(n,p['target']) for n,x in s.items() for p in x.get('ports',[])]
assert ('resolver',8090) in ports and ('kubo',4001) in ports
assert not s['kubo'].get('ports',[])[0]['target']==8080
assert s['resolver']['environment']['RESOLVER_ARWEAVE_INTERNAL']=='http://ar-io-core:4000'
assert s['resolver']['environment']['RESOLVER_ARWEAVE_COLD_TIMEOUT']=='300'
assert s['resolver']['environment']['RESOLVER_TRUSTED_PROXY_CIDRS']==''
assert 'RESOLVER_CURATOR_TOKEN' not in s['resolver']['environment']
assert 'RESOLVER_IPFS_PUBLIC_BASE' not in s['resolver']['environment']
PY
else
  echo 'docker compose unavailable: compose rendering skipped' >&2
fi

# Kubo init converges and does not contain a destructive GC/pin removal.
mkdir -p "$TMP/kubo-bin" "$TMP/kubo-state"
cat >"$TMP/kubo-bin/ipfs" <<'EOF'
#!/bin/sh
[ "$1" = config ] && [ "$2" = --json ] || exit 99
f="$KUBO_TEST_STATE/$3"; if [ "$#" = 3 ]; then [ -f "$f" ] || exit 1; cat "$f"; else printf %s "$4" >"$f"; printf '%s=%s\n' "$3" "$4" >>"$KUBO_TEST_STATE/writes"; fi
EOF
chmod +x "$TMP/kubo-bin/ipfs"; : >"$TMP/kubo-state/writes"
PATH="$TMP/kubo-bin:$PATH" KUBO_TEST_STATE="$TMP/kubo-state" CURIO_IPFS_STORAGE_MAX=42GB "$ROOT/appliance/kubo-init.sh"
grep -Fxq '"roots"' "$TMP/kubo-state/Provide.Strategy" || fail 'Kubo must announce pinned roots'
: >"$TMP/kubo-state/writes"
PATH="$TMP/kubo-bin:$PATH" KUBO_TEST_STATE="$TMP/kubo-state" CURIO_IPFS_STORAGE_MAX=42GB "$ROOT/appliance/kubo-init.sh"
[[ ! -s "$TMP/kubo-state/writes" ]] || fail 'Kubo init was not convergent'
! grep -E 'repo[[:space:]]+gc|pin[[:space:]]+rm' "$ROOT/appliance/kubo-init.sh"

# A fake Docker run exercises per-user custom-root installation and an update:
# current is atomically a symlink to a release, state/config survive, and no
# caller root is recursively replaced.
cat >"$TMP/bin/docker" <<'EOF'
#!/bin/sh
printf '%s|%s\n' "$PWD" "$*" >>"$CURIO_DOCKER_LOG"
case "$*" in
  *' config --quiet'*) exit "${FAIL_CONFIG:-0}";;
  build\ -t*) exit "${FAIL_BUILD:-0}";;
  image\ inspect*) exit 1;;
  run\ *--network\ none*) exit "${FAIL_REHEARSAL:-0}";;
  *' stop resolver') [ -z "${TEST_INTERRUPT:-}" ] || kill -TERM "$PPID";;
  *'compose version'*|*' info'*) exit 0;;
  *' pull ghcr.io/ar-io/ar-io-core:'*) exit 0;;
  *run\ --rm\ *ar-io-core:*) printf '%s\n' "${CURIO_TEST_HEIGHT:-123456}"; exit 0;;
  *up\ -d*)
    if [ "${CURIO_DOCKER_FAIL_UP:-0}" = 1 ] && [ ! -e "${CURIO_DOCKER_FAIL_ONCE_FILE:?}" ]; then
      touch "$CURIO_DOCKER_FAIL_ONCE_FILE"
      if [ -n "${TEST_LIBRARY:-}" ]; then echo migrated >"$TEST_LIBRARY"; fi
      exit 42
    fi
    exit 0;;
esac
exit 0
EOF
chmod +x "$TMP/bin/docker"
if ! command -v flock >/dev/null; then
  cat >"$TMP/bin/flock" <<'EOF'
#!/bin/sh
exec python3 -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$2"
EOF
  chmod +x "$TMP/bin/flock"
fi
# The qualification host may be BSD while install.sh deliberately requires
# GNU mv -T on Linux. Simulate that Linux primitive for the fake-Docker run.
cat >"$TMP/bin/mv" <<'EOF'
#!/bin/sh
if [ "$1" = -Tf ]; then
  shift
  rm -f "$2"
fi
case "${TEST_MV_FAULT:-}:$1" in 1:*/backups/pre-*/media) echo 'mv: injected fault' >&2; exit 1;; esac
exec /bin/mv -f "$@"
EOF
cat >"$TMP/bin/df" <<'EOF'
#!/bin/sh
[ -z "${TEST_DF_FREE:-}" ] || { printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\nfake 1 1 %s 1%% /\n' "$TEST_DF_FREE"; exit 0; }
exec /bin/df "$@"
EOF
chmod +x "$TMP/bin/mv" "$TMP/bin/df"; : >"$TMP/docker.log"
XDG_DATA_HOME="$TMP/xdg-data" XDG_CONFIG_HOME="$TMP/xdg-config" XDG_BIN_HOME="$TMP/bin-out" CURIO_APP_ROOT="$TMP/custom-app" CURIO_DATA_ROOT="$TMP/custom-state" CURIO_DOCKER_LOG="$TMP/docker.log" PATH="$TMP/bin:$PATH" "$ROOT/appliance/install.sh" >/dev/null
[[ -L $TMP/custom-app/current ]] || fail 'installer did not create current release pointer'
[[ -d $TMP/custom-state/ipfs && -f $TMP/xdg-config/curio/curio.env ]] || fail 'installer did not persist user state'
grep -q '^CURIO_TRUSTED_PROXY_CIDRS=$' "$TMP/xdg-config/curio/curio.env" || fail 'installer did not persist trusted proxy setting'
[[ $(<"$TMP/custom-state/ar-io/start-height.env") == START_HEIGHT=123456 ]] || fail 'first install did not discover AR.IO height'
first_pointer=$(readlink "$TMP/custom-app/current"); first_version=$(<"$TMP/custom-app/current/VERSION")
# Simulate the next verified release: an update must replace both pointer and
# installed package version, not nest a link below the old release directory.
# The simulated next release is derived from the working tree's version so the
# test survives real version bumps.
current_version=$(awk -F '"' '/^version = /{print $2; exit}' "$ROOT/resolver/pyproject.toml")
bumped_version="${current_version%.*}.$(( ${current_version##*.} + 1 ))"
latest_version="${current_version%.*}.$(( ${current_version##*.} + 2 ))"
# It is installed from a private copy, so the working tree is never rewritten.
SRC="$TMP/src"; mkdir -p "$SRC/resolver"; cp -R "$ROOT/appliance" "$ROOT/install.sh" "$SRC/"
sed "s/^version = .*/version = \"$bumped_version\"/" "$ROOT/resolver/pyproject.toml" >"$SRC/resolver/pyproject.toml"
export TEST_LIBRARY="$TMP/custom-state/media/library.sqlite3"
echo original >"$TEST_LIBRARY"
printf preserved >"$TMP/custom-state/sentinel"
# Upgrade must not recursively remove historical state or rewrite obsolete keys.
mkdir -p "$TMP/custom-state/ar-io/redis" "$TMP/custom-state/ar-io/envoy-eds" "$TMP/custom-state/ar-io-retained/redis"
printf legacy >"$TMP/custom-state/ar-io-retained/redis/sentinel"
printf 'CURIO_REDIS_MAX_MEMORY=256mb\n' >>"$TMP/xdg-config/curio/curio.env"
XDG_DATA_HOME="$TMP/xdg-data" XDG_CONFIG_HOME="$TMP/xdg-config" XDG_BIN_HOME="$TMP/bin-out" CURIO_APP_ROOT="$TMP/custom-app" CURIO_DOCKER_LOG="$TMP/docker.log" PATH="$TMP/bin:$PATH" "$SRC/appliance/install.sh" >/dev/null
second_pointer=$(readlink "$TMP/custom-app/current")
[[ $second_pointer != "$first_pointer" && $(<"$TMP/custom-app/current/VERSION") != "$first_version" ]] || fail 'second install did not replace current release pointer and version'
[[ $(<"$TMP/custom-state/ar-io/start-height.env") == START_HEIGHT=123456 ]] || fail 'rerun changed AR.IO start height'
[[ $(<"$TMP/custom-state/sentinel") == preserved ]] || fail 'rerun damaged persistent state'
[[ $(<"$TMP/custom-state/ar-io-retained/redis/sentinel") == legacy ]] || fail 'rerun removed obsolete state'
grep -q '^CURIO_REDIS_MAX_MEMORY=256mb$' "$TMP/xdg-config/curio/curio.env" || fail 'rerun rewrote obsolete configuration'
if XDG_DATA_HOME="$TMP/xdg-data" XDG_CONFIG_HOME="$TMP/xdg-config" XDG_BIN_HOME="$TMP/bin-out" CURIO_APP_ROOT="$TMP/custom-app" CURIO_DATA_ROOT="$TMP/conflicting-state" CURIO_DOCKER_LOG="$TMP/docker.log" PATH="$TMP/bin:$PATH" "$SRC/appliance/install.sh" >/dev/null 2>&1; then fail 'installer accepted conflicting CURIO_DATA_ROOT on rerun'; fi
# An explicit environment file must be reused as-is; a missing one is an
# error, never a silent fresh install onto a new data root.
if CURIO_ENV_FILE="$TMP/does-not-exist.env" XDG_BIN_HOME="$TMP/bin-out" CURIO_DOCKER_LOG="$TMP/docker.log" PATH="$TMP/bin:$PATH" "$SRC/appliance/install.sh" >/dev/null 2>&1; then fail 'installer accepted a missing CURIO_ENV_FILE'; fi
CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" XDG_BIN_HOME="$TMP/bin-out" CURIO_DOCKER_LOG="$TMP/docker.log" PATH="$TMP/bin:$PATH" "$SRC/appliance/install.sh" >/dev/null
grep -q "^CURIO_DATA_ROOT=$TMP/custom-state$" "$TMP/xdg-config/curio/curio.env" || fail 'explicit CURIO_ENV_FILE was not reused'
[[ $(<"$TMP/custom-state/sentinel") == preserved ]] || fail 'explicit-env update damaged persistent state'
second_pointer=$(readlink "$TMP/custom-app/current")
# Reinstalling a version must not replace the image an earlier release rolls back to.
[[ $(grep -h 'image: curio-resolver:' "$TMP"/custom-app/releases/*/compose.yaml | sort -u | wc -l) -eq 3 ]] || fail 'source releases share a resolver image tag'
for failure in CURIO_HEALTH_TIMEOUT=bad CURIO_HEALTH_TIMEOUT=0 FAIL_CONFIG=1 FAIL_BUILD=1; do
  : >"$TMP/preflight.log"
  if env "$failure" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" XDG_BIN_HOME="$TMP/bin-out" CURIO_DOCKER_LOG="$TMP/preflight.log" PATH="$TMP/bin:$PATH" "$SRC/appliance/install.sh" >/dev/null 2>&1; then
    fail "accepted $failure"
  fi
  [[ $(readlink "$TMP/custom-app/current") == "$second_pointer" ]] || fail "$failure changed current"
  ! grep -Eq ' (up|down) ' "$TMP/preflight.log" || fail "$failure disturbed existing deployment"
done
# Failed start/health must restore the previous pointer, state and deployment.
up_before=$(grep -c 'up -d' "$TMP/docker.log" || true)
if XDG_DATA_HOME="$TMP/xdg-data" XDG_CONFIG_HOME="$TMP/xdg-config" XDG_BIN_HOME="$TMP/bin-out" CURIO_APP_ROOT="$TMP/custom-app" CURIO_DOCKER_LOG="$TMP/docker.log" CURIO_DOCKER_FAIL_UP=1 CURIO_DOCKER_FAIL_ONCE_FILE="$TMP/fail-once" PATH="$TMP/bin:$PATH" "$SRC/appliance/install.sh" >/dev/null 2>&1; then fail 'installer accepted failed Compose health'; fi
[[ $(readlink "$TMP/custom-app/current") == "$second_pointer" ]] || fail 'failed install did not roll back current pointer'
[[ $(grep -c 'up -d' "$TMP/docker.log") -eq $((up_before + 2)) ]] || fail 'failed install did not restore prior Compose deployment'
[[ $(<"$TEST_LIBRARY") == original ]] || fail 'failed source upgrade kept the migrated library'
grep -q 'up -d --no-build --wait --wait-timeout .* --remove-orphans' "$TMP/docker.log" || fail 'upgrade did not remove obsolete Compose services'
# The installed wrapper must call the root verified bootstrap (not the
# appliance installer directly), preserving an exact tag and empty/latest mode.
grep -q 'Verified Curio release bootstrap' "$TMP/custom-app/current/install.sh" || fail 'installed update target is not the verified bootstrap'
printf 'v%s\n' "$latest_version" >"$TMP/releases/latest/download/VERSION"
CURIO_RELEASE_BASE_URL="file://$TMP/releases" CURIO_DOCKER_BIN="$TMP/bin/docker" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" "$TMP/bin-out/curio" update --check >"$TMP/update-check"
grep -qF "installed $bumped_version; latest v$latest_version" "$TMP/update-check" || fail 'update check did not use the release root latest path'
printf 'not-a-version\n' >"$TMP/releases/latest/download/VERSION"
if CURIO_RELEASE_BASE_URL="file://$TMP/releases" CURIO_DOCKER_BIN="$TMP/bin/docker" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" "$TMP/bin-out/curio" update >/dev/null 2>&1; then fail 'wrapper accepted an invalid latest VERSION'; fi
# An empty --version must be a usage error, never a silent latest-mode update.
if CURIO_DOCKER_BIN="$TMP/bin/docker" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" "$TMP/bin-out/curio" update --version "" >/dev/null 2>&1; then fail 'wrapper accepted an empty --version'; fi
printf 'v%s\n' "$latest_version" >"$TMP/releases/latest/download/VERSION"
cat >"$TMP/custom-app/current/install.sh" <<EOF
#!/bin/sh
printf 'version=%s app=%s env=%s\\n' "\${CURIO_VERSION-unset}" "\${CURIO_APP_ROOT-unset}" "\${CURIO_ENV_FILE-unset}" >>"$TMP/wrapper-update.log"
EOF
chmod +x "$TMP/custom-app/current/install.sh"
CURIO_DOCKER_BIN="$TMP/bin/docker" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" "$TMP/bin-out/curio" update --version "v$bumped_version"
CURIO_RELEASE_BASE_URL="file://$TMP/releases" CURIO_DOCKER_BIN="$TMP/bin/docker" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" "$TMP/bin-out/curio" update
[[ $(sed -n '1p' "$TMP/wrapper-update.log") == "version=v$bumped_version app=$TMP/custom-app env=$TMP/xdg-config/curio/curio.env" ]] || fail 'wrapper did not propagate exact update version and environment file to bootstrap'
[[ $(sed -n '2p' "$TMP/wrapper-update.log") == "version=v$latest_version app=$TMP/custom-app env=$TMP/xdg-config/curio/curio.env" ]] || fail 'wrapper did not bind latest VERSION to an immutable release'
CURIO_DOCKER_BIN="$TMP/bin/docker" CURIO_DOCKER_LOG="$TMP/docker.log" CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" "$TMP/bin-out/curio" status

grep -q -- '--file .*custom-app/current/compose.yaml' "$TMP/docker.log" || fail 'wrapper did not discover configured custom app root'
# Compose stats the caller's cwd; installer and wrapper must run Docker from /
# so an inaccessible caller directory cannot fail an install or rollback.
! grep -qv '^/|' "$TMP/docker.log" || fail 'a Docker invocation inherited the caller working directory'

# A runtime bundle must work without the source tree or a release bootstrap.
mkdir "$TMP/runtime"
cp "$ROOT"/appliance/{curio,install.sh,compose.yaml,kubo-init.sh} "$TMP/runtime/"
export CURIO_ENV_FILE="$TMP/xdg-config/curio/curio.env" XDG_BIN_HOME="$TMP/bin-out" PATH="$TMP/bin:$PATH"
export CURIO_DOCKER_LOG="$TMP/image.log"
leftovers() { ls "$TMP/custom-app/backups" "$TMP/custom-app/releases" | wc -l; }
export CURIO_RESOLVER_IMAGE=registry.example/curio:latest
if "$TMP/runtime/install.sh" >/dev/null 2>&1; then fail 'accepted mutable image'; fi
export CURIO_RESOLVER_IMAGE="registry.example/curio@sha256:$(printf '%064d' 1)"
before=$(leftovers)
(
  exec 8>"$TMP/custom-app/install.lock"
  flock -n 8
  if "$TMP/runtime/install.sh" >"$TMP/locked.log" 2>&1; then fail 'allowed concurrent installers'; fi
  grep -q 'another Curio installation is running' "$TMP/locked.log" || fail 'wrong lock failure'
)
if FAIL_REHEARSAL=1 "$TMP/runtime/install.sh" >/dev/null 2>&1; then fail 'ignored failed rehearsal'; fi
[[ $(readlink "$TMP/custom-app/current") == "$second_pointer" ]] || fail 'rehearsal changed release'
grep -q ' start resolver' "$TMP/image.log" || fail 'rehearsal left resolver stopped'
[[ $(leftovers) == "$before" ]] || fail 'failed rehearsal left a backup or release behind'
# Too little space for the backup must stop the upgrade before the resolver.
: >"$TMP/image.log"
if TEST_DF_FREE=0 "$TMP/runtime/install.sh" >/dev/null 2>&1; then fail 'ignored a full disk'; fi
! grep -q ' stop resolver' "$TMP/image.log" || fail 'full disk stopped the resolver'
# An interrupted upgrade must restart the resolver and leave nothing behind.
if TEST_INTERRUPT=1 "$TMP/runtime/install.sh" >/dev/null 2>&1; then fail 'ignored an interrupt'; fi
[[ $(tail -n 1 "$TMP/image.log") == *' start resolver' ]] || fail 'interrupt left resolver stopped'
[[ $(leftovers) == "$before" ]] || fail 'interrupted upgrade left a backup or release behind'
if CURIO_DOCKER_FAIL_UP=1 CURIO_DOCKER_FAIL_ONCE_FILE="$TMP/image-failure" "$TMP/runtime/install.sh" >/dev/null 2>&1; then fail 'ignored unhealthy image'; fi
[[ -f $TMP/image-failure && $(<"$TEST_LIBRARY") == original ]] || fail 'rollback lost original library'
[[ $(readlink "$TMP/custom-app/current") == "$second_pointer" ]] || fail 'rollback lost prior release'
# A rollback that cannot restore state must leave the resolver stopped, and the
# next run must finish it, not report the failed release as healthy.
: >"$TMP/image.log"
if CURIO_DOCKER_FAIL_UP=1 CURIO_DOCKER_FAIL_ONCE_FILE="$TMP/restore-failure" TEST_MV_FAULT=1 "$TMP/runtime/install.sh" >/dev/null 2>&1; then fail 'ignored failed restore'; fi
[[ $(tail -n 1 "$TMP/image.log") == *' stop resolver' ]] || fail 'failed restore restarted the resolver'
if "$TMP/runtime/install.sh" >"$TMP/retry.out" 2>&1; then fail 'retry after failed restore reported success'; fi
! grep -q healthy "$TMP/retry.out" || fail 'retry after failed restore reported healthy'
[[ $(<"$TEST_LIBRARY") == original ]] || fail 'retry did not restore the library'
[[ $(readlink "$TMP/custom-app/current") == "$second_pointer" ]] || fail 'retry did not restore prior release'
"$TMP/runtime/install.sh" >/dev/null
pointer=$(readlink "$TMP/custom-app/current")
grep -Fq "pull $CURIO_RESOLVER_IMAGE" "$TMP/image.log" || fail 'did not pull image'
grep -Fq "image: $CURIO_RESOLVER_IMAGE" "$TMP/custom-app/current/compose.yaml" || fail 'image not pinned'
! grep -Eq '\|build | build resolver' "$TMP/image.log" || fail 'built on appliance'
if "$TMP/bin-out/curio" update --version v1.2.3 2>"$TMP/update-error"; then fail 'image update used source bootstrap'; fi
grep -q CURIO_RESOLVER_IMAGE "$TMP/update-error" || fail 'missing image update guidance'
: >"$TMP/image.log"
"$TMP/runtime/install.sh" >/dev/null
[[ $(readlink "$TMP/custom-app/current") == "$pointer" ]] || fail 'repeat install switched releases'
! grep -q ' stop resolver' "$TMP/image.log" || fail 'repeat install stopped resolver'
[[ ! -e $TMP/custom-app/rollback-pending && ! -L $TMP/custom-app/rollback-pending ]] || fail 'finished upgrade left a pending rollback'
sh -n "$ROOT/install.sh" "$ROOT/appliance/install.sh" "$ROOT/appliance/curio" "$ROOT/appliance/kubo-init.sh"
echo 'appliance tests passed'
