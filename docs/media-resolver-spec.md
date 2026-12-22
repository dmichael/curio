# Curio media behavior

This document describes the product Curio implements today.

## Store

`POST /resolve` accepts either a media reference or a multipart file. A
successful request resolves and stores the final playable artifact, then returns
its submitted reference, final source identity, media URL, and status.

Reference request:

```http
POST /resolve?ref=ipfs://bafy.../artwork
```

JSON and multipart bodies are also accepted:

```json
{"ref":"https://example.com/token/42.json"}
```

```text
file=@master.mp4
```

Status is one of:

- `ready`: stored and playable through Curio;
- `live-dependent`: the primary HTML artifact is stored, but uncaptured network
  dependencies may remain. IPFS and Arweave HTML whose markup declares only
  relative references audits as fully stored and reports `ready` instead;
- `failed`: Curio could not complete the request.

Failed submissions are not registered for playback.

## Play

`GET /resolve?ref=...` looks up a previously successful submission. It redirects
to the recorded source-native path or returns 404 when the reference is unknown.
GET performs no external resolution and expresses no new storage intent.

Equivalent IPFS and Arweave gateway spellings share a lookup key. Ordinary HTTP
URIs remain distinct identities. Multiple HTTP URIs may point to one deduplicated
SHA-256 object without becoming the same reference.

## Browser preview and display

`GET /` serves a minimal web form. Its Resolve action previews by default:
Curio resolves the submitted URI without creating a durable resolution record,
pinning IPFS, or promoting static media to stored status. Preview may populate
evictable local and gateway caches. Selecting **Save to Curio** gives the action
the same durable semantics as `POST /resolve`.

Both paths redirect to `GET /display?uri=...`, which accepts only same-origin
Curio playback routes and renders one work according to its HTTP Content-Type.
The display GET performs no resolution or storage.

## Reference adapters

POST resolution recognizes:

- IPFS URIs, `/ipfs/` paths, and gateway URLs;
- Arweave transactions and manifest paths;
- HTTP media and JSON metadata;
- `data:` metadata and media;
- small UnixFS directory wrappers;
- Verse artwork pages and /items/ URLs.

Metadata and wrappers are followed to the selected final artifact. Overrides
are checked during recursion and substitutions are disclosed in the POST
response.

Verse references resolve chain-first, in two shapes:

- Artwork pages (`verse.works/artworks/<id>`) have their contract address and
  token id read from the page's embedded JSON.
- `verse.works/items/ethereum/<contract>/<tokenId>` already names its chain
  coordinates in the URL, so no page scrape is needed to find them. Only the
  `ethereum` chain segment is recognized today; any other chain segment, a
  malformed address, or a non-numeric token id is not treated as a Verse
  chain reference at all and falls through to ordinary HTTP handling.

Either way, an ERC-721 `tokenURI` (or ERC-1155 `uri`) call over
`RESOLVER_ETH_RPC_URL` fetches the canonical metadata, resolved like any
other metadata reference. Only when on-chain resolution is impossible — no
coordinates found, RPC disabled or unreachable, or the chain-found metadata
unreachable — does it fall back to scraping a page directly (embedded
`tokenUri` / `iframeUrl` / `og:image`). An artwork page always has one to try;
an /items/ URL only has the /items/ page itself, and only if it actually
yields something — otherwise resolution fails with a note naming the
on-chain coordinates that were tried. A chain-found canonical ref that turns
out to be dead is always disclosed in the response `note`, even when a
scrape fallback is what actually plays.

## Source-native storage

| Final source | Storage action | Playback path |
|---|---|---|
| IPFS | Pin the CID root in Kubo | `/ipfs/<cid>/<path>` |
| Arweave | Fully fetch and verify through the persistent AR.IO Core | `/arweave/<txid>/<path>` |
| HTTP, `data:`, upload | Store by SHA-256 in Curio | `/media/<id>` |

Curio does not automatically add ordinary files to IPFS. AR.IO storage is local
appliance state, not a claim of new Arweave-network replication.

## Batch storage

`POST /seed?ref=...` discovers wallet or contract media and stores final
artifacts on their source-native planes. Seed jobs run in the background and are
polled through `GET /seed/<job-id>`.

## Replacements

An override can map a dead reference to an operator-selected replacement. Every
substituted POST response identifies the substitution and its provenance status:

- `canonical-recovered`
- `captured-original`
- `operator-attested`
- `alternate-master`

## Origin and access

Curio has one public HTTP origin for REST, MCP, static media, IPFS, and Arweave.
Internal Kubo and AR.IO addresses are never returned to clients.

Curio is intended for a trusted household or studio network and has no user
authentication. `CURIO_PUBLIC_BASE_URL` can set an explicit origin. Forwarded
headers are accepted only from an immediate proxy listed in
`CURIO_TRUSTED_PROXY_CIDRS`.

## Wallet discovery

Curio uses Blockscout and BENS for Ethereum holding discovery and contract/token
coordinates. It reads each coordinate's current ERC-721 `tokenURI` or ERC-1155
`uri` through Ethereum RPC and resolves that metadata source-natively.
Blockscout's inline metadata is an explicitly labeled fallback only when the
contract call is impossible; it is never authoritative after a chain URI is
found. Wallet token records disclose `token_uri` and `metadata_source`.

Tezos mainnet inventory and indexed metadata come from TzKT. Wallet results are
discovery data, not proof of authorship, authenticity, or ownership history.
Tezos records list `creator_credits`: the addresses or names in the token's own
`creators` and `authors` metadata, never the holder or first minter. A credited
address may carry TzKT's account alias, labeled `tzkt_alias`. An alias is an
indexer's label, not a verified artist credit. Alias lookup is best-effort: its
failure leaves names null and never fails discovery or an inventory refresh.
