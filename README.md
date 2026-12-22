<h1>Curio</h1>


<h3>A preservation and delivery appliance for digital art.</h3>
<img src="docs/flatiron.jpg" align="right" width="475" alt="Flatiron by David Michael, © 2023. All rights reserved.">

<p>Curio solves the gap between having a reference to a digital artwork and being
able to display that artwork reliably in the future.</p>
<p>Digital art is often scattered across IPFS, Arweave, ordinary web servers,
metadata documents, and local files. These sources can be difficult for media
players to resolve, dependent on third-party infrastructure, or vulnerable to
link rot. Curio resolves each reference to its final media, stores it locally,
and makes it reliably available to players through one URL space on your own
server. It uses Kubo for IPFS, AR.IO Core for Arweave, and a local static store
for ordinary files.</p>

<br clear="left">



## Install

<img src="docs/pine64-sbc.png" align="left" width="360" alt="Pine64 single-board computer">

Curio needs Linux, Docker Engine, the Docker Compose plugin and `flock` (util-linux).
Keep port 8090 on a trusted network. Anyone who can reach it can change your
library and control a paired FF1 without signing in.

If your distributor provides a prebuilt image, use the [runtime bundle](docs/appliance.md#install-a-prebuilt-image).
To build from a source release instead, run as the user who will operate Curio:

```bash
curl -fsSL https://github.com/dmichael/curio/releases/latest/download/install.sh | sh
```

The bootstrap downloads an immutable release archive and verifies its SHA-256
checksum before installing it. Installation uses per-user XDG paths and does
not call `sudo`.

```bash
curio status
curio health
curio logs resolver --follow
```

Configuration defaults to `~/.config/curio/curio.env`; state defaults to
`~/.local/share/curio/state`.

<br clear="left">

## Connect your agent

Curio is agent-driven. Its first-class [Model Context
Protocol](https://modelcontextprotocol.io/) (MCP) server is available at
`http://<host>:8090/mcp` using streamable HTTP. It lets an agent browse wallet
inventories, resolve and look up works, seed a collection, manage favorites and
provenance overrides, inspect library health, and produce DP-1 playlists.
Binary file uploads remain REST-only (`multipart POST /resolve`).

Register it with Claude Code:

```bash
claude mcp add --transport http curio http://<host>:8090/mcp
```

Any other MCP-capable tool — Codex, OpenCode, Gemini, Cursor, and the rest —
registers the same streamable-HTTP URL through its own configuration. The MCP
tool surface is `resolve`, `lookup`, `wallet_tokens`, `seed_wallet`,
`seed_status`, `list_overrides`, `add_override`, `remove_override`,
`list_favorites`, `add_favorite`, `remove_favorite`, `dp1_playlist`,
`library_status`, and the [FF1 controls](docs/dp1-players.md#pair-an-ff1-through-mcp).
Use the appliance's LAN IP when connecting from Amp:

```bash
amp mcp add curio http://<lan-ip>:8090/mcp
```

No FF1 is required. Once paired, **any client with access to Curio's MCP
endpoint can control the display**. Keep the appliance on a trusted network.

## Remember public accounts

Use `add_evm_accounts` with a public address or ENS name and an explicit list
of chains, for example `{"ref":"alice.eth","chains":["ethereum","base"]}`.
Curio saves the Ethereum address on each selected chain and keeps the name
separate from the label. A changed ENS record never redirects saved accounts.
Base supports registration only. `wallet_tokens` discovers Ethereum and Tezos holdings.

Use `add_account` for a single CAIP-10 ID. `list_accounts` returns the saved
IDs, labels, chains, addresses and ENS names. `update_account` changes the label
(`null` clears it). `remove_account` forgets the entry without deleting media.
Adding the same ID again preserves its label. The registry lives in `library.sqlite3`.
No wallet connection, proof of control, automatic sync or download is involved.

Curio uses [CAIP-2](https://chainagnostic.org/CAIPs/caip-2) chain IDs and
[CAIP-10](https://chainagnostic.org/CAIPs/caip-10) account IDs to distinguish
the same address on different networks. Curio lowercases Ethereum (`eip155:1`)
and Base (`eip155:8453`) addresses and preserves case for Tezos mainnet
(`tezos:NetXdQprcVkpaWU:` followed by a tz1, tz2, tz3 or KT1 address).
Both base standards are final; the [Tezos chain profile](https://namespaces.chainagnostic.org/tezos/caip2)
is a draft.

## Browse a saved Ethereum or Tezos inventory

Call `refresh_account` with a registered `account_id`. Curio reads all pages
before replacing the previous holdings list. Ethereum uses Blockscout for
discovery and reads metadata from contract URIs. Tezos uses TzKT's positive
FA2 balances and inline metadata (`metadata_source="indexer"`). Keep the exact
case of Tezos addresses and KT1 contracts. `holdings_at` is
the time the scan completed, not a guarantee that every page came from the same
block. A null timestamp means no scan has completed. Curio resumes interrupted
work on startup: an incomplete scan restarts, while metadata reads resume at
the missing tokens. A failed scan leaves the previous list intact.

An indexer can answer successfully with no rows, so one empty scan never clears
saved holdings. Curio keeps the list and `holdings_at` and sets `refresh_phase`
to `empty_unconfirmed`. Call `refresh_account` again to confirm: if that scan is
also empty, the inventory is cleared. Any other result, including a failed or
interrupted scan, discards the pending confirmation. An account with no saved
holdings needs no confirmation.

`account_tokens` shows art by default. Use `classification="all"` for the full
inventory, or `classification="unreviewed"` with `limit=1` to review the next
token. Call `classify_token` with its account ID, contract and token ID to save
`art`, `non_art` (legitimate but not art) or `spam`. Set `unreviewed` to undo.
Decisions follow the token across local accounts, even after account removal.
Reviewing does not download media or change favorites.

`account_tokens` searches locally by `q` (title, description or collection) or `contract`.
`collection_name` comes from the holdings index, never as a substitute for a title.
`metadata_issue` distinguishes `token_uri_unavailable` (no URI obtained from the
contract) from `metadata_unreadable` (the metadata could not be fetched or parsed).
An unreadable document's `token_uri` is a metadata pointer, not a media reference.
Pass `next_offset` as `offset` for the next page. `metadata_missing` counts
unread tokens across the account. Ethereum retries those and new tokens only.
Tezos refreshes metadata with balances and keeps the last successful read if
TzKT omits metadata on a later scan. Tezos rows have no `collection_name` or
`token_uri`; `metadata_unreadable` there means TzKT returned no usable metadata.
`metadata_at` dates each successful read. Use `wallet_tokens` for current
metadata: a contract or the content behind its URL can change. Inline artwork
and long URLs are omitted. A catalogue match is by primary reference only.
Refresh does not preserve media. Removing an account clears its inventory.

`creator_credits` lists who a Tezos token's own metadata credits: its TZIP-21
`creators`, then `authors`, up to 20 entries. Curio never substitutes the holder
or the first minter. Each credit has an `address`, a `name` and a `name_source`.
`tzkt_alias` is TzKT's off-chain label for that account, read in batches during
`refresh_account` and saved, so browsing stays local. `token_metadata` is a name
the metadata wrote in place of an address. Neither is a verified artist credit,
and Curio has no source for one. A null `name` means TzKT has no alias for the
address or could not be asked. An empty list means the metadata credits nobody.
`creator_credits` is null on Ethereum, which has no creator source, and on Tezos
rows saved before Curio recorded credits, until the next refresh.
`wallet_tokens` returns the same field with current aliases.

Alias lookup is best-effort. If TzKT's accounts API is unreachable or answers
unusably, the scan and `wallet_tokens` still succeed with every credited
address, names from the batches that answered, and null names for the rest. A
previously saved alias is not carried over, so those names return on the next
successful refresh. A holdings failure still fails the scan and leaves the
previous list intact.

## Open Curio in a browser

The installed appliance serves Curio's minimal web interface at
`http://<curio-host>:8090/`. Enter an artwork URI and select **Resolve** to
preview it. Preview media may use Curio's evictable caches but is not added to
the durable library. Select **Save to Curio** before resolving to store it with
the same semantics as the REST and MCP APIs. Both paths open the result at
`/display`.

## What your agent can do

Give Curio an artwork reference, a wallet, or a local file. It follows metadata
to final media and keeps the result on the appliance:

| Source | Curio retains it as |
|---|---|
| IPFS URI, path, or gateway URL | A recursive Kubo pin, served from Curio |
| Arweave transaction or manifest path | Content warmed in the appliance's AR.IO Core, served from Curio |
| HTTP or `data:` media, metadata, or an uploaded file | A SHA-256-addressed local object |
| Verse artwork page or `/items/` URL | On-chain token metadata first; page scraping only as a fallback |

It can inventory Ethereum and Tezos wallets, seed a collection in the
background, record favorites and disclosed replacement provenance, and report
what the appliance holds. Runtime HTML is retained as its primary artifact but
is marked `live-dependent` when it still needs uncaptured network resources.

Curio also emits unsigned [DP-1](https://github.com/display-protocol/dp1)
playlists for catalogued works. To sign and send one directly to a paired FF1,
use `ff1_display`; see [DP-1 player operation](docs/dp1-players.md).

## REST and appliance details

MCP is the normal control surface. REST exists for integrations, browser use,
and multipart file uploads; its complete schema is served by the appliance at
`/docs` and `/openapi.json`.

Curio runs the resolver, Kubo, and AR.IO Core. Port 8090 is its public HTTP
origin; Kubo's peer port 4001 is also published for IPFS traffic. Curio has no
user authentication and belongs on a trusted household or studio network, not
the public internet. Back up `curio.env` and the state directory.

For architecture, trust boundaries, appliance operations, and security, see
[the design](docs/design.md), [appliance notes](docs/appliance.md), and the
[security policy](SECURITY.md).

Curio is available under the [MIT License](LICENSE). Third-party components
retain their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
