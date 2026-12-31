import asyncio
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from resolver import ff1, inventory, mcp_server, wallets
from resolver.config import get_settings
from resolver.favorites import get_favorites
from resolver.mcp_server import mcp
from resolver.models import Account, AccountToken
from resolver.overrides import get_registry
from resolver.static_store import ResolutionStatus, StaticStore


def no_net() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD" and request.url.host == "127.0.0.1":
            return httpx.Response(200, headers={"content-type": "image/png"})
        if request.url.path == "/api/v0/pin/add":
            return httpx.Response(200, json={"Pins": ["bafyCID"]})
        raise AssertionError(f"unexpected network call: {request.url}")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def call(tool: str, args: dict) -> dict:
    content, _ = await mcp.call_tool(tool, args)
    return json.loads(content[0].text)


@pytest.fixture
def override_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_OVERRIDES_PATH", str(tmp_path / "overrides.toml"))
    monkeypatch.setenv("RESOLVER_IPFS_PUBLIC_BASE", "http://box:8080")
    get_settings.cache_clear()
    get_registry.cache_clear()
    yield
    get_settings.cache_clear()
    get_registry.cache_clear()


async def test_mcp_exposes_the_curated_tools():
    tools = {tool.name for tool in await mcp.list_tools()}
    assert tools == {
        "resolve",
        "lookup",
        "list_accounts",
        "add_account",
        "add_evm_accounts",
        "update_account",
        "remove_account",
        "refresh_account",
        "account_tokens",
        "classify_token",
        "wallet_tokens",
        "seed_wallet",
        "seed_status",
        "library_status",
        "list_overrides",
        "add_override",
        "remove_override",
        "list_favorites",
        "add_favorite",
        "remove_favorite",
        "dp1_playlist",
        "ff1_pair",
        "ff1_status",
        "ff1_display",
        "ff1_rotate",
        "ff1_volume",
        "ff1_sleep",
        "ff1_wake",
        "ff1_schedule",
    }


async def test_mcp_account_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    eth = "eip155:1:0x" + "aB" * 20
    address = "tz1" + "aB3" * 11
    tez = "tezos:NetXdQprcVkpaWU:" + address
    try:
        assert await call("list_accounts", {}) == {"count": 0, "accounts": []}
        for invalid in ("eip155:1:" + address, "eip155:1:alice.eth", "eip155:10:0x" + "a" * 40):
            with pytest.raises(Exception, match="CAIP-10"):
                await call("add_account", {"account_id": invalid})
        assert await call("add_account", {"account_id": eth, "label": "Artist"}) == {
            "account_id": eth.lower(), "added": True,
        }
        assert not (await call("add_account", {"account_id": eth.lower()}))["added"]
        await call("add_account", {"account_id": tez})
        saved = await call("list_accounts", {})
        assert saved["count"] == 2
        assert saved["accounts"][0]["label"] == "Artist"
        assert saved["accounts"][1] == {
            "account_id": tez, "chain_id": "tezos:NetXdQprcVkpaWU", "address": address, "label": None,
            "ens_name": None,
        }
        assert (await call("update_account", {"account_id": tez, "label": "Gallery"}))["updated"]
        assert (await call("remove_account", {"account_id": eth}))["removed"]
        assert not (await call("remove_account", {"account_id": eth}))["removed"]
        remaining = await call("list_accounts", {})
        assert remaining["count"] == 1
        assert remaining["accounts"][0]["label"] == "Gallery"
        await call("update_account", {"account_id": tez, "label": None})
        assert (await call("list_accounts", {}))["accounts"][0]["label"] is None
    finally:
        get_settings.cache_clear()


async def test_explicit_evm_chains_share_one_ens_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "0x" + "aB" * 20
    queries = []

    def resolve(request):
        queries.append(request.url.path)
        return httpx.Response(200, json={"resolved_address": {"hash": address}})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(resolve)) as client:
            monkeypatch.setattr(mcp_server, "_client", client)
            for chains in ([], ["ethereum", "unknown"]):
                with pytest.raises(Exception, match="chain"):
                    await call("add_evm_accounts", {"ref": "alice.eth", "chains": chains})
            assert (await call("list_accounts", {}))["count"] == 0
            eth = "eip155:1:" + address.lower()
            base = "eip155:8453:" + address.lower()
            await call("add_evm_accounts", {"ref": address, "chains": ["base"], "label": "Studio"})
            assert queries == []
            args = {"ref": "Alice.ETH", "chains": ["ethereum", "base", "ethereum"]}
            assert (await call("add_evm_accounts", args))["added"] == [eth]
            assert queries == ["/api/v1/1/domains/alice.eth"]
            assert (await call("add_evm_accounts", args))["added"] == []
            rows = (await call("list_accounts", {}))["accounts"]
            assert [r["account_id"] for r in rows] == [eth, base]
            assert all(r["ens_name"] == "alice.eth" for r in rows)
            assert rows[1]["label"] == "Studio"
            assert (await call("remove_account", {"account_id": base}))["removed"]
            address = "0x" + "c" * 40
            with pytest.raises(Exception, match="different address"):
                await call("add_evm_accounts", args)
            assert (await call("list_accounts", {}))["accounts"] == rows[:1]
    finally:
        get_settings.cache_clear()


