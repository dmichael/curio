"""Reference resolution: any media reference -> a box-local playable URL.

Mechanical (no network):
  - ipfs://CID/path, /ipfs/CID/path, https://<any-gw>/ipfs/CID  -> box IPFS gateway
  - ar://txid, https://arweave.net/txid                         -> box Arweave gateway

Network (probes go to the INTERNAL gateways so the box's own
pins/cache are used; consumers get the PUBLIC base):
  - extension-less refs -> Content-Type probe -> ?filename=art.<ext> hint (ipfs),
    send-vs-play from the real content type
  - tokenURI JSON       -> animation_url/artifactUri, else largest image by
    Content-Length -> recurse
  - data:application/json -> decoded inline metadata -> recurse
  - direct HTTP and inline media -> Curio static store
  - verse.works/artworks/... and verse.works/items/ethereum/<contract>/<id>
    -> chain-first: get the contract address + token id (scraped from the
    artwork page, or already in the /items/ URL itself), call ERC-721
    tokenURI (or ERC-1155 uri) over the configured RPC, and resolve that like
    any other tokenURI; only when chain resolution is impossible (no
    coordinates, RPC disabled/failed, metadata unreachable) fall back to
    scraping a page directly (tokenUri / iframeUrl / og:image)

Every step first consults the operator's override registry (overrides.py):
a ref whose canonical content is gone resolves to its recorded replacement,
marked `substituted` with a provenance status — never silently.

Not built: ENS / wallet / tx resolution generally (needs an RPC/indexer path
chosen for the service; see docs/design.md § Open decisions). Contract+tokenId
resolution is built, but only for Verse references (see `_resolve_verse` and
`_resolve_verse_items`).
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, unquote_to_bytes, urlparse, urlunparse

import httpx

from . import safe_fetch
from .config import Settings
from .fixups import (
    KNOWN_EXTENSIONS,
    ext_from_content_type,
    extension_of,
    infer_playback_method,
    probe_headers,
)
from .html_audit import external_markup_refs
from .overrides import get_registry
from .refs import arweave_parts, ipfs_parts
from .static_store import CacheQuotaError, ResolutionStatus, StaticStore, playable

__all__ = [
    "ResolutionFailure",
    "Resolved",
    "resolve_ref",
    "pick_media_field",
    "external_url_ok",
]

_VERSE_HOSTS = {"verse.works", "www.verse.works"}
_META_IMAGE_RE = re.compile(
    r'<meta\s+(?:property|name)="(?:og:image|twitter:image)"\s+content="([^"]+)"',
    re.IGNORECASE,
)
_EMBEDDED_STRING_RE = r'\\"{key}\\":\\"([^\\"]+)\\"'
# Verse's embedded page JSON carries a contract address under this exact key
# for tokenized artworks, but never a numeric token id under any name we've
# observed (checked both sold and unsold artwork pages) — an unsold,
# not-yet-minted piece has a contract but genuinely no on-chain token yet.
# These candidate key names cover platforms/collections that do publish one,
# either as a JSON string or a bare number.
_CONTRACT_ADDRESS_RE = re.compile(r'\\"contractAddress\\":\\"(0x[0-9a-fA-F]{40})\\"')
_TOKEN_ID_RE = re.compile(r'\\"(?:tokenId|tokenID|token_id)\\":(?:\\")?(\d+)(?:\\")?')
# /items/<chain>/<contract>/<tokenId> names its chain coordinates directly in
# the URL — no page scrape needed to find them. Only "ethereum" is supported
# today; the address and token id are validated on top of the path shape.
_ITEMS_PATH_RE = re.compile(r"^/items/([^/]+)/([^/]+)/([^/]+)$")
_HEX_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# animation-tier fields win outright; image-tier fields compete on size.
# artifactUri/displayUri are the TZIP-21 (Tezos) equivalents.
_ANIMATION_FIELDS = ("animation_url", "animationUrl", "artifactUri", "artifact_uri")
_IMAGE_FIELDS = ("image", "image_url", "imageUrl", "displayUri", "display_uri")

_MAX_DEPTH = 4
_MAX_DIR_CHILDREN = 8
# Per event-loop semaphores bound simultaneous remote static downloads. The
# resolver may run tests on multiple loops, hence the loop identity in the key.
_STATIC_FETCH_LIMITERS: dict[tuple[int, int], asyncio.Semaphore] = {}
_STATIC_FETCH_DEPTH: ContextVar[int] = ContextVar("static_fetch_depth", default=0)


@asynccontextmanager
async def _static_fetch_slot(settings: Settings):
    # Metadata can recurse into another HTTP reference. That child belongs to
    # its parent's admission slot rather than waiting for a second one (which
    # would deadlock when every slot is resolving metadata).
    if _STATIC_FETCH_DEPTH.get():
        yield
        return
    loop = asyncio.get_running_loop()
    key = (id(loop), settings.static_fetch_concurrency)
    limiter = _STATIC_FETCH_LIMITERS.setdefault(key, asyncio.Semaphore(settings.static_fetch_concurrency))
    async with limiter:
        token = _STATIC_FETCH_DEPTH.set(1)
        try:
            yield
        finally:
            _STATIC_FETCH_DEPTH.reset(token)


class ResolutionFailure(StrEnum):
    PROBE_FAILED = "probe_failed"


@dataclass
class Resolved:
    original_ref: str
    resolved_url: str
    playback_method: str  # "play" | "send"
    provider: str | None
    resolved: bool
    title: str | None = None
    content_type: str | None = None
    note: str | None = None
    # Override-registry disclosure: replacements are never silent. When the
    # canonical content is gone and an operator-recorded replacement was
    # served, `substituted` is true, `substituted_ref` is the dead canonical
    # ref that matched, and `substitution_status` is the provenance tier
    # (see overrides.STATUSES).
    substituted: bool = False
    substituted_ref: str | None = None
    substitution_status: str | None = None
    source_kind: str | None = None
    # The actual source-native media identity after metadata recursion.  This
    # deliberately differs from original_ref, which remains the caller's
    # discovery input (often a metadata document).
    final_ref: str | None = None
    status: ResolutionStatus = ResolutionStatus.READY
    integrity: dict[str, str] | None = None
    failure_reason: ResolutionFailure | None = None

    def __post_init__(self) -> None:
        if not self.resolved:
            self.status = ResolutionStatus.FAILED

    @classmethod
    def failed(
        cls, ref: str, *, note: str, resolved_url: str | None = None,
        playback_method: str = "play", provider: str | None = None,
        title: str | None = None, source_kind: str | None = None,
        final_ref: str | None = None, failure_reason: ResolutionFailure | None = None,
    ) -> "Resolved":
        return cls(
            original_ref=ref, resolved_url=ref if resolved_url is None else resolved_url,
            playback_method=playback_method, provider=provider, resolved=False, note=note,
            title=title, source_kind=source_kind, final_ref=final_ref, failure_reason=failure_reason,
        )

    def as_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload.pop("failure_reason")
        payload["source_ref"] = self.final_ref
        # media_url is the product contract; resolved_url remains temporarily
        # for existing API consumers.
        payload["media_url"] = self.resolved_url
        payload["media_type"] = self.content_type
        return payload


def external_url_ok(url: str) -> bool:
    """Refuse obviously-internal destinations in user/metadata-supplied URLs."""
    return safe_fetch.external_url_ok(url)


async def _validated_addresses(url: str, settings: Settings) -> list[str] | None:
    return await safe_fetch.validated_addresses(url, settings)


async def _dns_fetch_allowed(url: str, settings: Settings) -> bool:
    return await _validated_addresses(url, settings) is not None


@asynccontextmanager
async def _safe_stream(
    client: httpx.AsyncClient, method: str, url: str, settings: Settings, *, timeout: float | None = None
):
    """Compatibility wrapper around the shared pinned untrusted stream."""
    async with safe_fetch.safe_stream(client, method, url, settings, timeout=timeout) as response:
        yield response


def _fetch_allowed(url: str, settings: Settings) -> bool:
    return safe_fetch.fetch_allowed(url, settings)


async def _bounded_chunks(response: httpx.Response, limit: int) -> AsyncIterator[bytes]:
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise ValueError(f"response larger than {limit} bytes")
    size = 0
    async for chunk in response.aiter_bytes(65536):
        size += len(chunk)
        if size > limit:
            raise ValueError(f"response larger than {limit} bytes")
        yield chunk


async def _bounded_body(response: httpx.Response, limit: int) -> bytes:
    return b"".join([chunk async for chunk in _bounded_chunks(response, limit)])


async def _bounded_text(client: httpx.AsyncClient, url: str, max_bytes: int, settings: Settings) -> str:
    """GET a text body, refusing to buffer more than `max_bytes`."""
    arweave_internal = url.startswith(settings.arweave_internal.rstrip("/") + "/")
    timeout = settings.arweave_cold_timeout if arweave_internal else None
    async with _safe_stream(client, "GET", url, settings, timeout=timeout) as response:
        response.raise_for_status()
        body = await _bounded_body(response, max_bytes)
        return body.decode(response.encoding or "utf-8", errors="replace")


async def _audit_runtime_html(
    internal: str, settings: Settings, client
) -> tuple[ResolutionStatus, str | None]:
    """Classify a stored HTML artifact by its declared subresources.

    Markup whose references are all relative lives entirely inside the pinned
    CID graph or Arweave manifest, so the artifact is `ready`. Any absolute
    reference — or a body the audit cannot read — keeps the conservative
    `live-dependent` answer. Markup-level only: a URL a script assembles at
    runtime is invisible here (see html_audit).
    """
    try:
        text = await _bounded_text(client, internal, settings.fetch_max_bytes, settings)
    except (httpx.HTTPError, ValueError):
        return ResolutionStatus.LIVE_DEPENDENT, None
    external = external_markup_refs(text)
    if external:
        shown = ", ".join(external[:3])
        return ResolutionStatus.LIVE_DEPENDENT, f"external references: {shown}"
    return ResolutionStatus.READY, None


def _internal_fetch_url(ref: str, settings: Settings) -> str:
    """Where the resolver itself fetches `ref` from: the on-box gateways."""
    ipfs = ipfs_parts(ref)
    if ipfs is not None:
        cid, path = ipfs
        return f"{settings.ipfs_internal}/ipfs/{cid}{path}"
    arweave = arweave_parts(ref)
    if arweave is not None:
        txid, path = arweave
        return f"{settings.arweave_internal.rstrip('/')}/{txid}{path}"
    return ref


def _main_content_type(content_type: str | None) -> str | None:
    if not content_type:
        return None
    return content_type.split(";", 1)[0].strip().lower()


def _decode_embedded_string(value: str) -> str:
    try:
        return json.loads(f'"{value}"')
    except json.JSONDecodeError:
        return html.unescape(value.replace("\\/", "/").replace("\\u0026", "&"))


def _extract_embedded_value(text: str, key: str) -> str | None:
    match = re.search(_EMBEDDED_STRING_RE.format(key=re.escape(key)), text)
    if not match:
        return None
    return _decode_embedded_string(match.group(1))


def _to_verse_source_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.hostname not in _VERSE_HOSTS:
        return url

    prefix = "/image/"
    if not parsed.path.startswith(prefix):
        return url

    remainder = parsed.path[len(prefix) :]
    parts = remainder.split("/", 1)
    if len(parts) != 2:
        return url

    encoded_path = parts[1].split("@", 1)[0]
    return f"https://verse.works/image/source/{encoded_path}"


async def resolve_ref(
    ref: str,
    settings: Settings,
    client: httpx.AsyncClient,
    _depth: int = 0,
    origin: str | None = None,
    *,
    preserve: bool = False,
) -> Resolved:
    """Resolve a reference to a box-local playable URL.

    Network-dependent steps (probes, metadata fetch, verse scrape) degrade
    gracefully: a failure returns the best mechanical answer with a note
    rather than raising. Preserve admits newly captured static media as
    stored rather than evictable; native artifacts retain their own storage
    path.
    """
    ref = ref.strip()
    if origin:
        # Recursive resolver calls inherit the request origin through Settings.
        settings = settings.model_copy(update={
            "ipfs_public_base": origin.rstrip("/"),
            "arweave_public_base": origin.rstrip("/"),
        })
    if _depth > _MAX_DEPTH:
        return Resolved.failed(ref, note="recursion limit reached")

    if ref.startswith(("upload:sha256:", "data:sha256:")):
        record = StaticStore(
            settings.static_root, settings.static_cache_max_bytes
        ).resolution(ref)
        if record is None:
            return Resolved.failed(ref, note="stored reference not found")
        if not playable(record):
            # Mirror GET /resolve: a recorded failure resolves to nothing,
            # never to the media path the record says did not work.
            return Resolved.failed(ref, note=str(record.get("reason") or "recorded failure"))
        base = settings.ipfs_public_base.rstrip("/")
        media_type = record.get("media_type")
        status = ResolutionStatus(str(record["status"]))
        source_kind = "upload" if ref.startswith("upload:") else "data"
        digest = ref.rsplit(":", 1)[-1]
        return Resolved(
            ref,
            f"{base}{record['media_path']}",
            "send" if status == ResolutionStatus.LIVE_DEPENDENT else "play",
            source_kind,
            True,
            content_type=str(media_type) if media_type else None,
            source_kind=source_kind,
            final_ref=str(record["final_ref"]),
            status=status,
            integrity={"algorithm": "sha256", "digest": digest},
        )

    if settings.overrides_path:
        override = get_registry(settings.overrides_path).lookup(ref)
        if override is not None:
            # Checked at every recursion depth on purpose: a dead ref is
            # usually discovered inside live metadata, not at the entry point.
            inner = await resolve_ref(override.replacement, settings, client, _depth + 1, preserve=preserve)
            return replace(
                inner,
                original_ref=ref,
                substituted=True,
                substituted_ref=ref,
                substitution_status=override.status,
            )

    ipfs = ipfs_parts(ref)
    if ipfs is not None:
        cid, path = ipfs
        result = await _resolve_ipfs(ref, cid, path, settings, client, _depth, preserve)
        result.source_kind = result.source_kind or "ipfs"
        return result

    arweave = arweave_parts(ref)
    if arweave is not None:
        txid, path = arweave
        result = await _resolve_arweave(ref, txid, path, settings, client, _depth, preserve)
        result.source_kind = result.source_kind or "arweave"
        return result

    if ref.startswith("data:"):
        return await _resolve_data_uri(ref, settings, client, _depth, preserve)

    parsed = urlparse(ref)
    if parsed.hostname in _VERSE_HOSTS:
        if parsed.path.startswith("/artworks/"):
            return await _resolve_verse(ref, settings, client, _depth, preserve)
        items_coordinates = _verse_items_coordinates(parsed.path)
        if items_coordinates is not None:
            contract, token_id = items_coordinates
            return await _resolve_verse_items(ref, contract, token_id, settings, client, _depth, preserve)
        # Malformed /items/ paths (bad chain segment, address, or token id)
        # are not a recognized Verse shape — fall through to generic HTTP
        # handling below rather than treating them as Verse references.

    if parsed.scheme in {"http", "https"}:
        async with _static_fetch_slot(settings):
            return await _resolve_direct(ref, parsed.path, settings, client, _depth, preserve)

    return Resolved.failed(ref, note="unrecognized reference")


async def _resolve_ipfs(
    ref: str, cid: str, path: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    query = urlparse(ref).query
    public = f"{settings.ipfs_public_base}/ipfs/{cid}{path}"
    internal = f"{settings.ipfs_internal}/ipfs/{cid}{path}"
    native_ref = f"ipfs://{cid}{path}"
    if query:
        public = f"{public}?{query}"

    # Even a familiar suffix is only a rendering hint.  A successful resolve
    # means Kubo can serve the requested artifact now.
    headers = await probe_headers(client, internal)
    if headers is None:
        # Kubo answers an unslashed directory HEAD with a 301, which the
        # non-redirecting shared client reports as a failed probe. Ask the
        # API-side listing before concluding the artifact is unavailable.
        descended = await _resolve_ipfs_dir(ref, cid, path, settings, client, depth, preserve)
        if descended is not None:
            return descended
        return Resolved.failed(
            ref, resolved_url=public, provider="ipfs", source_kind="ipfs", final_ref=native_ref,
            note="local IPFS backend cannot serve this artifact", failure_reason=ResolutionFailure.PROBE_FAILED,
        )
    seg = (path or cid).rsplit("/", 1)[-1]
    ext = extension_of(seg)
    content_type = headers.get("content-type")
    main = _main_content_type(content_type)

    if ext == "json" or main == "application/json":
        return await _resolve_token_metadata(
            ref, internal, "ipfs", settings, client, depth, preserve,
            source_kind="ipfs", final_ref=native_ref,
        )
    if main is None:
        # Kubo answers a directory HEAD with 200 and no Content-Type (files
        # always carry one): list the directory and descend.
        descended = await _resolve_ipfs_dir(ref, cid, path, settings, client, depth, preserve)
        if descended is not None:
            return descended
    if main == "text/html":
        status, note = await _audit_runtime_html(internal, settings, client)
        return Resolved(
            ref, public, "send", "ipfs", True, content_type=content_type,
            note=note, source_kind="ipfs", final_ref=native_ref, status=status,
            integrity={"algorithm": "ipfs-cid", "digest": cid},
        )

    hinted_ext = ext_from_content_type(content_type)
    if hinted_ext and not query and ext not in KNOWN_EXTENSIONS:
        public = f"{public}?filename=art.{hinted_ext}"
    method = infer_playback_method(path or cid)
    return Resolved(
        ref, public, method, "ipfs", True, content_type=content_type,
        source_kind="ipfs", final_ref=native_ref,
        status=ResolutionStatus.LIVE_DEPENDENT if method == "send" else ResolutionStatus.READY,
        # A CID names an IPLD graph, not necessarily one flat byte stream.
        integrity={"algorithm": "ipfs-cid", "digest": cid},
    )


async def _resolve_ipfs_dir(
    ref: str, cid: str, path: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved | None:
    """Descend into a UnixFS directory: index.html when present, else the
    largest file child, and recurse.

    A bare directory CID otherwise reaches renderers as the gateway's listing
    page — the original iframe bug. An index.html marks a web bundle (the
    fxhash generator shape) and always wins, whatever its size; the
    largest-child heuristic and its child cap only apply to plain media
    wrappers. Uses Kubo's machine-readable `ls` (the seeding surface already
    requires the API), whose links carry sizes, so no per-child probing is
    needed. The submitted query string (an fxhash seed, say) rides along into
    the descended ref. Returns None when the listing can't be fetched or
    looks like more than a media wrapper; the caller falls back to the plain
    gateway URL.
    """
    try:
        response = await client.post(
            f"{settings.ipfs_api}/api/v0/ls",
            params={"arg": f"/ipfs/{cid}{path}"},
        )
        response.raise_for_status()
        objects = response.json().get("Objects") or []
        links = (objects[0].get("Links") or []) if objects else []
    except (httpx.HTTPError, ValueError, AttributeError, IndexError, KeyError):
        return None

    files = [link for link in links if link.get("Type") == 2 and link.get("Name")]
    if not files:
        return None

    index = next((link for link in files if link["Name"] == "index.html"), None)
    if index is None and len(files) > _MAX_DIR_CHILDREN:
        return None

    chosen = index or max(files, key=lambda link: link.get("Size") or 0)
    target = f"ipfs://{cid}{path.rstrip('/')}/{quote(str(chosen['Name']))}"
    query = urlparse(ref).query
    if query:
        target = f"{target}?{query}"
    inner = await resolve_ref(target, settings, client, depth + 1, preserve=preserve)
    return replace(inner, original_ref=ref)


async def _resolve_arweave(
    ref: str, txid: str, path: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    # The path is part of the identity: Arweave path manifests resolve
    # txid/sub/path to a distinct resource (e.g. per-token metadata files
    # beneath one manifest txid).
    query = urlparse(ref).query
    public = f"{settings.arweave_public_base}/arweave/{txid}{path}"
    native_ref = f"ar://{txid}{path}"
    if query:
        public = f"{public}?{query}"

    internal = f"{settings.arweave_internal.rstrip('/')}/{txid}{path}"
    headers = await probe_headers(client, internal, timeout=settings.arweave_cold_timeout)
    if headers is None:
        return Resolved.failed(
            ref, resolved_url=public, provider="arweave", source_kind="arweave", final_ref=native_ref,
            note="local AR.IO backend cannot serve this artifact", failure_reason=ResolutionFailure.PROBE_FAILED,
        )
    content_type = headers.get("content-type")
    main = _main_content_type(content_type)

    integrity = _arweave_integrity(headers)
    if main in {"application/json", "application/x.arweave-manifest+json"}:
        return await _resolve_token_metadata(
            ref, internal, "arweave", settings, client, depth, preserve,
            source_kind="arweave", final_ref=native_ref,
        )
    if main == "text/html":
        status, note = await _audit_runtime_html(internal, settings, client)
        return Resolved(
            ref, public, "send", "arweave", True, content_type=content_type,
            note=note, source_kind="arweave", final_ref=native_ref,
            status=status, integrity=integrity,
        )
    return Resolved(
        ref, public, "play", "arweave", True, content_type=content_type,
        source_kind="arweave", final_ref=native_ref,
        status=ResolutionStatus.READY, integrity=integrity,
    )


async def _resolve_direct(
    ref: str, path: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    seg = path.rsplit("/", 1)[-1]
    if not await _dns_fetch_allowed(ref, settings):
        # Everything past here fetches/probes the URL — resolve DNS first and
        # refuse internal/private answers before any connection.
        return Resolved.failed(ref, note="refusing to fetch internal/private URL")
    if extension_of(seg) == "json":
        return await _resolve_token_metadata(ref, ref, "token-metadata", settings, client, depth, preserve)

    try:
        async with _safe_stream(client, "GET", ref, settings) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type")
            main = _main_content_type(content_type)
            if main != "application/json":
                entry = await _store_http_media(response, ref, seg or None, settings, preserve)
                method = "send" if main == "text/html" else infer_playback_method(path)
                return _static_media_result(ref, entry, "http", content_type, method, settings)
            metadata = json.loads(await _bounded_body(response, settings.fetch_max_bytes))
        return await _resolve_metadata(ref, metadata, "token-metadata", settings, client, depth, preserve)
    except CacheQuotaError as exc:
        return Resolved.failed(
            ref, provider="http", note=f"media cache admission failed: {exc}",
            source_kind="http", final_ref=ref,
        )
    except (httpx.HTTPError, ValueError, OSError) as exc:
        return Resolved.failed(
            ref, provider="http", note=f"media fetch failed: {exc}",
            source_kind="http", final_ref=ref,
        )


async def _store_http_media(
    response: httpx.Response, ref: str, filename: str | None, settings: Settings, preserve: bool
) -> dict[str, object]:
    """Stream media to disk before handing it to the static store."""
    store = StaticStore(settings.static_root, settings.static_cache_max_bytes)
    store.root.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=store.root, prefix=".fetch-", delete=False) as output:
            temporary = Path(output.name)
            async for chunk in _bounded_chunks(response, settings.static_max_bytes):
                output.write(chunk)
        return store.put_file(
            temporary,
            media_type=response.headers.get("content-type"),
            filename=filename,
            source_ref=ref,
            storage_status="stored" if preserve else "cached",
        )
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _static_media_result(
    ref: str, entry: dict[str, object], provider: str, content_type: str | None,
    method: str, settings: Settings,
) -> Resolved:
    base = settings.ipfs_public_base.rstrip("/")
    return Resolved(ref, f"{base}/media/{entry['id']}", method, provider, True,
        content_type=content_type, source_kind=provider, final_ref=ref,
        status=ResolutionStatus.LIVE_DEPENDENT if _main_content_type(content_type) == "text/html" else ResolutionStatus.READY,
        integrity={"algorithm": "sha256", "digest": str(entry["digest"])})


def _arweave_integrity(headers: httpx.Headers) -> dict[str, str] | None:
    """The AR.IO data digest, when its successful response exposes one."""
    digest = headers.get("content-digest") or headers.get("x-ar-io-digest")
    return {"algorithm": "arweave-data-digest", "digest": digest} if digest else None


async def _metadata_json(url: str, ref: str, settings: Settings, client: httpx.AsyncClient) -> Any:
    ar = arweave_parts(ref)
    document = json.loads(await _bounded_text(client, url, settings.fetch_max_bytes, settings))
    if not ar:
        return document

    # AR.IO may return the manifest itself (sometimes inside an AO envelope)
    # instead of the requested entry. Follow at most one local transaction.
    txid, path = ar
    for hop in range(2):
        if isinstance(document, dict) and "raw-id" in document and "body" in document:
            body = document["body"]
            if not isinstance(body, str):
                raise ValueError("Invalid Arweave metadata body")
            document = json.loads(body)
        if not isinstance(document, dict) or document.get("manifest") != "arweave/paths":
            return document
        if hop:
            raise ValueError("Nested Arweave metadata manifest")
        index = document.get("index")
        key = unquote(path.removeprefix("/")) or (index.get("path") if isinstance(index, dict) else None)
        paths = document.get("paths")
        entry = paths.get(key) if isinstance(paths, dict) and isinstance(key, str) else None
        target = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", target) or target == txid:
            raise ValueError("Missing or invalid Arweave manifest entry")
        url = f"{settings.arweave_internal.rstrip('/')}/{target}"
        text = await _bounded_text(client, url, settings.fetch_max_bytes, settings)
        try:
            document = json.loads(text)
        except ValueError:
            # The entry was read; it is a page or media file, not a metadata document.
            raise ValueError("Arweave manifest entry is not JSON metadata") from None


async def _resolve_token_metadata(
    ref: str,
    fetch_url: str,
    provider: str,
    settings: Settings,
    client: httpx.AsyncClient,
    depth: int,
    preserve: bool,
    *,
    source_kind: str | None = None,
    final_ref: str | None = None,
) -> Resolved:
    """Resolve metadata while retaining a recognized native identity on failure."""
    failure = {"source_kind": source_kind, "final_ref": final_ref}
    if not await _dns_fetch_allowed(fetch_url, settings):
        return Resolved.failed(
            ref, provider=provider,
            note="refusing to fetch internal/private URL", **failure,
        )
    try:
        metadata = await _metadata_json(fetch_url, final_ref or ref, settings, client)
    except (httpx.HTTPError, ValueError) as exc:
        return Resolved.failed(
            ref, provider=provider,
            note=f"metadata fetch failed: {exc}", **failure,
        )
    return await _resolve_metadata(ref, metadata, provider, settings, client, depth, preserve, **failure)


async def _resolve_metadata(
    ref: str, metadata: Any, provider: str, settings: Settings, client, depth: int, preserve: bool,
    *, source_kind: str | None = None, final_ref: str | None = None,
) -> Resolved:
    if not isinstance(metadata, dict):
        return Resolved.failed(ref, provider=provider, note="metadata is not a JSON object",
                               source_kind=source_kind, final_ref=final_ref)
    name = metadata.get("name")
    title = name if isinstance(name, str) else None

    target = await _identify_media(metadata, settings, client)
    if target is None:
        return Resolved.failed(
            ref, provider=provider, title=title,
            note="metadata has no animation/image field",
        )

    inner = await resolve_ref(target, settings, client, depth + 1, preserve=preserve)
    return replace(inner, original_ref=ref, provider=provider, title=title or inner.title)


def _data_uri_parts(ref: str) -> tuple[str, bool, str] | None:
    if not ref.startswith("data:"):
        return None
    comma = ref.find(",", 5)
    if comma == -1:
        return None
    mediatype, *params = ref[5:comma].split(";")
    is_base64 = any(p.strip().lower() == "base64" for p in params)
    return mediatype.strip().lower() or "text/plain", is_base64, ref[comma + 1:]


def _decode_data_payload(payload: str, is_base64: bool, limit: int, *, metadata: bool = False) -> bytes:
    # Bound the allocation before decoding, then check the actual byte count.
    encoded_limit = (limit + 2) // 3 * 4 if is_base64 else limit * 3
    if len(payload) > encoded_limit:
        raise ValueError("data: URI exceeds configured size limit")
    try:
        data = base64.b64decode(payload, validate=not metadata) if is_base64 else unquote_to_bytes(payload)
    except ValueError as exc:
        raise ValueError(f"data: URI decode failed: {exc}") from exc
    if len(data) > limit:
        prefix = "data: URI decode failed: " if metadata else ""
        raise ValueError(f"{prefix}data: URI exceeds configured size limit")
    return data


def _inline_metadata(payload: str, is_base64: bool, limit: int) -> Any:
    data = _decode_data_payload(payload, is_base64, limit, metadata=True)
    # Retain the metadata reader's tolerance for malformed UTF-8, while
    # bounding the result even when replacement characters grow it.
    text = data.decode("utf-8", errors="replace")
    try:
        if len(text.encode("utf-8")) > limit:
            raise ValueError("data: URI exceeds configured size limit")
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"data: URI decode failed: {exc}") from exc


async def read_token_metadata(
    token_uri: str, settings: Settings, client: httpx.AsyncClient
) -> dict[str, Any] | None:
    """Read a current chain-derived token URI as a bounded JSON object.

    This is shared by wallet enumeration and the resolver so Ethereum indexers
    never become the authority for mutable token metadata. None means the
    contract returned a pointer whose metadata cannot currently be read; the
    caller must not silently replace it with an indexer's stale copy.
    """
    try:
        if token_uri.startswith("data:"):
            parts = _data_uri_parts(token_uri)
            if parts is None or parts[0] != "application/json":
                return None
            _, is_base64, payload = parts
            metadata = _inline_metadata(payload, is_base64, settings.data_max_bytes)
        else:
            metadata = await _metadata_json(_internal_fetch_url(token_uri, settings), token_uri, settings, client)
    except (httpx.HTTPError, ValueError):
        return None
    return metadata if isinstance(metadata, dict) else None


async def _resolve_data_uri(
    ref: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    """RFC 2397 data: URIs — the tokenURI form of fully on-chain works.

    JSON metadata is decoded and recursed into like any other tokenURI;
    anything else (inline SVG, HTML, images) is stored as playable bytes.
    """
    parts = _data_uri_parts(ref)
    if parts is None:
        return Resolved.failed(ref, provider="data", note="malformed data: URI", final_ref=ref)
    mediatype, is_base64, payload = parts

    if mediatype == "application/json":
        try:
            metadata = _inline_metadata(payload, is_base64, settings.data_max_bytes)
        except ValueError as exc:
            return Resolved.failed(ref, provider="data", note=str(exc), final_ref=ref)
        return await _resolve_metadata(ref, metadata, "data", settings, client, depth, preserve, final_ref=ref)

    try:
        data = _decode_data_payload(payload, is_base64, settings.data_max_bytes)
    except ValueError as exc:
        return Resolved.failed(ref, provider="data", note=str(exc), final_ref=ref)
    try:
        entry = StaticStore(settings.static_root, settings.static_cache_max_bytes).put(
            data,
            media_type=mediatype,
            filename=None,
            source_ref=ref,
            storage_status="stored" if preserve else "cached",
        )
    except CacheQuotaError as exc:
        return Resolved.failed(ref, provider="data", note=f"media cache admission failed: {exc}", final_ref=ref)
    method = "send" if mediatype == "text/html" else "play"
    return _static_media_result(ref, entry, "data", mediatype, method, settings)


def pick_media_field(metadata: dict[str, Any]) -> str | None:
    for key in _ANIMATION_FIELDS:
        value = metadata.get(key)
        if isinstance(value, str) and value:
            return value
    return None


async def _identify_media(metadata: dict[str, Any], settings: Settings, client) -> str | None:
    """Choose the media reference without fetching its body or storing it."""
    animation = pick_media_field(metadata)
    if animation is not None:
        return animation
    candidates: list[str] = []
    for key in _IMAGE_FIELDS:
        value = metadata.get(key)
        if isinstance(value, str) and value and value not in candidates:
            if value.startswith(("http://", "https://")) and not await _dns_fetch_allowed(value, settings):
                continue  # metadata-supplied URL pointing somewhere internal
            candidates.append(value)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    async def size(candidate: str) -> int:
        try:
            async with _safe_stream(client, "HEAD", _internal_fetch_url(candidate, settings), settings) as response:
                response.raise_for_status()
                return int(response.headers.get("content-length", "-1"))
        except (httpx.HTTPError, ValueError):
            return -1
    sizes = await asyncio.gather(*(size(candidate) for candidate in candidates))
    best = max(range(len(candidates)), key=lambda i: sizes[i])
    return candidates[best] if sizes[best] >= 0 else candidates[0]


def _verse_scrape_urls(ref: str) -> list[str]:
    """The page as given, plus the base artwork page when `ref` is an edition
    sub-page (/artworks/<id>/<edition>) — edition pages carry only the
    site-generic og:image while the base page has the artwork's."""
    parsed = urlparse(ref)
    parts = parsed.path.split("/")
    urls = [ref]
    if len(parts) > 3:
        urls.append(urlunparse(parsed._replace(path="/".join(parts[:3]), query="", fragment="")))
    return urls


