# Appliance

Curio installs as the current Linux user. Docker Engine, the Compose plugin and
`flock` (util-linux) must work for that user. The installer does not use `sudo`, install
Docker, or alter firewall and network settings.

## Files

Defaults follow XDG paths:

```text
~/.config/curio/curio.env             configuration
~/.local/share/curio/app/releases/    installed application copies
~/.local/share/curio/app/current      active release symlink
~/.local/share/curio/state/           persistent state
~/.local/bin/curio                    operator command
```

Set `CURIO_APP_ROOT` or `CURIO_DATA_ROOT` before the first install to use other
absolute, non-root paths.

## Services

The Compose file runs three services:

| Service | Purpose |
|---|---|
| `resolver` | REST, MCP, static media, and the public media routes |
| `kubo` | IPFS fetch, serving, pinning, and peer traffic |
| `ar-io-core` | Arweave fetch, persistent cache, and serving |

AR.IO Core uses embedded LMDB and talks directly to Arweave nodes and gateways.
It fetches works by ID on demand without following the chain. It does not need
Redis, Envoy, or Observer. Automatic content cleanup is disabled.

Kubo announces the roots of pinned works rather than every block. This reduces
network and CPU use on small boards. Peers can still fetch blocks from Curio,
but may not discover it when searching for an individual block.

## Ports

The resolver publishes port 8090 by default. This is the only public HTTP
origin. Kubo publishes port 4001 over TCP and UDP for IPFS peers. Kubo's HTTP
ports and AR.IO Core are private to Compose.

## Installation and updates

### Install a prebuilt image

Get `curio-runtime.tar.gz`, its checksum and the matching resolver image digest
from your distributor. The host needs access to the image registry, but no Git
checkout, Python, Ansible or build tools. In an empty directory, run:

```bash
sha256sum -c curio-runtime.tar.gz.sha256
tar -xzf curio-runtime.tar.gz
CURIO_RESOLVER_IMAGE='registry.example/curio-resolver@sha256:<digest>' ./appliance/install.sh
```

Replace the example with the full image reference. The installer pulls it if
missing and pins it in the installed Compose file. Repeat with the next bundle
and digest to upgrade. `curio update` is for source releases only. Running the
same bundle and image again checks service health without switching releases.

### Prepare a runtime bundle

On a builder, use a matching release tag and checkout. For example, to publish
to your own registry for an ARM64 host:

```bash
version=0.11.1
./scripts/package-release.sh "v$version"
docker buildx build --platform linux/arm64 --push -t "registry.example/curio-resolver:$version" resolver
```

Distribute the image digest reported by Buildx with `dist/curio-runtime.tar.gz`
and `dist/curio-runtime.tar.gz.sha256`. For a separate publishing host, replace
`--push` with `--load` and use `docker save -o curio.tar IMAGE` to transfer the
image. Use the digest of the manifest actually published to the registry.

### Build locally from source

From a checkout:

```bash
./appliance/install.sh
```

The installer builds the resolver image, writes a new application directory,
switches the `current` symlink, and waits for all three services. Each install
builds its own `curio-resolver:<version>-<id>` image, so reinstalling a version
never replaces the image an earlier release runs.

### Upgrades and rollback

Both paths upgrade the same way. The installer checks that `$CURIO_APP_ROOT`
has room, stops the resolver, and copies its media, database, FF1 state,
favorites and overrides to `$CURIO_APP_ROOT/backups/pre-<version>-<id>`. It then
tests the new image's migrations against a private copy of the database, without
network access. If the space check, the backup or the test fails, or the
installer is interrupted, it removes the new release and the backup and restarts
the resolver on the old release.

If the new release does not become healthy, the installer puts the backed-up
state back, switches to the previous release and starts it. It restores by
renaming, which needs no free space when both roots are on one filesystem. The
failed release's state stays in the backup under `failed/`. IPFS and AR.IO data
stay in place. If the failed release filled the disk, the previous release
cannot become healthy until you remove that `failed/` directory and run
`curio start`.

If a rollback cannot finish, or the installer is killed mid-upgrade, the
resolver may be left stopped and `$CURIO_APP_ROOT/rollback-pending` names the
backup. Fix the reported error and rerun the installer. That run finishes the
rollback and exits with an error; run it once more to upgrade.

Every successful upgrade keeps its backup, a full copy of `media`, and source
installs keep one image per release. Remove old backups, release directories
and images by hand. Never remove the backup that `rollback-pending` names or
the image of the current release.

At startup the resolver runs Alembic upgrades on `library.sqlite3` before serving
requests. For an existing library it first saves a database snapshot beside it
as `library.sqlite3.before-<target revision>.bak`. Allow room for another copy
of the database. The snapshot contains catalogue and account records, not media
files. A failed migration rolls back and stops startup, and the installer then
restores its own backup. Switching releases by hand does not undo a schema
change. Keep a full cold backup before updating: the installer's backup does
not cover IPFS or AR.IO data.

The operator command supports:

```text
curio status
curio health
curio logs resolver --follow
curio version
curio update --check
curio update
curio update --version vX.Y.Z
```

For mirrors and local qualification, `CURIO_RELEASE_BASE_URL` sets the release root (the equivalent of
`https://github.com/dmichael/curio/releases`). Latest-mode installation reads
`latest/download/VERSION`, validates it, then fetches assets from the immutable
`download/<version>` path.

## Configuration

Common settings in `curio.env` include:

```text
CURIO_PORT=8090
CURIO_IPFS_STORAGE_MAX=20GB
CURIO_STATIC_CACHE_MAX_BYTES=1000000000
CURIO_ARWEAVE_COLD_TIMEOUT=300
CURIO_PUBLIC_BASE_URL=
CURIO_TRUSTED_PROXY_CIDRS=
```

`CURIO_PUBLIC_BASE_URL` is empty by default. Curio then builds every URL it
emits from the host of the incoming request, so the answer always names a route
back from where the request came. Set it when a consumer must always receive
one fixed address — most often a DP-1 player that cannot resolve the name the
agent used. See [dp1-players.md](dp1-players.md).

The installer also records the current user and group IDs. Curio has no user
authentication and should remain on a trusted network.

## When discovery fails but the library is healthy

Curio's operations split in two. Reporting library status, looking up a stored
reference, and serving stored media are local. Listing a wallet and resolving a
reference Curio has never seen need the internet.

If the local operations answer normally and every outbound one fails with a
connection error, the appliance has lost its route out. This is not a Curio
fault, and restarting Curio does not change it. Examine the host's routing
first.

A host with both a wired and a wireless interface can lose its route while both
interfaces still look configured. Losing carrier does not remove a route, and a
route metric only sets the order of routes — it never removes a broken one. So
traffic can keep selecting a dead interface while a working one stays idle.

## Backup

Stop Curio before a cold backup, then copy `curio.env` and the state directory.
The important state is Kubo's repository, AR.IO Core's data, static media,
resolution records, favorites, overrides, and the entire `ff1` directory if
paired. Keep that directory private: it contains the controller and playlist
signing keys. Restore it together with its pairing marker before starting Curio.

Old directories left by earlier development builds are not deleted during an
upgrade. Remove them manually only after confirming that the current Compose
file does not mount them.