async def test_tezos_inventory_and_reviews(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "tz1" + "aB3" * 11
    contract = "KT1" + "cD4" * 11
    args = {"account_id": "tezos:NetXdQprcVkpaWU:" + address}
    metadata = {"name": "Sea", "artifactUri": "ipfs://original", "displayUri": "ipfs://preview"}
    items = [{"id": i + 1, "contract": contract, "tokenId": str(i), "metadata": metadata if i == 0 else None}
             for i in range(201)]
    fail = False

    def handler(request):
        params = request.url.params
        assert request.url.path.endswith("/tokens/balances")
        assert params["account"] == address and params["balance.gt"] == "0"
        assert params["token.standard"] == "fa2" and params["sort.asc"] == "id"
        if fail and "offset.cr" in params:
            return httpx.Response(200, json={})
        page = [item for item in items if item["id"] > int(params.get("offset.cr", 0))]
        return httpx.Response(200, json=page[:int(params["limit"])])

    async def scan():
        assert (await call("refresh_account", args))["account_id"] == args["account_id"]
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", {**args, "classification": "all", "q": "sea"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            await call("add_account", args)
            result = await scan()
            assert result["total"] == 201 and result["metadata_missing"] == 200
            token, = result["tokens"]
            assert token["standard"] == "FA2" and token["metadata_source"] == "indexer"
            assert token["primary_ref"] == "ipfs://original" and token["classification"] == "unreviewed"
            await call("classify_token", {**args, "contract": contract, "token_id": "0",
                                          "classification": "art"})
            assert not (await call("account_tokens", {**args, "contract": contract.lower()}))["tokens"]
            fail = True
            items[0]["metadata"] = {"name": "Changed"}
            failed = await scan()
            assert failed["refresh_phase"] == "failed" and failed["holdings_at"] == result["holdings_at"]
            assert failed["tokens"][0]["name"] == "Sea"
            fail = False
            items[0]["metadata"] = None
            del items[1:]
            assert (await scan())["total"] == 1
            art, = (await call("account_tokens", {**args, "contract": contract}))["tokens"]
            assert art["name"] == "Sea" and art["classification"] == "art"
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


async def test_tezos_scan_resumes_and_isolates_unusable_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "tz1" + "aB3" * 11
    contract = "KT1" + "cD4" * 11
    args = {"account_id": "tezos:NetXdQprcVkpaWU:" + address}
    everything = {**args, "classification": "all"}
    items = [
        {"contract": contract, "tokenId": "1", "metadata": None},
        {"contract": contract, "tokenId": "2", "metadata": {"name": "Lone \ud800", "artifactUri": "ipfs://two"}},
        {"contract": contract, "tokenId": "3", "metadata": {
            "name": 7, "description": "Tide", "formats": {}, "artifactUri": "data:image/png;base64,AA",
        }},
    ]
    blocked = asyncio.Event()
    hold = True

    async def handler(request):
        if hold:
            blocked.set()
            await asyncio.Event().wait()
        return httpx.Response(200, content=json.dumps(items))

    async def finish():
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", everything)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            await call("add_account", args)
            await call("refresh_account", args)
            await asyncio.wait_for(blocked.wait(), 3)
            await inventory.cancel()
            stopped = await call("account_tokens", everything)
            assert stopped["refresh_phase"] == "holdings"
            assert stopped["holdings_at"] is None and stopped["total"] == 0
            base = "0x" + "b" * 40
            await call("add_account", {"account_id": "eip155:8453:" + base})
            with Session(StaticStore(str(tmp_path)).engine) as db, db.begin():
                db.get(Account, ("eip155:8453", base)).refresh_phase = "holdings"
            hold = False
            inventory.resume(get_settings(), client)  # a stray phase on Base must not stop startup
            assert list(inventory._running) == [address]
            saved = await finish()
            assert saved["refresh_phase"] is None and saved["metadata_missing"] == 2
            absent, unstorable, sparse = saved["tokens"]
            for row in (absent, unstorable):
                assert row["metadata_issue"] == "metadata_unreadable"
                assert row["name"] is row["primary_ref"] is row["metadata_at"] is None
            assert sparse["metadata_issue"] is sparse["name"] is sparse["primary_ref"] is None
            assert sparse["metadata_at"] and sparse["description"] == "Tide"
            assert (await call("account_tokens", {**everything, "q": "tide"}))["tokens"] == [sparse]
            items[0]["metadata"] = {"name": "Found", "displayUri": "ipfs://one"}
            await call("refresh_account", args)
            found = (await finish())["tokens"][0]
            assert found["name"] == "Found" and found["primary_ref"] == "ipfs://one"
            assert found["metadata_issue"] is None and found["metadata_at"]
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


async def test_tezos_inventory_saves_creator_credits_for_local_browsing(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "tz1" + "aB3" * 11
    contract = "KT1" + "cD4" * 11
    artist, partner = "tz1" + "eF5" * 11, "tz2" + "gH6" * 11
    args = {"account_id": "tezos:NetXdQprcVkpaWU:" + address}
    everything = {**args, "classification": "all"}
    items = [{"id": i, "contract": contract, "tokenId": str(i), "metadata": metadata} for i, metadata in enumerate([
        {"name": "Duet", "creators": [artist, partner]},
        {"name": "Solo", "creators": ["Studio North"], "authors": [artist]},
        {"name": "Uncredited"},
        None,
        {"name": "Odd", "creators": ["Lone \ud800"]},
    ], 1)]
    aliases = {address: "Collector", artist: "Ada"}  # the holder has an alias and is credited nowhere
    alias_status = 200
    requests = []
    asked = []

    def handler(request):
        requests.append(request.url.path.rsplit("/", 1)[-1])
        if requests[-1] == "accounts":
            asked.append(request.url.params["address.in"].split(","))
            return httpx.Response(alias_status, json=[{"address": a, "alias": aliases.get(a)}
                                                      for a in (address, *asked[-1])])
        return httpx.Response(200, content=json.dumps(items))

    async def scan():
        await call("refresh_account", args)
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", everything)

    def credit(address, name=None, source=None):
        return {"address": address, "name": name, "name_source": source}

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            await call("add_account", args)
            saved = await scan()
            assert requests == ["balances", "accounts"]  # one alias request for the whole scan
            assert asked == [[artist, partner]]  # never the holder
            duet, solo, uncredited, absent, odd = saved["tokens"]
            assert duet["creator_credits"] == [credit(artist, "Ada", "tzkt_alias"), credit(partner)]
            assert solo["creator_credits"] == [
                credit(None, "Studio North", "token_metadata"), credit(artist, "Ada", "tzkt_alias")]
            assert uncredited["creator_credits"] == [] and uncredited["metadata_at"]
            for row in (absent, odd):
                assert row["metadata_issue"] == "metadata_unreadable" and row["creator_credits"] is None
            requests.clear()
            assert await call("account_tokens", everything) == saved
            assert requests == []  # browsing reads the saved names
            # Duet's metadata now credits someone else while TzKT cannot name anyone.
            stranger = "tz3" + "jK7" * 11
            items[0]["metadata"] = {"name": "Duet", "creators": [stranger]}
            aliases[artist] = "Ada L."
            alias_status = 500
            unnamed = await scan()
            assert unnamed["refresh_phase"] is None and unnamed["holdings_at"] != saved["holdings_at"]
            duet, solo = unnamed["tokens"][:2]
            assert duet["creator_credits"] == [credit(stranger)]  # the saved "Ada" does not move to a new address
            assert solo["creator_credits"] == [credit(None, "Studio North", "token_metadata"), credit(artist)]
            alias_status = 200
            duet, solo = (await scan())["tokens"][:2]
            assert duet["creator_credits"] == [credit(stranger)]
            assert solo["creator_credits"][1] == credit(artist, "Ada L.", "tzkt_alias")
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


async def test_inventory_retries_unreadable_metadata_without_using_indexed_media(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "0x" + "1" * 40
    args = {"account_id": "eip155:1:" + address}
    token = {"address_hash": "0x" + "a" * 40, "type": "ERC-721", "name": "Print Deeds"}
    items = [{"id": i, "token": token, "metadata": {"name": "Stale", "image": "ipfs://old"}}
             for i in ("1", "2")]
    available = False

    def handler(request):
        if request.url.path == "/ipfs/meta/2":
            return httpx.Response(200, json={"name": "Recovered"}) if available else httpx.Response(504)
        assert request.url.path.endswith(f"/{address}/nft")
        return httpx.Response(200, json={"items": items})

    async def uri(client, settings, contract, token_id, standard):
        return None if token_id == 1 else "ipfs://meta/2"

    async def scan():
        await call("refresh_account", args)
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", {**args, "classification": "all", "q": "deeds"})

    monkeypatch.setattr(wallets, "ethereum_token_uri", uri)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            await call("add_account", args)
            first, second = (await scan())["tokens"]
            assert first["metadata_issue"] == "token_uri_unavailable" and first["token_uri"] is None
            assert second["metadata_issue"] == "metadata_unreadable" and second["token_uri"] == "ipfs://meta/2"
            for row in (first, second):
                assert row["collection_name"] == "Print Deeds"
                assert row["name"] is row["primary_ref"] is row["metadata_at"] is None
            available = True
            token["name"] = "New Deeds"
            saved = await scan()
            assert saved["metadata_missing"] == 1
            recovered = saved["tokens"][1]
            assert recovered["name"] == "Recovered" and recovered["metadata_issue"] is None
            assert recovered["collection_name"] == "New Deeds"
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


async def test_inventory_checkpoints_and_partial_scans(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "0x" + "1" * 40
    args = {"account_id": "eip155:1:" + address}
    contract = "0x" + "aB" * 20
    token = {"address_hash": contract, "type": "ERC-1155"}
    items = [{"id": str(i), "token": token} for i in (1, 2, 3)]
    pages = [{"items": items[:1], "next_page_params": {"id": 1}}, {"items": items[1:]}]
    reads = []
    blocked = asyncio.Event()

    def handler(request):
        assert request.url.path.endswith(f"/{address}/nft")
        return httpx.Response(200, json=pages.pop(0))

    async def uri(client, settings, contract, token_id, standard):
        reads.append(token_id)
        if token_id == 2 and reads.count(2) == 1:
            blocked.set()
            await asyncio.Event().wait()
        if token_id == 3 and reads.count(3) == 1:
            return None
        return 'data:application/json,' + json.dumps({
            'name': f'Piece {token_id}', 'image': f'https://gateway.example/ipfs/id{token_id}',
        })

    async def finish():
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", {**args, "classification": "all"})

    monkeypatch.setattr(wallets, "ethereum_token_uri", uri)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            with pytest.raises(Exception, match="Register"):
                await call("refresh_account", args)
            await call("add_evm_accounts", {"ref": address, "chains": ["ethereum", "base"]})
            with pytest.raises(Exception, match="Ethereum mainnet"):
                await call("refresh_account", {"account_id": "eip155:8453:" + address})
            assert (await call("account_tokens", args))["holdings_at"] is None
            await call("refresh_account", args)
            await asyncio.wait_for(blocked.wait(), 3)
            await inventory.cancel()
            partial = await call("account_tokens", {**args, "classification": "unreviewed"})
            assert partial["refresh_phase"] == "metadata" and partial["metadata_missing"] == 2
            inventory.resume(get_settings(), client)
            saved = await finish()
            assert saved["total"] == 3 and saved["metadata_missing"] == 0
            assert sorted(reads) == [1, 2, 2, 3, 3]
            assert saved["tokens"][0] == partial["tokens"][0]
            assert saved["tokens"][0]["token_uri"] is None
            pages.extend([{"items": items[:1], "next_page_params": {"id": 1}}, {}])
            await call("refresh_account", args)
            assert await finish() == {**saved, "refresh_phase": "failed"}
            pages.append({"items": items[1:]})
            await call("refresh_account", args)
            assert (await finish())["tokens"] == saved["tokens"][1:]
            assert len(reads) == 5
            StaticStore(str(tmp_path)).record_resolution(
                canonical_ref="ipfs://id3", ref="ipfs://id3", final_ref="ipfs://id3",
                media_path="/ipfs/id3", status=ResolutionStatus.READY,
            )
            pending = {**args, "classification": "unreviewed"}
            page = await call("account_tokens", {**pending, "contract": contract, "limit": 1})
            assert page["next_offset"] == 1
            found = await call("account_tokens", {**pending, "q": "piece 3"})
            assert found["tokens"] == (await call("account_tokens", {**pending, "offset": 1}))["tokens"]
            assert found["tokens"][0]["catalogue_status"] == "ready"
            assert not (await call("account_tokens", args))["tokens"]
            review = {**args, "contract": contract, "token_id": "2"}
            with pytest.raises(Exception, match="not in this account"):
                await call("classify_token", {**review, "token_id": "1", "classification": "art"})
            for label in ("spam", "non_art", "art"):
                await call("classify_token", {**review, "classification": label})
                result = await call("account_tokens", {**args, "classification": label})
                assert [t["token_id"] for t in result["tokens"]] == ["2"]
                assert (await call("account_tokens", pending))["tokens"] == found["tokens"]
            await call("remove_account", args)
            await call("add_account", args)
            assert (await call("account_tokens", args))["total"] == 0
            pages.append({"items": items[1:]})
            await call("refresh_account", args)
            await finish()
            assert (await call("account_tokens", args))["tokens"][0]["classification"] == "art"
            await call("classify_token", {**review, "classification": "unreviewed"})
            assert len((await call("account_tokens", pending))["tokens"]) == 2
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


async def test_inventory_isolates_unstorable_ethereum_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "0x" + "1" * 40
    args = {"account_id": "eip155:1:" + address}
    token = {"address_hash": "0x" + "a" * 40, "type": "ERC-721"}
    items = [{"id": str(i), "token": token} for i in (1, 2, 3)]
    documents = {
        1: {"name": "Lone \ud800", "image": "ipfs://one"},
        2: {"name": "Two", "description": "Lone \udfff", "image": "ipfs://two"},
        3: {"name": "Three", "image": "ipfs://three"},
    }

    def handler(request):
        assert request.url.path.endswith(f"/{address}/nft")
        return httpx.Response(200, json={"items": items})

    async def uri(client, settings, contract, token_id, standard):
        return "data:application/json," + json.dumps(documents[token_id])

    async def scan():
        await call("refresh_account", args)
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", {**args, "classification": "all"})

    monkeypatch.setattr(wallets, "ethereum_token_uri", uri)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            await call("add_account", args)
            saved = await scan()
            assert saved["refresh_phase"] is None and saved["metadata_missing"] == 2
            name, description, good = saved["tokens"]
            for row in (name, description):
                assert row["metadata_issue"] == "metadata_unreadable"
                assert row["name"] is row["description"] is row["primary_ref"] is row["metadata_at"] is None
            assert good["name"] == "Three" and good["primary_ref"] == "ipfs://three"
            assert good["metadata_issue"] is None and good["metadata_at"]
            documents[1]["name"] = "One"
            repaired = (await scan())["tokens"][0]
            assert repaired["name"] == "One" and repaired["metadata_issue"] is None
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


async def test_account_tokens_lists_a_stored_malformed_reference(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    address = "0x" + "1" * 40
    args = {"account_id": "eip155:1:" + address}
    store = StaticStore(str(tmp_path))
    try:
        await call("add_account", args)
        with Session(store.engine) as db, db.begin():
            db.add_all(AccountToken(
                chain_id="eip155:1", address=address, contract="0x" + "a" * 40, token_id=token_id,
                standard="ERC-721", primary_ref=ref, metadata_at="2026-01-01T00:00:00+00:00",
            ) for token_id, ref in (("1", "https://[bad"), ("2", "ipfs://good")))
        store.record_resolution(
            canonical_ref="ipfs://good", ref="ipfs://good", final_ref="ipfs://good",
            media_path="/ipfs/good", status=ResolutionStatus.READY,
        )
        malformed, good = (await call("account_tokens", {**args, "classification": "all"}))["tokens"]
        assert malformed["primary_ref"] == "https://[bad" and malformed["catalogue_status"] is None
        assert good["catalogue_status"] == "ready"
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("chain", ["eip155:1", "tezos:NetXdQprcVkpaWU"])
async def test_empty_scan_clears_holdings_only_when_the_next_scan_is_also_empty(tmp_path, monkeypatch, chain):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path))
    get_settings.cache_clear()
    ethereum = chain == "eip155:1"
    address = "0x" + "1" * 40 if ethereum else "tz1" + "aB3" * 11
    contract = "0x" + "a" * 40 if ethereum else "KT1" + "cD4" * 11
    args = {"account_id": f"{chain}:{address}"}
    held = [{"id": i, "token": {"address_hash": contract, "type": "ERC-721"}} if ethereum
            else {"contract": contract, "tokenId": i, "metadata": {"name": f"Piece {i}"}} for i in ("1", "2")]
    items = held
    status = 200
    reads = []

    def handler(request):
        return httpx.Response(status, json={"items": items} if ethereum else items)

    async def uri(client, settings, contract, token_id, standard):
        reads.append(token_id)
        return "data:application/json," + json.dumps({"name": f"Piece {token_id}"})

    async def scan():
        await call("refresh_account", args)
        await asyncio.wait_for(inventory._running[address], 3)
        return await call("account_tokens", {**args, "classification": "all"})

    monkeypatch.setattr(wallets, "ethereum_token_uri", uri)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        try:
            await call("add_account", args)
            first = await scan()
            assert first["refresh_phase"] is None
            assert [t["name"] for t in first["tokens"]] == ["Piece 1", "Piece 2"]
            items = []
            unconfirmed = await scan()
            assert unconfirmed == {**first, "refresh_phase": "empty_unconfirmed"}
            status = 500
            assert await scan() == {**first, "refresh_phase": "failed"}
            status = 200
            assert await scan() == unconfirmed  # the failed scan in between confirmed nothing
            items = held
            restored = await scan()
            assert restored["refresh_phase"] is None and restored["holdings_at"] != first["holdings_at"]
            assert [t["name"] for t in restored["tokens"]] == ["Piece 1", "Piece 2"]
            assert reads == ([1, 2] if ethereum else [])  # kept rows are not read again
            items = []
            assert (await scan())["refresh_phase"] == "empty_unconfirmed"
            cleared = await scan()
            assert cleared["total"] == 0 and cleared["refresh_phase"] is None
            assert cleared["holdings_at"] != restored["holdings_at"]
            still_empty = await scan()  # nothing is stored, so there is nothing to confirm
            assert still_empty["refresh_phase"] is None
            assert still_empty["holdings_at"] != cleared["holdings_at"]
        finally:
            await inventory.cancel()
            get_settings.cache_clear()


def test_mcp_transport_uses_nonlocal_request_origin(http_client, monkeypatch):
    """Exercise the real streamable-HTTP transport, not call_tool()."""
    async def stored(ref, _settings, _client, origin):
        return {"ref": ref, "media_url": f"{origin}/resolve?ref={ref}", "status": "ready"}, True

    monkeypatch.setattr(mcp_server.operations, "store_reference", stored)
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
    }}
    previous_base = http_client.base_url
    http_client.base_url = "http://curio.example"
    try:
        assert http_client.post("/mcp", headers=headers, json=initialize).status_code == 200
        assert http_client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized", "params": {},
        }).status_code == 202
        response = http_client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "resolve", "arguments": {"ref": "ipfs://bafyCID/a.png"}},
        })
    finally:
        http_client.base_url = previous_base
    assert response.status_code == 200
    assert "http://curio.example/resolve?ref=ipfs://bafyCID/a.png" in response.text


