#!/bin/sh
# Per-user Linux installer for a pinned image or a source checkout.
set -eu

AR_IO_CORE_IMAGE='ghcr.io/ar-io/ar-io-core:e93047a244eb7f1cdb305df0b7c12f151e245e87@sha256:093ad94f8d56f69b1e14e301366e20d4788d7b90a85145df007947b4f0932f27'
fail() { echo "curio install: $*" >&2; exit 1; }
remove_tree() { [ -d "$1" ] && [ ! -L "$1" ] && find "$1" -depth -delete; }
read_env() { awk -F= -v k="$2" '$1 == k {sub(/^[^=]*=/, ""); print; exit}' "$1"; }
valid_root() { case "$1" in /*) ;; *) return 1;; esac; [ "$1" != / ] || return 1; case "/$1/" in *'/../'*|*'/./'*|*[[:space:]]*) return 1;; esac; }
valid_uint() { case "$1" in ''|*[!0-9]*) return 1;; esac; }

# Linux is the supported target. -T is important: plain mv follows a
# destination directory symlink and nests .current inside its old release.
switch_current() {
    ln -s "$1" "$app_root/.current-$$" || return 1
    mv -Tf "$app_root/.current-$$" "$app_root/current"
}

ensure_start_height() {
    state_file=$1
    if [ -e "$state_file" ]; then
        [ -f "$state_file" ] || fail "$state_file is not a regular file"
        height=$(read_env "$state_file" START_HEIGHT || true)
        valid_uint "$height" || fail "$state_file lacks a valid START_HEIGHT; repair it without deleting AR.IO state"
        echo "Keeping AR.IO first-deploy START_HEIGHT=$height"
        return
    fi
    echo "Resolving the current Arweave chain height (first install only)..."
    docker pull "$AR_IO_CORE_IMAGE"
    height=$(docker run --rm --entrypoint /nodejs/bin/node "$AR_IO_CORE_IMAGE" -e \
        'const https=require("https");const r=https.get("https://arweave.net/info",{timeout:30000},x=>{let b="";x.on("data",c=>b+=c);x.on("end",()=>{try{const h=JSON.parse(b).height;if(Number.isSafeInteger(h)&&h>=0)console.log(h);else process.exitCode=1}catch{process.exitCode=1}})});r.on("timeout",()=>r.destroy(new Error("timeout")));r.on("error",()=>process.exitCode=1);') || fail "could not query Arweave height through pinned AR.IO Core image"
    valid_uint "$height" || fail "arweave.net returned an invalid chain height: ${height:-empty}"
    temporary="$state_file.tmp.$$"
    (umask 077; printf 'START_HEIGHT=%s\n' "$height" >"$temporary")
    # State is per-user: do not make an installer-created root-owned file.
    mv -f "$temporary" "$state_file"
    echo "Recorded AR.IO first-deploy START_HEIGHT=$height"
}

assert_state_owned() {
    foreign=$(find "$data_root" -xdev \( ! -user "$(id -u)" -o ! -group "$(id -g)" \) -print -quit 2>/dev/null || true)
    [ -z "$foreign" ] || { echo "persistent state is not owned by the installing user: $foreign (fix ownership before rerunning)" >&2; return 1; }
}

compose() {
    docker compose --project-name curio --env-file "$config_file" --file "$app_root/current/compose.yaml" "$@"
}

rehearse() {
    # Use the candidate's own Python and migrations. Only the private copy is writable.
    docker run --rm --pull never --network none -i --user "$(id -u):$(id -g)" \
        -v "${snapshot:-$data_root}:/previous:ro" -e RESOLVER_FF1_ROOT=/previous/ff1 "$image" python - "$version" <<'PY'
import shutil, sys, tempfile
from importlib.metadata import version
from pathlib import Path
from resolver import ff1, inventory
from resolver.database import library_engine

if version('content-resolver') != sys.argv[1]:
    sys.exit('Image version does not match the appliance release')
with tempfile.TemporaryDirectory() as tmp:
    # A cold WAL database may need to create shared memory when first opened.
    for name in ('library.sqlite3', 'library.sqlite3-wal', 'library.sqlite3-journal'):
        source = Path('/previous/media') / name
        if source.exists():
            shutil.copyfile(source, Path(tmp) / name)
    inventory.list_accounts(tmp)
    with library_engine(Path(tmp)).connect() as db:
        if db.exec_driver_sql('PRAGMA integrity_check').scalar_one() != 'ok':
            sys.exit('Library integrity check failed')
    if ff1.state() not in ('paired', 'unpaired'):
        sys.exit('Cannot read FF1 state')
PY
}

snapshot_resolver() {
    entries=$(cd "$data_root" && ls -d media ff1 overrides.toml favorites.json 2>/dev/null) || true
    # Fail before stopping anything: a copy that fills the disk also starves Kubo and AR.IO.
    need=$(cd "$data_root" && du -skc $entries | awk 'END {print $1}')
    free=$(df -Pk "$app_root" | awk 'NR == 2 {print $4}')
    # Across filesystems a rollback cannot rename: it also copies the failed state out.
    [ "$(stat -c %d "$app_root" 2>/dev/null)" = "$(stat -c %d "$data_root" 2>/dev/null)" ] || need=$((need * 2))
    [ "$free" -gt "$need" ] || fail "the pre-upgrade backup needs $need kB but $app_root has $free kB free; prune $app_root/backups"
    stopped=1
    compose stop resolver || return 1
    mkdir -p "$app_root/backups" || return 1
    snapshot=$(mktemp -d "$app_root/backups/pre-$version-XXXXXX") || return 1
    # Made now, while there is space, so that a rollback only renames.
    mkdir "$snapshot/failed" || return 1
    printf '%s\n' "$prior_release" >"$snapshot/previous-release" || return 1
    for entry in $entries; do
        cp -a "$data_root/$entry" "$snapshot/" || return 1
    done
    echo "Resolver backup: $snapshot"
}

# Renames need no free space on one filesystem. The failed release's state
# stays in the backup for diagnosis.
restore_state() {
    for entry in media ff1 overrides.toml favorites.json; do
        [ -e "$snapshot/$entry" ] || continue
        if [ -e "$data_root/$entry" ]; then mv "$data_root/$entry" "$snapshot/failed/" || return 1; fi
        mv "$snapshot/$entry" "$data_root/" || return 1
    done
}

rollback() {
    echo "curio install: rolling back; diagnostics of the failed deployment follow:" >&2
    compose ps --all >&2 || true
    compose logs --no-color --tail 50 >&2 || true
    if [ -z "$prior_release" ]; then
        # Do not report a failed first deploy as installed.
        compose down --remove-orphans >&2 || true
        rm -f "$app_root/current"
        return
    fi
    compose stop resolver >&2 || fail "cannot stop the resolver; rerun the installer to finish the rollback"
    restore_state || fail "cannot restore state from $snapshot; the resolver is stopped. Fix the error above and rerun the installer to finish the rollback"
    echo "curio install: restoring previous release $prior_release" >&2
    switch_current "$prior_release" || fail "cannot switch back to $prior_release; rerun the installer to finish the rollback"
    rm -f "$pending"
    compose up -d --no-build --wait --wait-timeout "$health_timeout" --remove-orphans >&2 || \
        echo "curio install: the previous release and its state are back, but it did not become healthy. If the disk is full, remove $snapshot/failed, then run: curio start" >&2
    # The failed build has no further use. Its state stays in the backup.
    [ -z "${built:-}" ] || docker image rm "$built" >/dev/null 2>&1 || true
}

# Every exit runs this. An attempt that never switched releases leaves no
# trace; one that did is rolled back.
finish() {
    status=$?
    trap - EXIT; trap '' HUP INT TERM
    case $phase in
        attempt)
            remove_tree "$stage" || true; remove_tree "$app_root/$release" || true
            [ -z "$snapshot" ] || remove_tree "$snapshot" || true
            [ -z "$built" ] || docker image rm "$built" >/dev/null 2>&1 || true
            [ -z "$stopped" ] || compose start resolver >&2 || echo "curio install: could not restart the resolver; run: curio start" >&2
            ;;
        switched) rollback;;
    esac
    exit "$status"
}

main() {
    [ "$(uname -s)" = Linux ] || fail "Curio can only be installed on Linux"
    health_timeout=${CURIO_HEALTH_TIMEOUT:-600}
    valid_uint "$health_timeout" && [ "$health_timeout" -gt 0 ] || fail "CURIO_HEALTH_TIMEOUT must be positive seconds"
    command -v docker >/dev/null 2>&1 || fail "a user-accessible Docker runtime is required"
    script_dir=$(CDPATH= cd "$(dirname "$0")" && pwd)
    source_root=$(CDPATH= cd "$script_dir/.." && pwd)
    # Compose stats the caller's working directory during validation. Run from
    # / so an inaccessible cwd (for example root's home under sudo -u) cannot
    # fail the install or its rollback. Every path below is absolute.
    cd /
    docker compose version >/dev/null 2>&1 || fail "Docker Compose plugin is required"
    docker info >/dev/null 2>&1 || fail "cannot access Docker as this user"
    data_home=${XDG_DATA_HOME:-"$HOME/.local/share"}; config_home=${XDG_CONFIG_HOME:-"$HOME/.config"}; bin_home=${XDG_BIN_HOME:-"$HOME/.local/bin"}
    # An explicitly configured environment file (as the curio wrapper passes
    # during update) must be reused, never silently replaced by a fresh
    # default-location install.
    config_file=${CURIO_ENV_FILE:-"$config_home/curio/curio.env"}
    config_dir=$(dirname "$config_file")
    [ -z "${CURIO_ENV_FILE:-}" ] || [ -f "$config_file" ] || fail "CURIO_ENV_FILE is set but $config_file does not exist"
    requested_app_root=${CURIO_APP_ROOT:-"$data_home/curio/app"}; requested_data_root=${CURIO_DATA_ROOT:-"$data_home/curio/state"}
    valid_root "$requested_app_root" || fail "CURIO_APP_ROOT must be a safe absolute non-root path"
    valid_root "$requested_data_root" || fail "CURIO_DATA_ROOT must be a safe absolute non-root path"
    umask 077; mkdir -p "$config_dir" "$bin_home"; chmod 700 "$config_dir"
    if [ -e "$config_file" ]; then
        [ -f "$config_file" ] || fail "$config_file is not a regular file"
        app_root=$(read_env "$config_file" CURIO_APP_ROOT); data_root=$(read_env "$config_file" CURIO_DATA_ROOT)
        [ -n "$app_root" ] && [ -n "$data_root" ] || fail "$config_file lacks CURIO_APP_ROOT or CURIO_DATA_ROOT"
        [ -z "${CURIO_APP_ROOT:-}" ] || [ "$requested_app_root" = "$app_root" ] || fail "CURIO_APP_ROOT differs from existing configuration; make an explicit migration instead"
        [ -z "${CURIO_DATA_ROOT:-}" ] || [ "$requested_data_root" = "$data_root" ] || fail "CURIO_DATA_ROOT differs from existing configuration; make an explicit migration instead"
    else
        app_root=$requested_app_root; data_root=$requested_data_root
        cat >"$config_file" <<EOF
CURIO_APP_ROOT=$app_root
CURIO_DATA_ROOT=$data_root
CURIO_HOST_UID=$(id -u)
CURIO_HOST_GID=$(id -g)
CURIO_IPFS_STORAGE_MAX=${CURIO_IPFS_STORAGE_MAX:-20GB}
CURIO_STATIC_CACHE_MAX_BYTES=${CURIO_STATIC_CACHE_MAX_BYTES:-1000000000}
CURIO_ARWEAVE_COLD_TIMEOUT=${CURIO_ARWEAVE_COLD_TIMEOUT:-300}
CURIO_PORT=${CURIO_PORT:-8090}
CURIO_PUBLIC_BASE_URL=${CURIO_PUBLIC_BASE_URL:-}
CURIO_TRUSTED_PROXY_CIDRS=${CURIO_TRUSTED_PROXY_CIDRS:-}
EOF
        chmod 600 "$config_file"
    fi
    valid_root "$app_root" && valid_root "$data_root" || fail "configured roots are unsafe"
    grep -q '^CURIO_HOST_UID=[0-9][0-9]*$' "$config_file" || fail "CURIO_HOST_UID is required"
    grep -q '^CURIO_HOST_GID=[0-9][0-9]*$' "$config_file" || fail "CURIO_HOST_GID is required"
    # Only the installer holding this lock may recover an interrupted upgrade.
    command -v flock >/dev/null || fail "flock (util-linux) is required"
    mkdir -p "$app_root"
    exec 9>"$app_root/install.lock"
    flock -n 9 || fail "another Curio installation is running"
    pending="$app_root/rollback-pending"
    if [ -L "$pending" ]; then
        snapshot=$(readlink "$pending")
        prior_release=$(cat "$snapshot/previous-release") || fail "$pending names an unreadable backup; restore the state by hand, then remove it"
        rollback
        fail "finished the rollback an earlier run left incomplete; rerun to upgrade"
    fi
    # Historical Redis/Envoy/retained directories are intentionally untouched.
    mkdir -p "$app_root/releases" "$data_root/ipfs" "$data_root/ar-io" "$data_root/media"
    chmod 700 "$data_root"; assert_state_owned || fail "persistent state ownership check failed"
    ensure_start_height "$data_root/ar-io/start-height.env"
    assert_state_owned || fail "persistent state ownership check failed"

    image=${CURIO_RESOLVER_IMAGE:-}
    if [ -n "$image" ]; then
        printf '%s' "$image" | grep -Eq '^[a-zA-Z0-9._:/-]+@sha256:[0-9a-f]{64}$' || fail "CURIO_RESOLVER_IMAGE must include an immutable @sha256 digest"
        version=$(awk -F: '/image: curio-resolver:/{print $3; exit}' "$script_dir/compose.yaml")
        docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
    else
        version=$(awk -F '"' '/^version = / {print $2; exit}' "$source_root/resolver/pyproject.toml")
    fi
    [ -n "$version" ] || fail "cannot determine package version"
    name="$version-$(date +%s)-$$"; release="releases/$name"; stage="$app_root/.stage-$$"
    phase=attempt; snapshot=; built=; stopped=
    trap finish EXIT; trap 'echo "curio install: interrupted" >&2; exit 130' HUP INT TERM
    mkdir "$stage"
    install -m 0755 "$script_dir/kubo-init.sh" "$script_dir/curio" "$stage/"
    printf '%s\n' "$version" >"$stage/VERSION"
    if [ -z "$image" ]; then
        install -m 0755 "$source_root/install.sh" "$stage/install.sh"
        # One tag per release: rebuilding a version must not replace the image
        # an earlier release of that version rolls back to.
        image="curio-resolver:$name"
        docker build -t "$image" "$source_root/resolver" || fail "resolver image build failed"
        built=$image
    fi
    sed "s|image: curio-resolver:.*|image: $image|" "$script_dir/compose.yaml" >"$stage/compose.yaml"
    docker compose --project-name curio --env-file "$config_file" --file "$stage/compose.yaml" config --quiet || fail "Compose configuration failed"
    prior_release=
    if [ -e "$app_root/current" ] || [ -L "$app_root/current" ]; then
        [ -L "$app_root/current" ] || fail "$app_root/current is not an installer-managed symlink"
        prior_release=$(readlink "$app_root/current")
        case "$prior_release" in releases/*) ;; *) fail "$app_root/current has an unsafe target";; esac
    fi
    if [ -n "$prior_release" ] && cmp -s "$stage/compose.yaml" "$app_root/current/compose.yaml" &&
        cmp -s "$stage/kubo-init.sh" "$app_root/current/kubo-init.sh" && cmp -s "$stage/curio" "$app_root/current/curio"; then
        compose up -d --no-build --wait --wait-timeout "$health_timeout"
        echo "Curio $version already installed and healthy."
        return
    fi
    mv "$stage" "$app_root/$release"
    if [ -n "$prior_release" ]; then snapshot_resolver || fail "resolver backup failed"; fi
    rehearse || fail "resolver rehearsal failed"
    # From here until the new release is healthy the upgrade is pending. This
    # run rolls it back on any exit; if it cannot, the marker makes the next
    # run do so instead of trusting a release with partly restored state.
    phase=switched
    [ -z "$snapshot" ] || ln -s "$snapshot" "$pending" || fail "cannot record the pending upgrade"
    switch_current "$release" || fail "release switch failed"
    echo "Waiting up to ${health_timeout}s for all Curio services..."
    # Remove services absent from this release (for example, the former
    # Redis/Envoy/retained graph). A rollback starts the prior graph again.
    compose up -d --no-build --wait --wait-timeout "$health_timeout" --remove-orphans || fail "Compose start or health check failed"
    assert_state_owned || fail "persistent state ownership check failed after start"
    rm -f "$pending"; phase=done
    [ -z "$snapshot" ] || rmdir "$snapshot/failed" || true
    install -m 0755 "$script_dir/curio" "$bin_home/curio"
    port=$(read_env "$config_file" CURIO_PORT); [ -n "$port" ] || port=8090
    echo "Curio $version installed and healthy. Add $bin_home to PATH, then run: curio status"
    echo "Agent access (MCP): http://<host>:$port/mcp"
}
[ "${CURIO_INSTALL_SH_SOURCE_ONLY:-0}" = 1 ] || main "$@"
