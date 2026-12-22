from __future__ import annotations

from typing import Any, Literal

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from . import ff1, inventory, operations
from .config import get_settings
from .favorites import FavoriteError, Favorites, get_favorites, list_resolved
from .health import gateway_health
from .library import library_status as _library_status
from .origin import effective_origin
from .overrides import OverrideError, OverrideRegistry, get_registry
from .seed import get_job, list_jobs, start_seed
from .wallets import EVM_CHAINS, list_wallet_tokens, parse_account_id, resolve_evm_account

_INSTRUCTIONS = (
    "Curio stores NFT media references and local files, then serves them "
    "from one origin. It has no user authentication: it is intended for a "
    "trusted household or studio network and must not be exposed directly "
    "to the public internet. Binary media upload is REST-only (multipart "
    "POST /resolve); media bytes are served on REST routes /media, /ipfs, "
    "/arweave.\n\n"
    "Ref spelling: every tool that takes a ref matches ANY spelling of the "
    "same content — ipfs://CID, /ipfs/CID, and IPFS gateway URLs are one "
    "identity; likewise ar://txid and arweave.net URLs. Ordinary HTTP URLs "
    "remain distinct identities.\n\n"
    "Wallet scopes (wallet_tokens and seed_wallet; ref is 0x…, name.eth, "
    "tz1…, or name.tez): 'held' lists holdings. 'published' (Tezos only) "
    "lists the works the wallet FIRST-MINTED — its published catalog. "
    "'created' (Tezos only) lists what the wallet AUTHORED — tokens "
    "crediting it in creators/authors metadata; the robust authorship "
    "index, since first-minter over-captures collected fxhash editions and "
    "under-captures collector-minted editions. Fully-burned created works "
    "are dropped unless include_burned=true — a work burned to nothing was "
    "destroyed on purpose. Ethereum has no keyless creator index, so both "
    "are Tezos-only. 'contract' lists every token of a literal 0x…/KT1… "
    "token-contract address, on either chain."
)