def test_mcp_transport_uses_trusted_forwarded_origin_and_guard(http_client, monkeypatch):
    """The mounted MCP transport and Host/Origin guard share proxy origin logic."""
    async def stored(ref, _settings, _client, origin):
        return {"ref": ref, "media_url": f"{origin}/resolve?ref={ref}", "status": "ready"}, True

    monkeypatch.setattr(mcp_server.operations, "store_reference", stored)
    monkeypatch.setenv("RESOLVER_TRUSTED_PROXY_CIDRS", "127.0.0.0/8")
    get_settings.cache_clear()
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "Host": "resolver.internal:8090",
        "Origin": "https://curio.example",
        "Forwarded": "for=198.51.100.7;proto=https;host=curio.example",
    }
    initialize = {"jsonrpc": "2.0", "id": 31, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
    }}
    old_client = http_client._transport.client
    http_client._transport.client = ("127.0.0.1", 50000)
    try:
        assert http_client.post("/mcp", headers=headers, json=initialize).status_code == 200
        assert http_client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized", "params": {},
        }).status_code == 202
        response = http_client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 32, "method": "tools/call",
            "params": {"name": "resolve", "arguments": {"ref": "ipfs://bafyCID/a.png"}},
        })
    finally:
        http_client._transport.client = old_client
        get_settings.cache_clear()
    assert response.status_code == 200
    assert "https://curio.example/resolve?ref=ipfs://bafyCID/a.png" in response.text