def _extract_verse_chain_coordinates(text: str) -> tuple[str, int] | None:
    """(contract address, token id) if the page names both, else None.

    A contract address alone is not a usable coordinate: unsold/primary-market
    Verse artworks carry one with no token minted against it yet.
    """
    contract_match = _CONTRACT_ADDRESS_RE.search(text)
    token_match = _TOKEN_ID_RE.search(text)
    if not contract_match or not token_match:
        return None
    return contract_match.group(1), int(token_match.group(1))


def _verse_items_coordinates(path: str) -> tuple[str, int] | None:
    """(contract address, token id) from a `/items/ethereum/<addr>/<id>` path,
    else None. Only the "ethereum" chain segment is recognized today; a
    different chain, a malformed address, or a non-numeric token id is not
    treated as a Verse chain reference at all — the caller falls through to
    generic URL handling instead.
    """
    match = _ITEMS_PATH_RE.match(path)
    if not match:
        return None
    chain, address, token_id = match.groups()
    if chain != "ethereum" or not _HEX_ADDRESS_RE.match(address) or not token_id.isdigit():
        return None
    return address, int(token_id)


def _encode_uint256_call(selector_hex: str, token_id: int) -> str:
    return f"0x{selector_hex}{token_id:064x}"


def _decode_abi_string(data: bytes) -> str | None:
    """Minimal ABI decode of a single dynamic `string` return value:
    [32B offset][32B length][bytes, right-padded]. Anything short or
    inconsistent decodes to None — a revert or an unexpected return shape
    degrades resolution, it does not raise.
    """
    if len(data) < 64:
        return None
    offset = int.from_bytes(data[0:32], "big")
    if offset + 32 > len(data):
        return None
    length = int.from_bytes(data[offset:offset + 32], "big")
    start = offset + 32
    if start + length > len(data):
        return None
    return data[start:start + length].decode("utf-8", errors="replace")


