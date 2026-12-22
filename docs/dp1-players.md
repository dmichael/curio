# DP-1 players

[DP-1](https://github.com/display-protocol/dp1) is the open playlist format
spoken by DP-1 players such as the Feral File FF1. Curio can control one
paired FF1 directly or export unsigned playlists for other players.

## Pair an FF1 through MCP

The resolver image includes `ff-cli` and `ffprobe`. No extra container, port,
or desktop pairing is required. Use an FF1 with secure control and an existing
owner. Keep MCP on a trusted network: all its callers share Curio's controller.

1. Connect to `/mcp` using Curio's LAN IP. Ask the agent to call `ff1_pair`
   with the `device_id` from Device Information and `address` (the FF1's private
   IPv4 address, without a port). Reserve the addresses on your router.
2. Open the approval link on the owner's phone, or paste the code into **Add
   controller** in the Feral File app. Select **Can display** for **Curio**.
   Pairing needs internet and expires after ten minutes. No owner access is needed.
3. Check `ff1_status` after approval. The appliance saves its own controller and
   playlist signing keys under `/state/ff1`, outside the media catalogue. Keep
   that directory private. To replace a paired device, revoke Curio in the app,
   stop the resolver, move the `ff1` directory aside securely, and restart it.
4. For a single image or video, pass the original `primary_ref` directly in
   `ff1_display`'s `refs`. Curio uses the stored route if available, otherwise
   it previews the media without pinning or cataloguing it. Use `resolve` only
   for explicit preservation. HTML and multi-item playlists still require
   catalogued refs. Optionally supply `title`, `duration`
   (seconds per work), and `orientation` (`auto`, `keep`, `portrait` or
   `landscape`). Auto only rotates a single image or video with known aspect.
   Check `presented` and the playlist ID with `ff1_status` if still loading.
   See the [LAN permission](#ff-os-325-blocks-local-artwork-sources-by-default)
   if the FF1 accepts the playlist but never fetches it.

Use `ff1_rotate`, `ff1_volume`, `ff1_sleep`, `ff1_wake` and `ff1_schedule` for
device controls. MCP does not expose SSH, firmware updates or owner management.

`ff1_status(check_updates=true)` checks npm for a newer CLI without installing
it. Ordinary status checks skip npm. Curio upgrades replace the bundled CLI
and retain pairing state. To update the pin, run `npm install --prefix resolver/ff1
--save-exact --package-lock-only --ignore-scripts @feralfile/cli@latest` from
the repository root. Review the lockfile and verify pairing, signing and device
status in the new image before releasing it.

## Export an unsigned playlist

```bash
curl -X POST 'http://<host>:8090/playlist/dp1' \
  -H 'Content-Type: application/json' \
  -d '{"refs": ["ipfs://bafy.../artwork"]}' > playlist.json
```

The `dp1_playlist` MCP tool takes the same `refs` (plus optional `title` and
`duration`) and returns the same playlist. Either way, every ref must already
be resolved and playable in Curio.

Install Feral File's official CLI locally (Node.js 22 or newer), then validate,
sign, and play the result:

```bash
npm install -g @feralfile/cli
ff-cli config validate
ff-cli validate playlist.json
ff-cli sign playlist.json
ff-cli play playlist.json --device <device>
```

Video and audio items get `display.loop: true`: on DP-1 players, a work
reaching `ended` triggers a playlist-advance reload, so looping a lone
time-based work natively is what keeps it seamless.

## The playlist inherits the address you asked from

Curio builds each `items[].source` from the host of your request. Ask through
`<host>.local` and the playlist says `<host>.local`. Ask through an IP address
and it says that address. The URL is self-describing: it always names a real
route back to Curio, from where you asked.

The player is somewhere else. **An FF1 must resolve and reach the host in
`items[].source` by itself**, and current FF1 firmware does not resolve mDNS
`.local` names. A playlist built over `.local` still validates, still signs,
and `ff-cli play` still reports success. The device then fetches nothing and
the screen does not change. No step in the DP-1 path reports this.

Read the source before you play:

```bash
jq -r '.items[].source' playlist.json
```

If that host is a name the player cannot resolve, request the playlist again
through an address the player can reach. Prefer an address that does not move.
A DHCP address belongs to one network interface and goes away with it, so a
playlist that holds one can stop working later for a reason no error explains.

To make every playlist name one fixed address, whatever the request used, set
`CURIO_PUBLIC_BASE_URL` — see [appliance.md](appliance.md).

## FF OS 3.2.5 blocks local artwork sources by default

An FF1 can accept a signed playlist over the LAN while the player itself
cannot fetch the image. If the screen says `loading failed`, compare Curio's
request log with the paired device's playback status (ff-cli 4.7.1):

```bash
ff-cli device status --json | jq '.playerStatus | {
  title: .playlist.title, renderer: .runtime.renderer,
  presented: .runtime.presented, recovery: .runtime.recovery
}'
```

If the source works from another computer but Curio sees no request from
the FF1, check the player's [artwork permissions](https://github.com/feral-file/ffos-user/blob/v3.2.5/components/feral-display/protocol/README.md#L480-L507).
The `localNetwork` permission defaults to `false`. **Enabling it gives all
online artworks on the device access to LAN destinations**, not just Curio.
Get the owner's approval before changing it.

On FF OS 3.2.5, use temporary owner SSH access to inspect
`~/.state/player/global-policy.json` as `feralfile`. Record the previous
value, change only `localNetwork` to `true`, then run
`systemctl --user restart chromium-kiosk.service`. This interrupts playback
and reloads the saved playlist. Close SSH afterward. To undo the change,
restore the previous value and restart the same service.

Confirm that Curio received a media GET from the FF1 and the expected work
reached `presented`. The offline downloader has a separate restriction on
private addresses. `ff-cli download` is not a test of live playback.

## Match the display orientation

For a single image or video, reconcile the media's actual dimensions with the
FF1 before calling `ff-cli play`. This is an operator/agent concern rather than
part of DP-1 or Curio's storage model.

Read the first item's source and inspect its pixel dimensions locally:

```bash
source=$(jq -r '.items[0].source' playlist.json)
ffprobe -v error -select_streams v:0 \
  -show_entries stream=width,height:stream_side_data=rotation \
  -of json "$source"
```

Account for a 90° or 270° rotation tag when present. Width less than height is
portrait; width greater than height is landscape. Then query the FF1's local
control API:

```bash
curl -fsS 'http://<ff1-host>:1111/api/cast' \
  -H 'Content-Type: application/json' \
  -d '{"command":"getDeviceStatus","request":null}' | jq .screenRotation
```

Target the upright plain state, `portrait` or `landscape`; a matching
`*Reverse` state has the right aspect but is upside down. Choose the rotation
direction from the current state:

| Current state | Target portrait | Target landscape |
|---|---|---|
| `portrait` | no change | clockwise once |
| `portraitReverse` | rotate twice | counter-clockwise once |
| `landscape` | counter-clockwise once | no change |
| `landscapeReverse` | clockwise once | rotate twice |

Send one relative rotation with `clockwise` set to `true` or `false`, repeating
it for a two-rotation correction, then query status again:

```bash
curl -fsS 'http://<ff1-host>:1111/api/cast' \
  -H 'Content-Type: application/json' \
  -d '{"command":"rotate","request":{"clockwise":false}}'
```

Do not auto-rotate for square media, HTML/runtime works, mixed-orientation
playlists, or an inconclusive probe. An orientation explicitly requested by the
operator takes precedence. Enrolled devices can require signed commands.
Use `ff1_rotate` or a paired `ff-cli device rotate --counterclockwise` for
the counter-clockwise example above on those devices.