async def test_mcp_resolve_tool_round_trips():
    async with no_net() as client:
        mcp_server.set_client(client)
        payload = await call("resolve", {"ref": "ipfs://bafyCID/art.png"})
    assert payload["status"] == "ready"
    assert payload["final_ref"] == "ipfs://bafyCID/art.png"
    assert "/resolve?ref=" in payload["media_url"]


async def test_mcp_lookup_tool_found_and_playable(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path / "media"))
    get_settings.cache_clear()
    StaticStore(str(tmp_path / "media")).record_resolution(
        canonical_ref="ipfs://bafyOK/art.png",
        ref="ipfs://bafyOK/art.png",
        final_ref="ipfs://bafyOK/art.png",
        media_path="/ipfs/bafyOK/art.png",
        status=ResolutionStatus.READY,
        media_type="image/png",
    )
    try:
        found = await call("lookup", {"ref": "/ipfs/bafyOK/art.png"})  # any spelling
    finally:
        get_settings.cache_clear()
    assert found == {
        "found": True,
        "playable": True,
        "reason": None,
        "media_path": "/ipfs/bafyOK/art.png",
        "status": "ready",
        "media_type": "image/png",
    }


async def test_mcp_lookup_tool_found_and_not_playable(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path / "media"))
    get_settings.cache_clear()
    StaticStore(str(tmp_path / "media")).record_resolution(
        canonical_ref="ipfs://bafyDEAD/art.png",
        ref="ipfs://bafyDEAD/art.png",
        final_ref="ipfs://bafyDEAD/art.png",
        media_path="/ipfs/bafyDEAD/art.png",
        status=ResolutionStatus.FAILED,
        reason="providers gone",
    )
    try:
        found = await call("lookup", {"ref": "ipfs://bafyDEAD/art.png"})
    finally:
        get_settings.cache_clear()
    assert found["playable"] is False
    assert found["reason"] == "providers gone"