_ERC721_TOKEN_URI_SELECTOR = "c87b56dd"  # tokenURI(uint256)
_ERC1155_URI_SELECTOR = "0e89341c"  # uri(uint256)


async def _eth_call(client, settings: Settings, contract: str, call_data: str) -> bytes | None:
    """POST a plain JSON-RPC eth_call to the operator-configured endpoint.

    None on any transport error, RPC error, or revert (empty/absent result):
    chain lookups degrade like every other network step in this module, they
    never raise. The RPC URL is operator configuration, not a user-supplied
    ref, so this call skips the SSRF DNS-pinning used for untrusted fetches
    (the same treatment given to `settings.ipfs_api`/`ipfs_internal`).
    """
    try:
        response = await client.post(
            settings.eth_rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": contract, "data": call_data}, "latest"],
            },
            timeout=settings.http_timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if (
        payload.get("error")
        or not isinstance(result, str)
        or not result.startswith("0x")
        or result == "0x"
    ):
        return None
    try:
        return bytes.fromhex(result[2:])
    except (TypeError, ValueError):
        return None


async def ethereum_token_uri(
    client: httpx.AsyncClient,
    settings: Settings,
    contract: str,
    token_id: int,
    standard: str | None = None,
) -> str | None:
    """Read the current ERC-721 tokenURI or ERC-1155 uri from Ethereum.

    A discovered token standard chooses the first selector, avoiding the wrong
    result from hybrid contracts that expose both. Unknown or non-standard
    contracts retain the ERC-721-then-ERC-1155 compatibility fallback. The
    ERC-1155 `{id}` expansion is applied whenever that selector succeeds.
    """
    normalized = (standard or "").upper()
    if normalized == "ERC-1155":
        selectors = (_ERC1155_URI_SELECTOR,)
    elif normalized == "ERC-721":
        selectors = (_ERC721_TOKEN_URI_SELECTOR,)
    else:
        selectors = (_ERC721_TOKEN_URI_SELECTOR, _ERC1155_URI_SELECTOR)
    for selector in selectors:
        data = await _eth_call(
            client, settings, contract, _encode_uint256_call(selector, token_id)
        )
        if data is None:
            continue
        uri = _decode_abi_string(data)
        if uri:
            return (
                uri.replace("{id}", format(token_id, "064x"))
                if selector == _ERC1155_URI_SELECTOR
                else uri
            )
    return None


