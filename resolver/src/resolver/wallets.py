"""What a wallet or contract points at: enumerate NFTs and their media refs.

Serves `GET /wallet` — a live, normalized inventory of a wallet's NFTs
(Blockscout coordinates plus current contract metadata for Ethereum, TzKT for
Tezos; independent of saved account snapshots) — and supplies seeding
(seed.py) with the same enumerators. The default scope answers for the wallet's
holdings; the other scopes change the question:

`scope=published` flips the question to "everything this wallet *first-minted*"
(TzKT's firstMinter index; Tezos only — Ethereum has no keyless creator index).
Published works the wallet no longer holds are the rot-prone corner a
holdings seed never touches.

`scope=created` is the robust authorship index: everything crediting the
address in TZIP-21 `creators`/`authors` metadata — what it actually *made*.
First-minter is a leaky proxy for this: it over-captures (fxhash editions the
address minted-but-didn't-author list it as first minter) and under-captures
(an edition minted by a collector is first-minted by them, not the author).
Fully-burned creations — every edition sent to a burn address — are dropped
by default: they were destroyed on purpose, the lowest preservation priority,
not the highest. `include_burned=1` keeps them. Tezos only; Ethereum has no
keyless creator index at all (mint events say who minted, not who authored),
which is the genuinely unsolved corner.

`scope=contract` enumerates every token of one token contract (both chains;
the ref must be the literal contract address). This is how an ETH publication
sweep is done: name the contract the works were minted on, since no keyless
creator index exists there.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from typing import Any, Literal

import httpx

from .config import Settings
from .resolve import (
    ResolutionFailure,
    ethereum_token_uri,
    pick_media_field,
    read_token_metadata,
    resolve_ref,
)

EVM_CHAINS = {"ethereum": "eip155:1", "base": "eip155:8453"}
ETH_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
TEZOS_ADDRESS_RE = re.compile(r"^(tz[123]|KT1)[1-9A-HJ-NP-Za-km-z]{33}$")

# Editions transferred here are burned — destroyed on purpose. A created work
# whose entire supply sits at a burn address is retracted, not preserved. On
# Tezos a burn is an ordinary transfer, so totalSupply is unchanged and the
# burned editions still show up in balances; "fully burned" = burn-held >=
# supply. Batching keeps a work minted on a shared contract (hic et nunc,
# versum) from dragging that contract's entire burn ledger back.
_TEZOS_BURN_ADDRESSES = ("tz1burnburnburnburnburnburnburjAYjjX",)
_TEZOS_PAGE = 1000
_TEZOS_ID_BATCH = 50

# Every field that may carry media; seeding wants all of them, not a winner.
_MEDIA_FIELDS = (
    "image", "image_url", "imageUrl", "image_original_url",
    "animation_url", "animationUrl", "generator_url", "generatorUrl",
    "artifactUri", "artifact_uri", "displayUri", "display_uri",
    "thumbnailUri", "thumbnail_uri",
)


@dataclass
class DiscoveryToken:
    contract: str | None
    token_id: str | int | None
    standard: str | None = None
    collection_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    indexer_refs: list[str] = field(default_factory=list)
    mime: str | None = None
    token_uri: str | None = None
    metadata_source: Literal["indexer", "indexer-fallback", "chain", "chain-unreachable"] = "indexer"
    total_supply: str | int | None = None

    def name(self, chain: str) -> str | None:
        name = self.metadata.get("name")
        if chain == "ethereum" and not name:
            name = self.collection_name
        return name if isinstance(name, str) else None

    def media(self) -> tuple[str | None, list[str]]:
        refs = media_refs(self)
        primary = pick_media_field(self.metadata) or (refs[0] if refs else None)
        return primary, refs


@dataclass
class CreatorCredit:
    address: str | None = None
    name: str | None = None
    name_source: Literal["token_metadata", "tzkt_alias"] | None = None


def parse_account_id(account_id: str) -> tuple[str, str]:
    """Split a CAIP-10 ID and normalize only EVM address case."""
    chain_id, _, address = account_id.strip().rpartition(":")
    if chain_id in EVM_CHAINS.values() and ETH_ADDRESS_RE.fullmatch(address):
        return chain_id, address.lower()
    if chain_id == "tezos:NetXdQprcVkpaWU" and TEZOS_ADDRESS_RE.fullmatch(address):
        return chain_id, address
    raise ValueError("Expected a CAIP-10 account on Ethereum, Base or Tezos mainnet")


async def resolve_evm_account(ref: str, settings: Settings, client: httpx.AsyncClient) -> str:
    if ETH_ADDRESS_RE.fullmatch(ref):
        return ref
    if not re.fullmatch(r"(?:[^./?#\s]+\.)+eth", ref, re.IGNORECASE):
        raise ValueError("Expected a 0x address or .eth name")
    response = await client.get(f"{settings.bens_base}/domains/{ref}")
    response.raise_for_status()
    address = (response.json().get("resolved_address") or {}).get("hash")
    if not address or not ETH_ADDRESS_RE.fullmatch(address):
        raise ValueError(f"ENS name did not resolve: {ref}")
    return address


def classify_wallet(ref: str) -> str | None:
    """Return the chain for a wallet-shaped reference, else None."""
    ref = ref.strip()
    if ETH_ADDRESS_RE.match(ref) or ref.lower().endswith(".eth"):
        return "ethereum"
    if TEZOS_ADDRESS_RE.match(ref) or ref.lower().endswith(".tez"):
        return "tezos"
    return None


def validate_wallet_scope(ref: str, chain: str, scope: str) -> None:
    """Reject scopes we can't enumerate. Every message contains "scope" —
    the routes key on that to answer 400 (caller mistake) instead of 502."""
    if scope not in ("held", "published", "created", "contract"):
        raise ValueError(
            f"unknown scope: {scope!r} (want 'held', 'published', 'created', or 'contract')"
        )
    if scope in ("published", "created") and chain == "ethereum":
        raise ValueError(f"{scope} scope is tezos-only (no keyless ETH creator index)")
    if scope == "contract" and not (ETH_ADDRESS_RE.match(ref) or TEZOS_ADDRESS_RE.match(ref)):
        # A name resolves to an account, never to a contract.
        raise ValueError(f"contract scope needs a literal contract address, not a name: {ref}")


async def discover_items(
    chain: str, address: str, settings: Settings, client: httpx.AsyncClient,
    *, scope: str = "held", include_burned: bool = False, limit: int | None = None,
) -> AsyncIterator[DiscoveryToken]:
    """Stream normalized tokens for a resolved address and validated wallet scope."""
    if chain == "ethereum":
        items = _eth_contract_items if scope == "contract" else _eth_items
        # Apply the limit before RPC enrichment, not just before yielding.
        async for item in items(address, settings, client, limit=limit):
            yield item
        return

    if scope == "published":
        items = _tezos_published_items
    elif scope == "created":
        items = partial(_tezos_created_items, include_burned=include_burned)
    elif scope == "contract":
        items = _tezos_contract_items
    else:
        items = _tezos_items
    count = 0
    async for item in items(address, settings, client):
        yield item
        count += 1
        if limit is not None and count >= limit:
            return


def same_wallet_address(chain: str, a: str, b: str) -> bool:
    # EIP-55 checksummed vs lowercase spellings are the same account;
    # Tezos base58 is case-sensitive, so compare it exactly.
    return a.lower() == b.lower() if chain == "ethereum" else a == b


async def resolve_wallet_address(
    ref: str, chain: str, scope: str, settings: Settings, client: httpx.AsyncClient,
) -> str:
    """Resolve a validated wallet reference; contract scopes use literal addresses."""
    if scope == "contract":
        return ref
    if chain == "ethereum":
        return await resolve_evm_account(ref, settings, client)
    if TEZOS_ADDRESS_RE.match(ref):
        return ref
    response = await client.get(f"{settings.tzkt_base}/domains", params={"name": ref})
    response.raise_for_status()
    domains = response.json()
    if not domains:
        raise ValueError(f"Tezos domain did not resolve: {ref}")
    return domains[0]["address"]["address"]


ETH_CHAIN_CONCURRENCY = 8


def _indexed_media(item: dict[str, Any], fields: tuple[str, ...] = _MEDIA_FIELDS) -> list[str]:
    return [value for key in fields if isinstance(value := item.get(key), str) and value]


def _blockscout_holding(item: dict[str, Any]) -> DiscoveryToken:
    token = item.get("token")
    if not isinstance(token, dict):
        token = {}
    metadata = item.get("metadata")
    return DiscoveryToken(
        contract=token.get("address_hash"), token_id=item.get("id"),
        standard=token.get("type"), collection_name=token.get("name"),
        metadata=metadata if isinstance(metadata, dict) else {},
        indexer_refs=_indexed_media(item), mime=item.get("media_type"), token_uri=item.get("token_uri"),
    )


async def eth_chain_item(
    item: DiscoveryToken, settings: Settings, client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> DiscoveryToken:
    """Replace Blockscout's cached metadata with current contract metadata.

    Blockscout remains the holdings index. A successful contract call is the
    media-identity boundary: if its token URI is unreachable, keep that
    failure visible instead of falling back to stale indexed fields. Only an
    impossible contract call permits the explicitly labeled indexer fallback.
    """
    contract, standard = item.contract, item.standard
    if not settings.eth_rpc_url or not isinstance(contract, str):
        return replace(item, metadata_source="indexer-fallback")
    try:
        token_id = int(str(item.token_id))
    except (TypeError, ValueError):
        return replace(item, metadata_source="indexer-fallback")

    async with sem:
        token_uri = await ethereum_token_uri(
            client, settings, contract, token_id,
            standard=standard if isinstance(standard, str) else None,
        )
        if not token_uri:
            return replace(item, metadata_source="indexer-fallback")
        metadata = await read_token_metadata(token_uri, settings, client)

    # These are Blockscout-rendered derivatives or stale cached fields. Once a
    # chain URI exists, only its metadata may name canonical media.
    return replace(item, token_uri=token_uri, metadata=metadata or {}, indexer_refs=[], mime=None,
                   metadata_source="chain" if metadata is not None else "chain-unreachable")


async def _eth_chain_page(
    items: list[DiscoveryToken], settings: Settings, client: httpx.AsyncClient
) -> list[DiscoveryToken]:
    sem = asyncio.Semaphore(ETH_CHAIN_CONCURRENCY)
    return await asyncio.gather(
        *(eth_chain_item(item, settings, client, sem) for item in items)
    )


async def eth_holdings_pages(
    address: str, settings: Settings, client: httpx.AsyncClient,
) -> AsyncIterator[list[DiscoveryToken]]:
    url = f"{settings.blockscout_base}/addresses/{address}/nft"
    params: dict[str, Any] = {"type": "ERC-721,ERC-1155"}
    seen = set()
    while True:
        response = await client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("Blockscout holdings response has invalid items")
        if not all(isinstance(item, dict) for item in data["items"]):
            raise ValueError("Invalid Blockscout holding")
        yield [_blockscout_holding(item) for item in data["items"]]
        next_page = data.get("next_page_params")
        if next_page is None or next_page == {}:
            return
        if not isinstance(next_page, dict):
            raise ValueError("Blockscout holdings response has invalid pagination")
        params = {**next_page, "type": "ERC-721,ERC-1155"}
        cursor = str(httpx.QueryParams(sorted(params.items())))
        if cursor in seen:
            raise ValueError("Repeated Blockscout holdings cursor")
        seen.add(cursor)


async def _eth_items(
    address: str,
    settings: Settings,
    client: httpx.AsyncClient,
    limit: int | None = None,
) -> AsyncIterator[DiscoveryToken]:
    """Blockscout holdings coordinates enriched from current chain metadata."""
    yielded = 0
    async for raw_page in eth_holdings_pages(address, settings, client):
        if limit is not None:
            raw_page = raw_page[: max(0, limit - yielded)]
        page = await _eth_chain_page(raw_page, settings, client)
        for item in page:
            yield item
            yielded += 1
        if limit is not None and yielded >= limit:
            return


async def _tezos_items(
    address: str, settings: Settings, client: httpx.AsyncClient
) -> AsyncIterator[DiscoveryToken]:
    """TzKT FA2 balances, all pages. Metadata comes inline.

    Pages follow the balance row `id`, not a count: a balance that empties
    between requests would shift a counted offset past a token still held.
    """
    page_size = 200
    params = {
        "account": address,
        "balance.gt": "0",
        "token.standard": "fa2",
        "sort.asc": "id",
        "limit": str(page_size),
        "select": "id,token.contract.address as contract,token.tokenId as tokenId,token.metadata as metadata,balance",
    }
    cursor = None
    while True:
        response = await client.get(f"{settings.tzkt_base}/tokens/balances", params=params)
        response.raise_for_status()
        page = response.json()
        if not isinstance(page, list):
            raise ValueError("Invalid TzKT balances page")
        for item in page:
            metadata = item.get("metadata")
            yield DiscoveryToken(
                contract=item.get("contract"), token_id=item.get("tokenId"), standard="FA2",
                metadata=metadata if isinstance(metadata, dict) else {}, indexer_refs=_indexed_media(item),
            )
        if len(page) < page_size:
            return
        last = page[-1].get("id") if isinstance(page[-1], dict) else None
        if type(last) is not int or (cursor is not None and last <= cursor):
            raise ValueError("Invalid TzKT balances cursor")
        cursor = last
        params["offset.cr"] = str(cursor)


async def _tezos_tokens(
    filters: dict[str, str],
    settings: Settings,
    client: httpx.AsyncClient,
    include_supply: bool = False,
) -> AsyncIterator[DiscoveryToken]:
    """TzKT /tokens under a filter, all pages. Only burn checks need total supply."""
    page_size = 200
    offset = 0
    select = "contract,tokenId,metadata"
    if include_supply:
        select += ",totalSupply"
    while True:
        response = await client.get(
            f"{settings.tzkt_base}/tokens",
            params={
                **filters,
                "offset": str(offset),
                "limit": str(page_size),
                "select": select,
            },
        )
        response.raise_for_status()
        page = response.json()
        for item in page:
            contract = item.get("contract") or {}
            metadata = item.get("metadata")
            yield DiscoveryToken(
                contract=contract.get("address"), token_id=item.get("tokenId"), standard="FA2",
                metadata=metadata if isinstance(metadata, dict) else {},
                total_supply=item.get("totalSupply") if include_supply else None,
            )
        if len(page) < page_size:
            return
        offset += page_size


def _tezos_published_items(
    address: str, settings: Settings, client: httpx.AsyncClient
) -> AsyncIterator[DiscoveryToken]:
    """TzKT tokens the address first-minted — its published catalog, whoever
    holds the works now."""
    return _tezos_tokens({"firstMinter": address}, settings, client)


# TZIP-21 authorship lives in `creators` (most platforms) or `authors`
# (fxhash); a work counts as created if the address is in either. Queried as
# JSON array-containment filters, which TzKT indexes directly.
_TEZOS_CREATOR_FIELDS = ("metadata.creators.[*]", "metadata.authors.[*]")


async def _tezos_created_items(
    address: str,
    settings: Settings,
    client: httpx.AsyncClient,
    include_burned: bool = False,
) -> AsyncIterator[DiscoveryToken]:
    """Tokens crediting `address` in creators/authors metadata — what it
    actually authored, not merely first-minted. Fully-burned creations are
    dropped unless include_burned: destroyed on purpose, they are the lowest
    preservation priority. totalSupply rides along for the burn check."""
    seen: dict[tuple[str | None, str | int | None], DiscoveryToken] = {}
    for field_name in _TEZOS_CREATOR_FIELDS:
        async for item in _tezos_tokens(
            {field_name: address}, settings, client, include_supply=True
        ):
            seen.setdefault((item.contract, item.token_id), item)
    tokens = list(seen.values())
    if not include_burned:
        burned = await _tezos_fully_burned(tokens, settings, client)
        tokens = [t for t in tokens if (t.contract, t.token_id) not in burned]
    for item in tokens:
        yield item


async def _tezos_fully_burned(
    tokens: list[DiscoveryToken], settings: Settings, client: httpx.AsyncClient
) -> set[tuple[str | None, str | int | None]]:
    """The (contract, tokenId) keys whose entire supply sits at a burn address.

    Burn holdings are queried per contract, filtered to just these token ids,
    so a work minted on a shared contract doesn't pull that contract's whole
    burn ledger. A token whose supply is zero (burned down to nothing, or
    never live) counts as burned; unknown supply is left in — we don't guess.
    """
    supply: dict[tuple[str | None, str | int | None], int | None] = {}
    ids_by_contract: dict[str, list[str]] = {}
    for token in tokens:
        key = (token.contract, token.token_id)
        raw = token.total_supply
        supply[key] = int(raw) if raw is not None else None
        if token.contract is not None:
            ids_by_contract.setdefault(token.contract, []).append(str(token.token_id))

    burn_held: dict[tuple[str | None, str], int] = {}
    account = ",".join(_TEZOS_BURN_ADDRESSES)
    for contract, token_ids in ids_by_contract.items():
        for start in range(0, len(token_ids), _TEZOS_ID_BATCH):
            batch = token_ids[start : start + _TEZOS_ID_BATCH]
            offset = 0
            while True:
                response = await client.get(
                    f"{settings.tzkt_base}/tokens/balances",
                    params={
                        "account.in": account,
                        "token.contract": contract,
                        "token.tokenId.in": ",".join(batch),
                        "balance.gt": "0",
                        "offset": str(offset),
                        "limit": str(_TEZOS_PAGE),
                        "select": "token.tokenId as tokenId,balance",
                    },
                )
                response.raise_for_status()
                page = response.json()
                for row in page:
                    key = (contract, str(row["tokenId"]))
                    burn_held[key] = burn_held.get(key, 0) + int(row["balance"])
                if len(page) < _TEZOS_PAGE:
                    break
                offset += _TEZOS_PAGE

    burned: set[tuple[str | None, str | int | None]] = set()
    for key, total in supply.items():
        if total is None:
            continue
        held = burn_held.get((key[0], str(key[1])), 0)
        if total <= 0 or held >= total:
            burned.add(key)
    return burned


# tz4 is a valid account too: a credited address must never be read as a name.
_TEZOS_CREDIT_ADDRESS_RE = re.compile(r"^(tz[1-4]|KT1)[1-9A-HJ-NP-Za-km-z]{33}$")
_CREDIT_LIMIT = 20  # spam metadata can list anything; keep browse rows small


def tezos_creator_credits(metadata: dict[str, Any]) -> list[CreatorCredit]:
    """Who the token's own metadata credits, in order: `creators`, then `authors`.

    The holder and the first minter are deliberately not sources. An address
    stays unnamed until add_tezos_aliases; any other text is a name exactly as
    the metadata wrote it.
    """
    credits: dict[str, CreatorCredit] = {}
    for field_name in ("creators", "authors"):
        entries = metadata.get(field_name)
        for entry in entries if isinstance(entries, list) else ():
            text = entry.strip() if isinstance(entry, str) else ""
            if not text or text in credits:
                continue
            if _TEZOS_CREDIT_ADDRESS_RE.fullmatch(text):
                credits[text] = CreatorCredit(address=text)
            else:
                credits[text] = CreatorCredit(name=text[:256], name_source="token_metadata")
    return list(credits.values())[:_CREDIT_LIMIT]


async def add_tezos_aliases(
    credit_lists: list[list[CreatorCredit]], settings: Settings, client: httpx.AsyncClient
) -> None:
    """Name credited addresses with TzKT's account alias, a batch per request.

    An alias is TzKT's off-chain label for an account, not a verified artist
    credit, so it is always labeled `tzkt_alias`. An address TzKT has no alias
    for keeps a null name.

    Names are optional. A batch TzKT does not answer usably leaves its
    addresses unnamed and never raises: the caller's tokens stand without it.
    """
    unnamed: dict[str, list[CreatorCredit]] = {}
    for credits in credit_lists:
        for credit in credits:
            if credit.address:
                unnamed.setdefault(credit.address, []).append(credit)
    addresses = list(unnamed)
    for start in range(0, len(addresses), _TEZOS_ID_BATCH):
        batch = addresses[start : start + _TEZOS_ID_BATCH]
        try:
            response = await client.get(
                f"{settings.tzkt_base}/accounts",
                params={"address.in": ",".join(batch), "select": "address,alias", "limit": str(len(batch))},
            )
            response.raise_for_status()
            rows = response.json()
            if not isinstance(rows, list):
                raise ValueError("Invalid TzKT accounts page")
        except (httpx.HTTPError, ValueError) as exc:
            logging.warning("TzKT alias lookup failed for %d creator addresses: %s",
                            len(batch), type(exc).__name__)
            if isinstance(exc, httpx.TransportError):
                break  # unreachable: do not spend a timeout on every remaining batch
            continue
        for row in rows:
            address, alias = (row.get("address"), row.get("alias")) if isinstance(row, dict) else (None, None)
            if not isinstance(address, str) or not isinstance(alias, str) or not alias.strip():
                continue
            try:
                alias.encode()
            except UnicodeEncodeError:
                continue  # a lone surrogate cannot be stored or served
            for credit in unnamed.get(address, ()):
                credit.name, credit.name_source = alias.strip()[:256], "tzkt_alias"


def _tezos_contract_items(
    contract: str, settings: Settings, client: httpx.AsyncClient
) -> AsyncIterator[DiscoveryToken]:
    """Every token a Tezos contract ever issued."""
    return _tezos_tokens({"contract": contract}, settings, client)


async def _eth_contract_items(
    contract: str,
    settings: Settings,
    client: httpx.AsyncClient,
    limit: int | None = None,
) -> AsyncIterator[DiscoveryToken]:
    """Every indexed token instance, enriched from current chain metadata."""
    token_url = f"{settings.blockscout_base}/tokens/{contract}"
    contract_standard: str | None = None
    try:
        token_response = await client.get(token_url)
        token_response.raise_for_status()
        token_payload = token_response.json()
        candidate = token_payload.get("type") if isinstance(token_payload, dict) else None
        if isinstance(candidate, str):
            contract_standard = candidate
    except (httpx.HTTPError, ValueError):
        pass  # Per-instance type or unknown-standard selector fallback remains.

    url = f"{token_url}/instances"
    params: dict[str, Any] = {}
    yielded = 0
    while True:
        response = await client.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("items", []), list):
            raise ValueError("Blockscout token response has invalid items")
        raw_page = [item for item in data.get("items", []) if isinstance(item, dict)]
        if limit is not None:
            raw_page = raw_page[: max(0, limit - yielded)]
        normalized: list[DiscoveryToken] = []
        for item in raw_page:
            raw_token = item.get("token")
            item_token = raw_token if isinstance(raw_token, dict) else {}
            standard = item_token.get("type") or item.get("token_type") or contract_standard
            metadata = item.get("metadata")
            normalized.append(DiscoveryToken(
                contract=contract, token_id=item.get("id"),
                standard=standard if isinstance(standard, str) else None,
                metadata=metadata if isinstance(metadata, dict) else {},
                mime=item.get("media_type"), indexer_refs=_indexed_media(item, ("image_url", "animation_url")),
            ))
        for item in await _eth_chain_page(normalized, settings, client):
            yield item
            yielded += 1
        if limit is not None and yielded >= limit:
            return
        next_page = data.get("next_page_params")
        if not next_page:
            return
        if not isinstance(next_page, dict):
            raise ValueError("Blockscout token response has invalid pagination")
        params = next_page


async def list_wallet_tokens(
    ref: str,
    settings: Settings,
    client: httpx.AsyncClient,
    limit: int | None = None,
    scope: str = "held",
    status: bool = False,
    include_burned: bool = False,
) -> dict[str, Any] | None:
    """Live, normalized inventory of a wallet's NFTs — the browse/pick step.

    Enumerates the same discovery sources seeding uses (no snapshot files or
    local wallet database). Ethereum coordinates come from Blockscout but
    metadata comes from the current on-chain token URI whenever RPC is
    available. Each token carries its metadata source and media refs so a
    consumer can hand the chosen primary ref straight to /resolve. None when
    `ref` isn't wallet-shaped.
    scope="published" lists the works the wallet first-minted (Tezos only)
    instead of its holdings; scope="created" lists what the wallet authored
    (creators/authors metadata, Tezos only), dropping fully-burned works
    unless include_burned; scope="contract" lists every token a token
    contract ever issued (ref must be the literal contract address).

    status=True additionally resolves each token's primary_ref and classifies
    it (see _token_status), so an audit is one call instead of a client-side
    loop. Alive local content answers in milliseconds; each genuinely dead
    ref costs up to the probe timeout, bounded by _STATUS_CONCURRENCY.
    """
    ref = ref.strip()
    chain = classify_wallet(ref)
    if chain is None:
        return None
    validate_wallet_scope(ref, chain, scope)
    address = await resolve_wallet_address(ref, chain, scope, settings, client)
    tokens: list[dict[str, Any]] = []
    credits: list[list[CreatorCredit]] = []
    async for item in discover_items(chain, address, settings, client, scope=scope,
                                     include_burned=include_burned, limit=limit):
        tokens.append(_token_record(chain, item))
        if chain == "tezos":
            credits.append(tezos_creator_credits(item.metadata))
    if chain == "tezos":
        await add_tezos_aliases(credits, settings, client)
        for token, credit_list in zip(tokens, credits, strict=True):
            token["creator_credits"] = [asdict(credit) for credit in credit_list]
    result: dict[str, Any] = {
        "ref": ref,
        "chain": chain,
        "address": address,
        "scope": scope,
        "count": len(tokens),
        "tokens": tokens,
    }
    if status:
        sem = asyncio.Semaphore(_STATUS_CONCURRENCY)
        await asyncio.gather(*(_token_status(t, settings, client, sem) for t in tokens))
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token["status"]] = counts.get(token["status"], 0) + 1
        result["status_counts"] = counts
    return result


# Probes for alive content hit the local gateway (milliseconds); only dead
# refs are slow (probe timeout), so a wide semaphore keeps a big audit's
# wall-clock near max(dead refs) rather than their sum.
_STATUS_CONCURRENCY = 16


async def _token_status(
    token: dict[str, Any],
    settings: Settings,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> None:
    """Classify a token's primary_ref in place:

      ok           resolves, no failure detected
      substituted  served via the override registry (already repaired)
      unreachable  native gateway probe failed or resolution raised an error
      unresolvable resolution failed for another reason
      no-ref       token carries no primary media reference
    """
    ref = token.get("primary_ref")
    if not ref:
        token["status"] = "no-ref"
        return
    async with sem:
        try:
            result = await resolve_ref(ref, settings, client)
        except Exception:
            token["status"] = "unreachable"
            return
    if result.substituted:
        token["status"] = "substituted"
    elif result.failure_reason is ResolutionFailure.PROBE_FAILED:
        token["status"] = "unreachable"
    elif not result.resolved:
        token["status"] = "unresolvable"
    else:
        token["status"] = "ok"
    if result.resolved:
        token["resolved_url"] = result.resolved_url


def _token_record(chain: str, item: DiscoveryToken) -> dict[str, Any]:
    metadata = item.metadata
    mime = item.mime
    if chain == "tezos":
        formats = metadata.get("formats") or []
        mime = (formats[0].get("mimeType") if isinstance(formats, list) and formats
                and isinstance(formats[0], dict) else None)
    # TZIP-21 creators — lets a published-catalog consumer split authored
    # works from first-minted collects (fxhash editions list the collector
    # as first minter) without re-fetching metadata.
    creators = metadata.get("creators")
    primary, refs = item.media()
    return {
        "chain": chain,
        "contract": item.contract,
        "token_id": item.token_id,
        "name": item.name(chain),
        "mime": mime if isinstance(mime, str) else None,
        "creators": creators if isinstance(creators, list) else None,
        # Tezos fills this after alias lookup, even if no one is credited ([]).
        "creator_credits": None,
        "token_uri": item.token_uri,
        "metadata_source": item.metadata_source,
        "primary_ref": primary,
        "refs": refs,
    }


def media_refs(item: DiscoveryToken) -> list[str]:
    """Every media reference in a holdings item: metadata fields, tezos
    formats[], and the indexer's own resolved URLs (they still carry the CID
    when metadata is missing)."""
    metadata = item.metadata
    # Item-level Ethereum URLs are Blockscout cache output. They remain useful
    # only when the contract call itself was impossible and the fallback is
    # disclosed; a chain-derived token URI excludes them categorically.
    refs = list(dict.fromkeys([*_indexed_media(metadata), *item.indexer_refs]))
    formats = metadata.get("formats")
    if isinstance(formats, list):
        for entry in formats:
            uri = entry.get("uri") if isinstance(entry, dict) else None
            if isinstance(uri, str) and uri and uri not in refs:
                refs.append(uri)
    token_uri = item.token_uri
    if (
        not refs
        and item.metadata_source == "chain-unreachable"
        and isinstance(token_uri, str)
        and token_uri
    ):
        # Preserve a current-but-unreachable metadata pointer as the token's
        # primary ref so audits and seed jobs report the actual chain failure.
        refs.append(token_uri)
    return refs