async def test_mcp_lookup_tool_unknown_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path / "media"))
    get_settings.cache_clear()
    try:
        found = await call("lookup", {"ref": "ipfs://bafyNEVERSEEN/art.png"})
    finally:
        get_settings.cache_clear()
    assert found == {"found": False}


async def test_mcp_override_tools_round_trip(override_env):
    async with no_net() as client:
        mcp_server.set_client(client)
        added = await call(
            "add_override",
            {
                "ref": "ipfs://bafyDEAD/art.png",
                "replacement": "ipfs://bafyALT/master.png",
                "status": "alternate-master",
                "note": "test master",
            },
        )
        assert added["replaced"] is False
        assert added["replacement_resolved"] is True

        listed = await call("list_overrides", {})
        assert listed["count"] == 1
        assert listed["entries"][0]["note"] == "test master"

        removed = await call("remove_override", {"ref": "/ipfs/bafyDEAD/art.png"})
        assert removed["removed"]["ref"] == "ipfs://bafyDEAD/art.png"
        assert (await call("list_overrides", {}))["count"] == 0


async def test_mcp_list_overrides_reports_the_recorded_mapping(override_env):
    # The verbatim TOML snapshot is REST-only (`GET /override?raw=1`); the
    # MCP listing carries the structured mapping.
    async with no_net() as client:
        mcp_server.set_client(client)
        await call(
            "add_override",
            {
                "ref": "ipfs://bafyDEAD/art.png",
                "replacement": "ipfs://bafyALT/master.png",
                "status": "alternate-master",
            },
        )
        listing = await call("list_overrides", {})
    assert listing["count"] == 1
    entry = listing["entries"][0]
    assert entry["ref"] == "ipfs://bafyDEAD/art.png"
    assert entry["replacement"] == "ipfs://bafyALT/master.png"


