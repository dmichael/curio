# Agent Instructions

## Worktrees

Create temporary Git worktrees under `/tmp`, never as sibling directories under
`~/projects`. Remove temporary worktrees when the task is complete unless the
user explicitly asks to retain them.

## Validation

Follow the checks in [CONTRIBUTING.md](CONTRIBUTING.md). Installer or Compose
changes must also be exercised in a disposable Linux VM.

## Live Curio appliance is mandatory for artwork operations

All requests to find, choose, resolve, inspect, display, or play an artwork must
source the work from the user's existing live Curio appliance. Never start a
resolver, development server, container, Compose stack, or any other Curio
service to fulfill such a request. A newly started service has none of the
user's catalogue, stored media, appliance state, or works and is never a valid
substitute.

Do not bypass the live appliance by querying wallet indexers, gateways, or other
public discovery services directly. Wallet discovery is not catalogue or
playback state. If the live appliance address is not known or cannot be reached,
stop and ask the user for its URL; do not manufacture a local environment or
continue with a substitute data source.

## Curio-driven FF1 playback

Follow [docs/dp1-players.md](docs/dp1-players.md) when sending Curio playlists to
an FF1. Before playing a single image or video, compare its actual pixel
dimensions with the device's current `screenRotation`. For unambiguous media,
target the upright `portrait` or `landscape` state, not its `Reverse` variant.
Choose clockwise versus counter-clockwise to reach that state; if the aspect
already matches but the state is reversed, rotate twice. Do not infer an
orientation for square media, HTML/runtime works, mixed-orientation playlists,
or failed probes. An orientation stated by the user always wins.