async def _resolve_token_uri(
    ref: str, token_uri: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    """Resolve a discovered tokenURI (page-scraped or chain-derived) into
    media, tagged as a verse-provider result.

    `_resolve_token_metadata` already fetches ipfs/ar/http metadata and
    recurses into its media, and on failure reports the canonical ref it
    could not reach rather than nothing — exactly the disclosure this needs.
    `data:` URIs carry their metadata inline; `resolve_ref` already knows how
    to decode and recurse into those, so it is reused here instead of
    duplicating that decode.
    """
    if token_uri.startswith("data:"):
        inner = await resolve_ref(token_uri, settings, client, depth + 1, preserve=preserve)
        return replace(inner, original_ref=ref, provider="verse")

    ipfs = ipfs_parts(token_uri)
    arweave = arweave_parts(token_uri)
    source_kind = "ipfs" if ipfs is not None else "arweave" if arweave is not None else None
    final_ref = (
        f"ipfs://{ipfs[0]}{ipfs[1]}" if ipfs is not None
        else f"ar://{arweave[0]}{arweave[1]}" if arweave is not None else None
    )
    return await _resolve_token_metadata(
        ref, _internal_fetch_url(token_uri, settings), "verse", settings, client, depth, preserve,
        source_kind=source_kind, final_ref=final_ref,
    )


def _disclose_dead_chain_ref(result: Resolved, dead_chain: Resolved | None) -> Resolved:
    """Carry forward a chain-found-but-unreachable canonical ref.

    Chain resolution may discover a real tokenURI on-chain and still fail to
    reach its metadata or media (dead pointer, cold storage gone). `result`
    is whatever the scrape fallback produced — playable or not — but the
    catalogue must never look like a scrape rendition (or an empty failure)
    is the canonical source. `dead_chain` is that failed chain `Resolved`;
    its `final_ref` names what SHOULD exist and its `note` says why it
    doesn't.
    """
    if dead_chain is None:
        return result
    outcome = "showing verse scrape fallback" if result.resolved else "no scrape fallback available either"
    disclosure = f"on-chain canonical ref {dead_chain.final_ref} unreachable ({dead_chain.note}); {outcome}"
    note = f"{result.note}; {disclosure}" if result.note else disclosure
    return replace(result, note=note, final_ref=dead_chain.final_ref or result.final_ref)


async def _resolve_verse_chain_or_none(
    ref: str, contract: str, token_id: int, settings: Settings, client, depth: int, preserve: bool
) -> Resolved | None:
    """Attempt chain-first resolution for known (contract, token_id)
    coordinates.

    None means chain resolution simply isn't available here (RPC disabled,
    or the call reverted/failed with no usable tokenURI) — the caller treats
    that exactly like "no chain coordinates". A non-None result that is
    itself unresolved means a real on-chain tokenURI WAS found but its
    metadata/media is unreachable — that disclosure must not be dropped.
    """
    if not settings.eth_rpc_url:
        return None
    chain_token_uri = await ethereum_token_uri(client, settings, contract, token_id)
    if not chain_token_uri:
        return None
    return await _resolve_token_uri(ref, chain_token_uri, settings, client, depth, preserve)


async def _scrape_verse_media(
    ref: str, text: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved | None:
    """The first of tokenUri / iframeUrl / og:image found in a Verse page's
    markup, resolved into media — or None if the page yields nothing
    playable. Shared by artwork-page and items-URL resolution: both fall
    back to this exact scrape when chain resolution can't be used.
    """
    token_uri = _extract_embedded_value(text, "tokenUri")
    if token_uri:
        return await _resolve_token_uri(ref, token_uri, settings, client, depth, preserve)

    iframe_url = _extract_embedded_value(text, "iframeUrl")
    if iframe_url:
        inner = await resolve_ref(iframe_url, settings, client, depth + 1, preserve=preserve)
        return replace(inner, original_ref=ref, provider="verse", playback_method="send")

    for match in _META_IMAGE_RE.finditer(text):
        image_url = html.unescape(match.group(1))
        if urlparse(image_url).path == "/opengraph-image.png":
            continue  # verse's site-wide default, not the artwork
        inner = await resolve_ref(_to_verse_source_url(image_url), settings, client, depth + 1, preserve=preserve)
        return replace(inner, original_ref=ref, provider="verse")

    return None


async def _resolve_verse(
    ref: str, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    """Resolve a Verse artwork page, including works that are not minted yet.

    Unminted works may have no contract/token coordinates, so the absence of
    coordinates is not itself an error. In that case the page scrape checks
    embedded tokenUri, then iframeUrl, then og:image. A work that exposes only
    og:image therefore resolves to its static preview until a canonical token
    URI or runtime URL becomes available.
    """
    note = "no tokenUri/iframeUrl/og:image found in verse page"
    dead_chain: Resolved | None = None
    for page_url in _verse_scrape_urls(ref):
        try:
            text = await _bounded_text(client, page_url, settings.fetch_max_bytes, settings)
        except (httpx.HTTPError, ValueError) as exc:
            note = f"verse fetch failed: {exc}"
            continue

        if dead_chain is None:
            coordinates = _extract_verse_chain_coordinates(text)
            if coordinates is not None:
                chain_result = await _resolve_verse_chain_or_none(ref, *coordinates, settings, client, depth, preserve)
                if chain_result is not None:
                    if chain_result.resolved:
                        return chain_result
                    # A real on-chain tokenURI was found but its metadata/media
                    # is unreachable: fall through to the scrape chain below
                    # for playability, carrying disclosure of what's missing.
                    dead_chain = chain_result

        scraped = await _scrape_verse_media(ref, text, settings, client, depth, preserve)
        if scraped is not None:
            return _disclose_dead_chain_ref(scraped, dead_chain)

    return _disclose_dead_chain_ref(
        Resolved.failed(ref, playback_method="send", provider="verse", note=note), dead_chain,
    )


async def _resolve_verse_items(
    ref: str, contract: str, token_id: int, settings: Settings, client, depth: int, preserve: bool
) -> Resolved:
    """`/items/ethereum/<contract>/<tokenId>` already names its chain
    coordinates in the URL: skip page scraping and go straight to the chain.

    Unlike an artwork page (`_resolve_verse`), there is no guaranteed
    og:image to fall back to here — only the /items/ page itself, fetched
    and scraped the same way, and used only if it actually yields something.
    Total failure names the coordinates that were tried, so the catalogue
    records what was attempted even when nothing plays.
    """
    coordinates_desc = f"contract {contract} token {token_id}"
    chain_result = await _resolve_verse_chain_or_none(ref, contract, token_id, settings, client, depth, preserve)
    if chain_result is not None and chain_result.resolved:
        return chain_result
    dead_chain = chain_result

    try:
        text = await _bounded_text(client, ref, settings.fetch_max_bytes, settings)
    except (httpx.HTTPError, ValueError) as exc:
        note = f"chain resolution failed for {coordinates_desc}; items page fetch failed: {exc}"
        return _disclose_dead_chain_ref(Resolved.failed(ref, provider="verse", note=note), dead_chain)

    scraped = await _scrape_verse_media(ref, text, settings, client, depth, preserve)
    if scraped is not None:
        return _disclose_dead_chain_ref(scraped, dead_chain)

    note = f"chain resolution failed for {coordinates_desc}; no tokenUri/iframeUrl/og:image found on items page"
    return _disclose_dead_chain_ref(Resolved.failed(ref, provider="verse", note=note), dead_chain)