@pytest.fixture
def favorites_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_FAVORITES_PATH", str(tmp_path / "favorites.json"))
    get_settings.cache_clear()
    get_favorites.cache_clear()
    yield
    get_settings.cache_clear()
    get_favorites.cache_clear()


async def test_mcp_favorite_tools_round_trip(favorites_env):
    async with no_net() as client:
        mcp_server.set_client(client)
        added = await call(
            "add_favorite", {"ref": "ipfs://bafyFAV/art.png", "note": "living room"}
        )
        assert added["key"] == "ipfs://bafyFAV/art.png"
        assert added["resolved"] is True

        listed = await call("list_favorites", {})
        assert listed["count"] == 1
        assert listed["favorites"][0]["note"] == "living room"
        # entries arrive resolved — resolved_url is renderer-ready
        assert listed["favorites"][0]["resolved"] is True
        assert listed["favorites"][0]["resolved_url"].endswith("/ipfs/bafyFAV/art.png")

        removed = await call("remove_favorite", {"ref": "/ipfs/bafyFAV/art.png"})
        assert removed["removed"]["ref"] == "ipfs://bafyFAV/art.png"
        assert (await call("list_favorites", {}))["count"] == 0


async def test_mcp_add_favorite_response_matches_rest_shape(favorites_env):
    """Regression test: add_favorite once omitted resolved_url and
    playback_method that REST's POST /favorites always included."""
    async with no_net() as client:
        mcp_server.set_client(client)
        added = await call("add_favorite", {"ref": "ipfs://bafyFAV2/art.png"})
    assert added["resolved"] is True
    assert added["resolved_url"].endswith("/ipfs/bafyFAV2/art.png")
    assert added["playback_method"] == "play"