mcp = FastMCP(
    "curio",
    instructions=_INSTRUCTIONS,
    stateless_http=True,
    # app.py validates request-derived origins before this mounted transport.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_client: httpx.AsyncClient | None = None


def set_client(client: httpx.AsyncClient) -> None:
    global _client
    _client = client


def _require_client() -> httpx.AsyncClient:
    if _client is None:
        raise RuntimeError("Curio HTTP client not initialized")
    return _client


def _mcp_origin(ctx: Context | None = None) -> str:
    """Use the actual MCP HTTP request, falling back only out of transport."""
    if ctx is not None:
        try:
            request = ctx.request_context.request
            settings = get_settings()
            origin = effective_origin(request, settings.public_base_url, settings.trusted_proxy_cidrs)
            if origin is None:
                raise ValueError("invalid MCP Host")
            return origin
        except (AttributeError, ValueError):
            # HTTP traffic is rejected by app.py's Host guard before fallback.
            pass
    settings = get_settings()
    return settings.public_base_url.rstrip("/") or settings.ipfs_public_base.rstrip("/")


@mcp.tool()
async def resolve(ref: str, ctx: Context = None) -> dict[str, Any]:
    """Resolve and store an IPFS, Arweave, HTTP, `data:` metadata or media,
    or Verse reference (artwork page or /items/ URL).

    Verse URLs resolve chain-first: a tokenURI/uri call fetches the
    canonical metadata and its media is resolved recursively. Page scraping
    is only a fallback, and a chain-found-but-dead canonical ref is
    disclosed in `note` even when a scrape fallback plays instead.

    A successful response has status `ready` or `live-dependent`, plus the
    reference to pass to `lookup` or HTTP `GET /resolve?ref=...`. `failed`
    means Curio did not register the reference. `live-dependent` means the
    stored primary HTML artifact still relies on network resources Curio has
    not captured — never call such a runtime complete.
    """
    payload, _ = await operations.store_reference(
        ref, get_settings(), _require_client(), _mcp_origin(ctx)
    )
    return payload


@mcp.tool()
async def lookup(ref: str) -> dict[str, Any]:
    """Look up a reference Curio already stored, without submitting it.

    Unknown references answer {"found": false}; lookup never stores new
    media (use resolve for that). A found record's `playable` is false when
    the stored resolution failed, with `reason` explaining why. `media_type`
    tells you how to play it: `text/html` should be sent as a page
    (playback_method `send`); anything else plays directly (`play`).
    """
    record = operations.lookup_resolution(ref, get_settings())
    if record is None:
        return {"found": False}
    return {
        "found": True,
        "playable": record["playable"],
        "reason": record.get("reason"),
        "media_path": record["media_path"],
        "status": record["status"],
        "media_type": record.get("media_type"),
    }


@mcp.tool()
async def list_accounts() -> dict[str, Any]:
    """List saved accounts by chain. Group by ens_name when present. Base is registration-only."""
    accounts = inventory.list_accounts(get_settings().static_root)
    return {"count": len(accounts), "accounts": accounts}


@mcp.tool()
async def add_account(account_id: str, label: str | None = None) -> dict[str, Any]:
    """Remember one CAIP-10 ID on Ethereum, Base or Tezos. For ENS use add_evm_accounts.

    No ownership check, sync or downloads. Adding an existing account leaves its label alone.
    """
    chain, address = parse_account_id(account_id)
    added = inventory.add_accounts(get_settings().static_root, [chain], address, label)
    return {"account_id": f"{chain}:{address}", "added": bool(added)}


@mcp.tool()
async def add_evm_accounts(ref: str, chains: list[Literal["ethereum", "base"]],
                           label: str | None = None) -> dict[str, Any]:
    """Save a 0x address or the Ethereum address of an ENS name on only the requested chains.

    Ask which chains if unspecified. Repeating preserves labels. No ownership check or sync.
    """
    if not chains:
        raise ValueError("Choose at least one chain")
    ref = ref.strip().lower()
    settings = get_settings()
    address = (await resolve_evm_account(ref, settings, _require_client())).lower()
    ens_name = ref if ref.endswith(".eth") else None
    chain_ids = [EVM_CHAINS[c] for c in dict.fromkeys(chains)]
    added = inventory.add_accounts(settings.static_root, chain_ids, address, label, ens_name)
    return {"address": address, "added": added}


@mcp.tool()
async def update_account(account_id: str, label: str | None) -> dict[str, Any]:
    """Set a saved account's label by CAIP-10 ID from list_accounts. Pass null to clear it."""
    chain, address = parse_account_id(account_id)
    updated = inventory.update_account(get_settings().static_root, chain, address, label)
    return {"account_id": f"{chain}:{address}", "updated": updated}


@mcp.tool()
async def remove_account(account_id: str) -> dict[str, Any]:
    """Forget a CAIP-10 ID from list_accounts without deleting stored art."""
    chain, address = parse_account_id(account_id)
    removed = await inventory.remove_account(get_settings().static_root, chain, address)
    return {"account_id": f"{chain}:{address}", "removed": removed}


@mcp.tool()
async def refresh_account(account_id: str) -> dict[str, Any]:
    """Refresh registered Ethereum or Tezos holdings in the background.

    Use the CAIP-10 ID from list_accounts. Poll account_tokens. No artwork is preserved.
    """
    return inventory.refresh(account_id, get_settings(), _require_client())


Classification = Literal["art", "non_art", "spam", "unreviewed"]


@mcp.tool()
async def classify_token(account_id: str, contract: str, token_id: str,
                         classification: Classification) -> dict[str, Any]:
    """Save the collector's decision for a token from account_tokens across all local accounts.

    Use non_art for legitimate non-art tokens and unreviewed to undo. No media is fetched.
    """
    return inventory.classify(get_settings().static_root, account_id, contract,
                              token_id, classification)


@mcp.tool()
async def account_tokens(account_id: str, q: str = "", contract: str | None = None,
                         limit: int = 50, offset: int = 0,
                         classification: Literal[Classification, "all"] = "art") -> dict[str, Any]:
    """Browse classified art locally. Use classification='all' for the full Ethereum or Tezos inventory.

    Tezos metadata comes from TzKT (indexer). Preserve KT1 contract case.

    For review, request 'unreviewed' with limit=1 and offset=0 after each decision.
    For a fixed list follow next_offset. Total counts all holdings, regardless of filters.

    Search q matches title, description or indexed collection_name, even without a title.
    metadata_issue distinguishes an unavailable token URI from unreadable metadata.
    Null holdings_at means never refreshed. Metadata can be older than holdings.
    refresh_phase 'empty_unconfirmed' means the last scan found nothing and the saved
    holdings were kept. Call refresh_account again to clear them if the account is empty.
    Null catalogue_status means no matching reference, not proof
    of missing media. Use wallet_tokens for live metadata.

    creator_credits answers who made a Tezos work: the creators and authors its own metadata
    credits, never the holder or minter. Each credit has address, name and name_source.
    'tzkt_alias' is TzKT's label for that account and 'token_metadata' is a name written in the
    metadata. Neither is a verified artist credit, so say which one you are quoting. A null name
    means no name is known: give the address and do not substitute another name. An empty list
    means the metadata credits nobody. Null creator_credits means the token is on Ethereum, where
    Curio has no creator source, or was saved before credits were: call refresh_account.
    """
    return inventory.browse(get_settings().static_root, account_id, q, contract,
                            limit, offset, classification)


@mcp.tool()
async def wallet_tokens(
    ref: str,
    limit: int | None = None,
    scope: str = "held",
    status: bool = False,
    include_burned: bool = False,
) -> dict[str, Any]:
    """List a wallet's NFTs live from discovery services (browse/pick step).

    Scope semantics and ref shapes are in the server instructions. Ethereum
    coordinates come from Blockscout, but current tokenURI/uri metadata
    comes directly from Ethereum RPC; cached indexer metadata is only a
    labeled fallback. Each token carries name, contract, token_id,
    token_uri, metadata_source, mime, refs, and primary_ref — pass
    primary_ref to resolve for a playable URL, or use seed_wallet to store
    every listed work. Tezos tokens also carry creator_credits, read as in
    account_tokens but with TzKT's current aliases; creators is the raw
    metadata list. status=true is the AUDIT view: every token's
    primary_ref is resolved and classified in place ('ok', 'substituted',
    'unreachable', 'unresolvable', or 'no-ref') plus a status_counts
    summary — the way to find rot without a per-token loop; expect the call
    to take roughly the probe timeout when dead refs exist.
    """
    result = await list_wallet_tokens(
        ref, get_settings(), _require_client(),
        limit=limit, scope=scope, status=status, include_burned=include_burned,
    )
    if result is None:
        raise ValueError("not a wallet-shaped reference (want 0x…, name.eth, tz1…, or name.tez)")
    return result


@mcp.tool()
async def seed_wallet(
    ref: str, limit: int | None = None, scope: str = "held", include_burned: bool = False,
) -> dict[str, Any]:
    """Start a source-appropriate wallet storage job (background).

    It pins final IPFS artifacts, fetches final Arweave artifacts through the
    persistent Core, and stores final HTTP/data artifacts in Curio. Ordinary
    bytes never enter IPFS implicitly. Poll with seed_status. Re-running is
    safe; use limit for a partial run. Scopes are the wallet_tokens scopes
    (see the server instructions).
    """
    job = await start_seed(
        ref, get_settings(), _require_client(),
        limit=limit, scope=scope, include_burned=include_burned,
    )
    if job is None:
        raise ValueError("not a wallet-shaped reference (want 0x…, name.eth, tz1…, or name.tez)")
    return job.as_dict()


@mcp.tool()
async def seed_status(job_id: str | None = None) -> Any:
    """Status of seed jobs. With job_id: that job's counts (tokens, pinned,
    recovered, warmed, captured, skipped, failed, errors). Without: all jobs
    since the service last restarted (jobs are in-memory only)."""
    if job_id:
        job = get_job(job_id)
        if job is None:
            raise ValueError(f"unknown seed job: {job_id}")
        return job.as_dict()
    return [job.as_dict() for job in list_jobs()]


def _require_registry() -> OverrideRegistry:
    settings = get_settings()
    if not settings.overrides_path:
        raise ValueError("override registry disabled on this box (RESOLVER_OVERRIDES_PATH unset)")
    return get_registry(settings.overrides_path)


@mcp.tool()
async def list_overrides() -> dict[str, Any]:
    """List the operator's override registry: dead canonical refs mapped to
    replacement refs, each disclosing a provenance status
    (canonical-recovered, captured-original, operator-attested, or
    alternate-master). Empty until the operator records the first exception;
    everything ordinary resolves without it. A verbatim TOML snapshot is a
    REST operation: `GET /override?raw=1`."""
    return operations.override_listing(_require_registry())


@mcp.tool()
async def add_override(
    ref: str,
    replacement: str,
    status: str,
    token: str | None = None,
    source: str | None = None,
    captured: str | None = None,
    note: str | None = None,
    replace: bool = False,
    ctx: Context = None,
) -> dict[str, Any]:
    """Point a dead canonical ref at replacement content — an operator
    decision, always disclosed in resolve results (substituted=true).

    replacement must already resolve through Curio — a multipart
    `POST /resolve` stores an uploaded replacement; binary upload is not an
    MCP tool. status is the provenance tier: 'canonical-recovered' (bytes
    reproduce the recorded CID), 'captured-original' (fetched from the
    canonical URL while it answered), 'operator-attested' (no hash ever
    existed; operator stands behind the copy), 'alternate-master' (different
    bytes, e.g. a platform HR master). token/source/captured/note are
    provenance metadata — record what you know. An existing entry for the
    same ref errors unless replace=true. The response's replacement_resolved
    tells you whether the replacement actually resolves right now.
    """
    try:
        return await operations.create_override(
            _require_registry(),
            {
                "ref": ref,
                "replacement": replacement,
                "status": status,
                "token": token,
                "source": source,
                "captured": captured,
                "note": note,
            },
            replace=replace,
            settings=get_settings(),
            client=_require_client(),
            origin=lambda: _mcp_origin(ctx),
        )
    except OverrideError as exc:
        raise ValueError(str(exc)) from exc


@mcp.tool()
async def remove_override(ref: str) -> dict[str, Any]:
    """Remove the override for a ref. The dead canonical ref goes back to
    resolving as itself — i.e. failing — so only remove an entry when the
    canonical content is available again or the substitution was wrong."""
    try:
        removed = _require_registry().remove(ref)
    except OverrideError as exc:
        raise ValueError(str(exc)) from exc
    return operations.override_removed(removed)


def _require_favorites() -> Favorites:
    settings = get_settings()
    if not settings.favorites_path:
        raise ValueError("favorites disabled on this box (RESOLVER_FAVORITES_PATH unset)")
    return get_favorites(settings.favorites_path)


@mcp.tool()
async def list_favorites(ctx: Context = None) -> dict[str, Any]:
    """The household's favorites: media references the owner marked as picks.

    This is the browse list, resolved and ready to play: each record
    carries ref, title, note, added_at, plus a live resolved_url and
    playback_method — hand resolved_url straight to a renderer, no separate
    resolve call needed. resolved: false marks a favorite whose content is
    currently unreachable."""
    records = await list_resolved(_require_favorites(), get_settings(), _require_client(), _mcp_origin(ctx))
    return {"count": len(records), "favorites": records}


@mcp.tool()
async def add_favorite(
    ref: str, note: str | None = None, ctx: Context = None
) -> dict[str, Any]:
    """Mark a media reference as a household favorite.

    Respellings of the same content count as the same favorite, so adding
    it twice errors. The resolver is consulted once to record a title for
    the browse list (enrichment only, never a gate — the response's
    `resolved` field says whether the ref resolves right now). Favorites
    organize the library; use resolve or seed_wallet to store media. Use
    note for why it was picked.
    """
    try:
        created = await operations.create_favorite(
            _require_favorites(),
            ref,
            note,
            settings=get_settings(),
            client=_require_client(),
            origin=lambda: _mcp_origin(ctx),
        )
    except FavoriteError as exc:
        raise ValueError(str(exc)) from exc
    return created.response()


@mcp.tool()
async def remove_favorite(ref: str) -> dict[str, Any]:
    """Remove a favorite by its ref. Only unmarks the pick — nothing is
    unpinned or deleted."""
    try:
        removed = _require_favorites().remove(ref)
    except FavoriteError as exc:
        raise ValueError(str(exc)) from exc
    return operations.favorite_removed(removed)


@mcp.tool()
async def dp1_playlist(
    refs: list[str],
    title: str | None = None,
    duration: int | None = None,
    ctx: Context = None,
) -> dict[str, Any]:
    """Emit an unsigned DP-1 1.0.0 playlist for catalogued works.

    DP-1 is the display protocol spoken by DP-1 players (e.g. the Feral File
    FF1). Time-based media (video/audio) gets display.loop=true and a long
    duration so a single work loops natively instead of ending and
    triggering a playlist-advance reload. For playback on Curio's paired
    device use ff1_display instead of exporting a playlist. Every ref
    must already be catalogued and playable (resolve it first); an unknown
    or failed ref raises rather than being silently dropped from the
    playlist.
    """
    return operations.dp1_playlist(
        refs, get_settings(), _mcp_origin(ctx), title=title, duration=duration
    )


@mcp.tool()
async def ff1_pair(device_id: str, address: str) -> dict[str, Any]:
    """Pair Curio with an FF1 using its FF1-XXXXXXXX ID and private IPv4 address.

    Show the owner the returned link and manual code for Add controller in the
    Feral File app. Select Can display, not Owner. After approval use ff1_status.
    """
    return await ff1.pair(device_id, address)


@mcp.tool()
async def ff1_status(check_updates: bool = False) -> dict[str, Any]:
    """Check pairing, orientation and whether the FF1 presented the selected work.

    Set check_updates to compare Curio's bundled ff-cli with npm. This installs nothing.
    """
    async with ff1.lock:
        result = await ff1.status()
    if check_updates:
        result["cli"] = await ff1.check_version(_require_client())
    return result


@mcp.tool()
async def ff1_display(
    refs: list[str],
    title: str | None = None,
    duration: int | None = None,
    orientation: Literal["auto", "portrait", "landscape", "keep"] = "auto",
    ctx: Context = None,
) -> dict[str, Any]:
    """Display a single image or video directly on the FF1 without calling resolve first.

    Pass its primary_ref. Playback does not preserve media. Playlists and HTML require
    catalogued refs. Duration is seconds per item.
    Auto rotates for one unambiguous image or video. Use keep to preserve rotation.
    If sent but not presented, check ff1_status before claiming playback.
    """
    return await ff1.display(refs, _mcp_origin(ctx), title, duration, orientation, _require_client())


@mcp.tool()
async def ff1_rotate(clockwise: bool = True) -> dict[str, Any]:
    """Rotate the paired FF1 by one quarter turn."""
    async with ff1.lock:
        return await ff1.command("rotate", *([] if clockwise else ["--counterclockwise"]))


@mcp.tool()
async def ff1_volume(percent: int | None = None, mute: bool | None = None) -> dict[str, Any]:
    """Read volume, set it from 0 to 100, or mute/unmute the FF1."""
    args = []
    if percent is not None:
        if not 0 <= percent <= 100:
            raise ValueError("Volume must be 0–100")
        args.extend(["--set", str(percent)])
    if mute is not None:
        args.append("--mute" if mute else "--unmute")
    async with ff1.lock:
        return await ff1.command("volume", *args)


@mcp.tool()
async def ff1_sleep() -> dict[str, Any]:
    """Put the paired FF1 to sleep now."""
    async with ff1.lock:
        return await ff1.command("sleep")


@mcp.tool()
async def ff1_wake() -> dict[str, Any]:
    """Wake the paired FF1 now."""
    async with ff1.lock:
        return await ff1.command("wake")


@mcp.tool()
async def ff1_schedule(
    enabled: bool | None = None,
    sleep: str | None = None,
    wake: str | None = None,
    days: Literal["all", "weekdays", "weekends"] | None = None,
) -> dict[str, Any]:
    """Read or change the FF1 sleep schedule. Use device-local HH:MM times."""
    args = []
    if enabled is not None:
        args.append("--enable" if enabled else "--disable")
    for option, value in (("sleep", sleep), ("wake", wake), ("days", days)):
        if value is not None:
            args.append(f"--{option}={value}")
    async with ff1.lock:
        return await ff1.command("schedule", *args)


@mcp.tool()
async def library_status() -> dict[str, Any]:
    """What the box holds, plane by plane, and whether its gateways answer.

    `gateways` is the /healthz answer: reachability of the box's own IPFS
    and Arweave gateways. `ipfs.pinned` counts recursive Kubo pins. Arweave
    `known_warmed` and `currently_cached` describe the one persistent Core
    cache — not an Arweave-network replication claim. Registry counts cover
    operator state. A failed plane gets its own error rather than failing
    the complete response.
    """
    settings = get_settings()
    client = _require_client()
    return {
        "gateways": await gateway_health(settings, client),
        **(await _library_status(settings, client)),
    }