async def test_mcp_library_status_smoke(tmp_path, monkeypatch):
    # Arweave inventory now comes from the resolutions catalogue at
    # static_root — isolate it so another test's registered txid can't leak in.
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path / "media"))
    get_settings.cache_clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v0/pin/ls":
            return httpx.Response(200, json={"Keys": {"bafyA": {"Type": "recursive"}}})
        if request.url.path == "/api/v0/repo/stat":
            return httpx.Response(200, json={"RepoSize": 4096, "NumObjects": 12})
        if request.url.path == "/api/v0/id":
            return httpx.Response(200, json={"Addresses": []})
        if request.method == "GET" and request.url.host == "127.0.0.1":
            return httpx.Response(200)  # gateway reachability probes
        if request.method == "HEAD" and request.url.host == "127.0.0.1":
            return httpx.Response(200, headers={"x-cache": "HIT"})
        raise AssertionError(f"unexpected network call: {request.url}")

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            mcp_server.set_client(client)
            payload = await call("library_status", {})
    finally:
        get_settings.cache_clear()
    assert payload["ipfs"] == {"pinned": 1, "repo_size_bytes": 4096, "repo_objects": 12}
    assert payload["arweave"] == {"known_warmed": 0, "currently_cached": 0}
    assert payload["registry"] == {"overrides": None, "favorites": None}
    assert payload["gateways"]["healthy"] is True


async def test_mcp_override_tools_error_when_disabled(monkeypatch):
    monkeypatch.delenv("RESOLVER_OVERRIDES_PATH", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(Exception, match="RESOLVER_OVERRIDES_PATH"):
            await mcp.call_tool("list_overrides", {})
    finally:
        get_settings.cache_clear()


async def test_mcp_instructions_describe_the_service():
    instructions = mcp.instructions or ""
    assert "no user authentication" in instructions
    assert "public internet" in instructions
    assert "POST /resolve" in instructions


@pytest.fixture
def controller(tmp_path, monkeypatch):
    monkeypatch.setenv("RESOLVER_FF1_ROOT", str(tmp_path))
    monkeypatch.setenv("RESOLVER_STATIC_ROOT", str(tmp_path / "media"))
    monkeypatch.setenv("RESOLVER_PUBLIC_BASE_URL", "http://192.168.2.3:8090")
    monkeypatch.setattr(ff1, "_pairing", None)
    monkeypatch.setattr(ff1, "_pair_error", "")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


async def test_ff1_version_check_is_opt_in(controller, monkeypatch):
    async def run(*args):
        assert args == ("ff-cli", "--version")
        return b"4.9.1\n"

    requests = []

    def registry(request):
        requests.append(request.url.host)
        return httpx.Response(200, json={"version": "4.10.0"})

    monkeypatch.setattr(ff1, "_run", run)
    async with httpx.AsyncClient(transport=httpx.MockTransport(registry)) as client:
        monkeypatch.setattr(mcp_server, "_client", client)
        assert "cli" not in await call("ff1_status", {})
        result = await call("ff1_status", {"check_updates": True})
    assert requests == ["registry.npmjs.org"]
    assert result["cli"] == {"installed": "4.9.1", "latest": "4.10.0", "update_available": True}


def save_controller(directory):
    controllers = directory / "ff-cli" / "controllers"
    controllers.mkdir(parents=True)
    (controllers / "FF1-ABCD1234.json").write_text('{"deviceId":"FF1-ABCD1234"}')


@pytest.mark.parametrize("marker", [True, False])
async def test_partial_pairing_requires_recovery(controller, marker):
    if marker:
        (controller / "paired").touch()
    else:
        save_controller(controller)
    with pytest.raises(Exception, match="restore the full FF1 directory"):
        await call("ff1_status", {})
    with pytest.raises(Exception, match="Incomplete FF1 pairing"):
        await call("ff1_pair", {"device_id": "FF1-ABCD1234", "address": "192.168.2.4"})
    assert not (controller / "ff-cli" / "config.json").exists()


@pytest.mark.parametrize("approved", [True, False])
async def test_pair_waits_for_owner_without_blocking_mcp(controller, monkeypatch, approved):
    args = {"device_id": "FF1-ABCD1234", "address": "192.168.2.4"}
    assert (await call("ff1_status", {}))["state"] == "unpaired"
    with pytest.raises(Exception, match="private LAN"):
        await call("ff1_pair", {**args, "address": "127.0.0.1"})
    with pytest.raises(Exception, match="ff1_pair"):
        await call("ff1_sleep", {})

    decision = asyncio.Event()

    class Process:
        stdout = asyncio.StreamReader()
        returncode = None

        async def communicate(self):
            await decision.wait()
            if approved:
                save_controller(controller)
            self.returncode = 0 if approved else 1
            return b"", b"declined"

    async def start(*cmd):
        assert cmd[:4] == ("ff-cli", "device", "pair", args["device_id"])
        proc = Process()
        proc.stdout.feed_data(
            b"  https://link.feralfile.com/controller#d=FF1-ABCD1234&c=ff1-ctl%3A1%7Cdemo\n"
        )
        return proc

    monkeypatch.setattr(ff1, "_start", start)
    reply = await call("ff1_pair", args)
    assert reply["code"] == "ff1-ctl:1|demo"
    assert (await call("ff1_status", {}))["state"] == "awaiting_approval"
    assert await call("ff1_pair", args) == {"state": "awaiting_approval"}
    decision.set()
    await ff1._pairing
    if approved:
        monkeypatch.setattr(ff1, "_pairing", None)
        assert await call("ff1_pair", args) == {"state": "paired"}
        (controller / "ff-cli" / "controllers" / "FF1-ABCD1234.json").unlink()
        with pytest.raises(Exception, match="Incomplete FF1 pairing"):
            await call("ff1_pair", args)
    else:
        assert await call("ff1_status", {}) == {"state": "unpaired", "error": "Owner declined"}


@pytest.mark.parametrize(
    "rotation,turns", [("portraitReverse", [True, True]), ("landscape", [False]), ("portrait", []), (None, [])]
)
async def test_ff1_display_checks_rotation_and_presentation(
    controller, monkeypatch, rotation, turns
):
    requests = []

    async def gateway(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/api/v0/pin/add":
            await asyncio.Event().wait()
        if request.url.path == "/ipfs/bafyALBUM/photo.jpg":
            return httpx.Response(200, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    monkeypatch.setattr(mcp_server, "_client", httpx.AsyncClient(transport=httpx.MockTransport(gateway)))
    monkeypatch.setattr(ff1, "state", lambda: "paired")
    ref = "ipfs://bafyVIDEO/art.mp4"
    StaticStore(get_settings().static_root).record_resolution(
        canonical_ref=ref,
        ref=ref,
        final_ref=ref,
        media_path="/ipfs/bafyVIDEO/art.mp4",
        status=ResolutionStatus.READY,
        media_type="video/mp4",
    )
    steps = []
    playlist = {"id": "previous"}

    async def run(*cmd):
        if cmd[0] == "ffprobe":
            if cmd[-1] == "http://127.0.0.1:8090/ipfs/bafyALBUM/photo.jpg":
                return b'{"streams":[{"width":4000,"height":4000}]}'
            assert cmd[-1] == "http://127.0.0.1:8090/ipfs/bafyVIDEO/art.mp4"
            return b'{"streams":[{"width":1920,"height":1080,"side_data_list":[{"rotation":-90}]}]}'
        if cmd[1:3] == ("device", "status"):
            occurrence = {"id": "frame", "stage": "presented"}
            return json.dumps(
                {
                    "deviceId": "FF1-ABCD1234",
                    "deviceStatus": {"screenRotation": "portrait" if steps else rotation},
                    "playerStatus": {
                        "playlist": playlist,
                        "runtime": {
                            "selected": occurrence,
                            "presented": occurrence,
                            "renderer": "presented",
                        },
                    },
                }
            )
        if cmd[1:3] == ("device", "rotate"):
            steps.append("--counterclockwise" not in cmd)
            return b"{}"
        steps.append(cmd[1])
        if cmd[1] == "sign":
            assert cmd[2:4] == ("--role", "curator")
        if cmd[1] == "play":
            playlist.update(json.loads(Path(cmd[2]).read_text()))

    monkeypatch.setattr(ff1, "_run", run)
    with pytest.raises(Exception, match="not catalogued"):
        await call("ff1_display", {"refs": ["ipfs://bafyUNKNOWN"]})
    if rotation is None:
        with pytest.raises(Exception, match="Cannot confirm FF1 rotation"):
            await call("ff1_display", {"refs": [ref], "orientation": "portrait"})
        assert not steps
    result = await call("ff1_display", {"refs": [ref]})
    assert steps == ["validate", "sign", *turns, "play"]
    assert playlist["items"][0]["source"] == "http://192.168.2.3:8090/ipfs/bafyVIDEO/art.mp4"
    assert result["presented"] and result["playlist_id"] == playlist["id"] != "previous"

    steps.clear()
    requests.clear()
    photo = "ipfs://bafyALBUM/photo.jpg"
    result = await asyncio.wait_for(call("ff1_display", {"refs": [photo]}), timeout=2)
    assert result["presented"] and result["playlist_id"] == playlist["id"]
    assert playlist["items"][0]["source"] == "http://192.168.2.3:8090/ipfs/bafyALBUM/photo.jpg"
    assert steps == ["validate", "sign", "play"]
    assert requests == [("HEAD", "/ipfs/bafyALBUM/photo.jpg")]
    assert await call("lookup", {"ref": photo}) == {"found": False}
