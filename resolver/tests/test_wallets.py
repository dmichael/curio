import json

import httpx
import pytest

from resolver.config import Settings
from resolver.seed import start_seed
from resolver.wallets import classify_wallet, list_wallet_tokens

SETTINGS = Settings(
    ipfs_internal="http://ipfs.internal",
    arweave_internal="http://ar.internal",
    ipfs_api="http://kubo.internal",
    blockscout_base="http://bs.internal/api/v2",
    bens_base="http://bens.internal/api/v1/1",
    eth_rpc_url="http://rpc.internal",
    tzkt_base="http://tzkt.internal/v1",
    seed_recovery_gateways=["http://gw.fallback/ipfs"],
)

ETH_ADDR = "0xAbAbAbAbAbAbAbAbAbAbAbAbAbAbAbAbAbAbAbAb"
TZ_ADDR = "tz1aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
KT1_ADDR = "KT1" + "a" * 33


def encode_abi_string(value: str) -> str:
    data = value.encode()
    padded = -(-len(data) // 32) * 32
    payload = (
        (32).to_bytes(32, "big")
        + len(data).to_bytes(32, "big")
        + data.ljust(padded, b"\x00")
    )
    return "0x" + payload.hex()


def fake_net(routes: dict[str, dict | list]) -> tuple[httpx.AsyncClient, list[str]]:
    """Client over a routing table; also returns the request log.

    A list value serves its entries to successive requests (last one sticks),
    for endpoints whose behavior changes between calls.
    """
    log: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        log.append(f"{request.method} {request.url}")
        spec = routes.get(f"{request.method} {request.url}") or routes.get(str(request.url))
        if isinstance(spec, list):
            spec = spec.pop(0) if len(spec) > 1 else spec[0]
        if spec is None:
            return httpx.Response(404)
        return httpx.Response(**spec)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), log


@pytest.mark.parametrize(
    "ref,chain",
    [
        (ETH_ADDR, "ethereum"),
        ("alice.eth", "ethereum"),
        ("name💎.eth", "ethereum"),
        (TZ_ADDR, "tezos"),
        ("alice.tez", "tezos"),
    ],
)
def test_wallet_refs_are_classified(ref, chain):
    assert classify_wallet(ref) == chain


@pytest.mark.parametrize("ref", ["ipfs://bafyCID", "https://example.com/x.png", "0x1234", "hello"])
def test_non_wallet_refs_are_rejected(ref):
    assert classify_wallet(ref) is None


def published_url(offset: int) -> str:
    return (
        "http://tzkt.internal/v1/tokens"
        f"?firstMinter={TZ_ADDR}&offset={offset}&limit=200"
        "&select=contract%2CtokenId%2Cmetadata"
    )


async def test_published_items_normalize_contract_and_page():
    # TzKT's /tokens returns `contract` as an object and pages by offset.
    first_page = [
        {
            "contract": {"alias": "objkt", "address": f"KT1c{i}"},
            "tokenId": str(i),
            "metadata": {"artifactUri": "ipfs://bafyART"},
        }
        for i in range(200)
    ]
    second_page = [{"contract": {"alias": None, "address": "KT1last"}, "tokenId": "200", "metadata": None}]
    routes = {
        published_url(0): {"status_code": 200, "json": first_page},
        published_url(200): {"status_code": 200, "json": second_page},
    }
    client, _ = fake_net(routes)
    async with client:
        items = (await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="published"))["tokens"]
    assert len(items) == 201
    assert (items[0]["contract"], items[0]["token_id"], items[0]["refs"]) == (
        "KT1c0", "0", ["ipfs://bafyART"],
    )
    # empty metadata still counts as a token — it just contributes no refs
    assert (items[-1]["contract"], items[-1]["token_id"], items[-1]["refs"]) == ("KT1last", "200", [])


async def test_published_scope_is_tezos_only():
    client, _ = fake_net({})
    async with client:
        with pytest.raises(ValueError, match="tezos-only"):
            await start_seed(ETH_ADDR, SETTINGS, client, scope="published")


def _created_net() -> tuple[httpx.AsyncClient, list[str]]:
    """A wallet that authored two tokens on one contract: token 1 has 1 of 3
    editions burned (keep), token 2 has its only edition burned (fully burned).
    creators carries both; authors carries none."""
    creators = [
        {"contract": {"address": "KT1c"}, "tokenId": "1",
         "metadata": {"artifactUri": "ipfs://one"}, "totalSupply": "3"},
        {"contract": {"address": "KT1c"}, "tokenId": "2",
         "metadata": {"artifactUri": "ipfs://two"}, "totalSupply": "1"},
    ]
    log: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        log.append(url)
        if "/tokens/balances" in url:
            # burn-address holdings: token 1 partial (1/3), token 2 full (1/1)
            return httpx.Response(200, json=[
                {"tokenId": "1", "balance": "1"},
                {"tokenId": "2", "balance": "1"},
            ])
        first_page = "offset=0" in url
        if "creators" in url:
            return httpx.Response(200, json=creators if first_page else [])
        if "authors" in url:
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), log


async def test_created_unions_creators_and_authors_and_drops_fully_burned():
    client, log = _created_net()
    async with client:
        items = (await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="created"))["tokens"]
    # Both creators and authors indexes are queried…
    assert any("creators" in u for u in log) and any("authors" in u for u in log)
    # …and the fully-burned token 2 is dropped, the partly-burned token 1 kept.
    assert [item["token_id"] for item in items] == ["1"]
    assert items[0]["primary_ref"] == "ipfs://one"


async def test_created_include_burned_keeps_everything_and_skips_burn_query():
    client, log = _created_net()
    async with client:
        result = await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="created", include_burned=True)
    assert sorted(item["token_id"] for item in result["tokens"]) == ["1", "2"]
    # include_burned must not spend a burn-detection round-trip.
    assert not any("/tokens/balances" in u for u in log)


async def test_created_scope_is_tezos_only():
    client, _ = fake_net({})
    async with client:
        with pytest.raises(ValueError, match="tezos-only"):
            await start_seed(ETH_ADDR, SETTINGS, client, scope="created")


def contract_url(offset: int) -> str:
    return (
        "http://tzkt.internal/v1/tokens"
        f"?contract={KT1_ADDR}&offset={offset}&limit=200"
        "&select=contract%2CtokenId%2Cmetadata"
    )


async def test_eth_contract_items_normalize_and_page():
    # Blockscout token instances page via next_page_params (no `type` param).
    # Without chain metadata, wallet listing still exposes indexer media refs.
    base = f"http://bs.internal/api/v2/tokens/{ETH_ADDR}/instances"
    routes = {
        base: {
            "status_code": 200,
            "json": {
                "items": [
                    {
                        "id": "1",
                        "metadata": {"image": "ipfs://bafyIMG"},
                        "media_type": "image/png",
                        "image_url": "https://gw.example/ipfs/bafyIMG",
                        "animation_url": None,
                        "owner": {"hash": "0x" + "d" * 40},
                    }
                ],
                "next_page_params": {"unique_token": 42},
            },
        },
        f"{base}?unique_token=42": {
            "status_code": 200,
            "json": {"items": [{"id": "2", "metadata": None}], "next_page_params": None},
        },
    }
    client, _ = fake_net(routes)
    async with client:
        items = (await list_wallet_tokens(ETH_ADDR, SETTINGS, client, scope="contract"))["tokens"]
    assert len(items) == 2
    assert items[0]["contract"] == ETH_ADDR
    assert items[0]["token_id"] == "1"
    assert items[0]["mime"] == "image/png"
    assert items[0]["refs"] == ["ipfs://bafyIMG", "https://gw.example/ipfs/bafyIMG"]
    assert items[1] == {
        "chain": "ethereum",
        "contract": ETH_ADDR,
        "token_id": "2",
        "name": None,
        "mime": None,
        "creators": None,
        "creator_credits": None,
        "token_uri": None,
        "metadata_source": "indexer-fallback",
        "primary_ref": None,
        "refs": [],
    }


async def test_eth_contract_scope_uses_contract_standard_for_chain_lookup():
    base = f"http://bs.internal/api/v2/tokens/{ETH_ADDR}"
    selectors: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and url == base:
            return httpx.Response(200, json={"type": "ERC-1155"})
        if request.method == "GET" and url == f"{base}/instances":
            return httpx.Response(200, json={
                "items": [{"id": "7", "metadata": {"image": "ipfs://stale"}}],
                "next_page_params": None,
            })
        if request.method == "POST" and url == "http://rpc.internal":
            selector = json.loads(request.content)["params"][0]["data"][2:10]
            selectors.append(selector)
            return httpx.Response(200, json={
                "jsonrpc": "2.0", "id": 1,
                "result": encode_abi_string("ipfs://bafy1155/{id}.json"),
            })
        expected = f"http://ipfs.internal/ipfs/bafy1155/{7:064x}.json"
        if request.method == "GET" and url == expected:
            return httpx.Response(200, json={"image": "ipfs://bafyLIVE/art.png"})
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with client:
        items = (await list_wallet_tokens(ETH_ADDR, SETTINGS, client, scope="contract", limit=1))["tokens"]
    assert selectors == ["0e89341c"]  # uri(uint256), never tokenURI(uint256)
    assert items[0]["refs"] == ["ipfs://bafyLIVE/art.png"]
    assert items[0]["metadata_source"] == "chain"


async def test_tezos_contract_items_normalize():
    routes = {
        contract_url(0): {
            "status_code": 200,
            "json": [
                {
                    "contract": {"alias": "gallery", "address": KT1_ADDR},
                    "tokenId": "3",
                    "metadata": {"artifactUri": "ipfs://bafyART"},
                }
            ],
        },
    }
    client, _ = fake_net(routes)
    async with client:
        items = (await list_wallet_tokens(KT1_ADDR, SETTINGS, client, scope="contract"))["tokens"]
    assert [(item["contract"], item["token_id"], item["primary_ref"]) for item in items] == [
        (KT1_ADDR, "3", "ipfs://bafyART"),
    ]


async def test_contract_scope_rejects_names():
    # A name resolves to an account, never a contract; contract scope wants
    # the literal address.
    client, _ = fake_net({})
    async with client:
        with pytest.raises(ValueError, match="scope"):
            await start_seed("alice.eth", SETTINGS, client, scope="contract")


async def test_wallet_inventory_normalizes_tezos_tokens():
    balances_url = (
        "http://tzkt.internal/v1/tokens/balances"
        f"?account={TZ_ADDR}&balance.gt=0&token.standard=fa2&sort.asc=id&limit=200"
        "&select=id%2Ctoken.contract.address+as+contract%2Ctoken.tokenId+as+tokenId%2Ctoken.metadata+as+metadata%2Cbalance"
    )
    routes = {
        balances_url: {
            "status_code": 200,
            "json": [
                {
                    "id": 41,
                    "contract": "KT1abc",
                    "tokenId": "7",
                    "metadata": {
                        "name": "Temple VII",
                        "artifactUri": "ipfs://bafyART",
                        "displayUri": "ipfs://bafyDISP",
                        "formats": [{"uri": "ipfs://bafyART", "mimeType": "image/jpeg"}],
                    },
                }
            ],
        },
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(TZ_ADDR, SETTINGS, client)
    assert result["chain"] == "tezos"
    assert result["count"] == 1
    token = result["tokens"][0]
    assert token["name"] == "Temple VII"
    assert token["contract"] == "KT1abc"
    assert token["token_id"] == "7"
    assert token["mime"] == "image/jpeg"
    assert token["primary_ref"] == "ipfs://bafyART"
    assert "ipfs://bafyDISP" in token["refs"]


async def test_tezos_holdings_keep_a_held_token_when_an_earlier_balance_empties():
    # TzKT semantics: positive balances by ascending row id; offset skips a count, offset.cr an id.
    rows = [{"id": 1000 + 7 * i, "contract": "KT1c", "tokenId": str(i), "metadata": None, "balance": "1"}
            for i in range(401)]
    cursors = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["sort.asc"] == "id" and params["select"].startswith("id,")
        cursors.append(params.get("offset.cr"))
        if len(cursors) == 2:
            rows[0]["balance"] = "0"  # sold after the first page was read
        held = [r for r in rows if r["balance"] != "0" and r["id"] > int(params.get("offset.cr", 0))]
        start = int(params.get("offset", 0))
        return httpx.Response(200, json=held[start:start + int(params["limit"])])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        items = (await list_wallet_tokens(TZ_ADDR, SETTINGS, client))["tokens"]
    assert [item["token_id"] for item in items] == [str(i) for i in range(401)]
    assert cursors == [None, str(rows[199]["id"]), str(rows[399]["id"])]


@pytest.mark.parametrize("last_id", [None, "5", 5])
async def test_tezos_holdings_reject_a_cursor_that_cannot_advance(last_id):
    page = [{"contract": "KT1c", "tokenId": str(i), "metadata": None} for i in range(199)]
    page.append({"id": last_id, "contract": "KT1c", "tokenId": "199", "metadata": None})
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=page))  # ignores the cursor
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match="cursor"):
            await list_wallet_tokens(TZ_ADDR, SETTINGS, client)


async def test_wallet_inventory_normalizes_eth_tokens():
    routes = {
        f"http://bs.internal/api/v2/addresses/{ETH_ADDR}/nft?type=ERC-721%2CERC-1155": {
            "status_code": 200,
            "json": {
                "items": [
                    {
                        "id": "309",
                        "media_type": "image/png",
                        "metadata": {"name": "Études #310", "image": "ipfs://bafyIMG"},
                        "token": {"address_hash": "0xC0FFEE", "name": "Études"},
                    }
                ],
                "next_page_params": None,
            },
        },
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(ETH_ADDR, SETTINGS, client)
    token = result["tokens"][0]
    assert token["name"] == "Études #310"
    assert token["contract"] == "0xC0FFEE"
    assert token["token_id"] == "309"
    assert token["creator_credits"] is None  # Ethereum has no creator source
    assert token["primary_ref"] == "ipfs://bafyIMG"
    assert token["metadata_source"] == "indexer-fallback"
    assert token["token_uri"] is None


async def test_eth_wallet_prefers_current_chain_metadata_over_stale_index():
    token_uri = "ipfs://bafyCURRENT/309.json"
    routes = {
        f"http://bs.internal/api/v2/addresses/{ETH_ADDR}/nft?type=ERC-721%2CERC-1155": {
            "status_code": 200,
            "json": {
                "items": [{
                    "id": "309",
                    "media_type": "image/png",
                    "image_url": "https://index.example/ipfs/bafySTALE",
                    "metadata": {"name": "Stale", "image": "ipfs://bafySTALE/old.png"},
                    "token": {"address_hash": "0xC0FFEE", "name": "Collection"},
                }],
                "next_page_params": None,
            },
        },
        "POST http://rpc.internal": {
            "status_code": 200,
            "json": {"jsonrpc": "2.0", "id": 1, "result": encode_abi_string(token_uri)},
        },
        "http://ipfs.internal/ipfs/bafyCURRENT/309.json": {
            "status_code": 200,
            "json": {"name": "Current", "image": "ipfs://bafyLIVE/art.png"},
        },
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(ETH_ADDR, SETTINGS, client)
    token = result["tokens"][0]
    assert token["name"] == "Current"
    assert token["token_uri"] == token_uri
    assert token["metadata_source"] == "chain"
    assert token["primary_ref"] == "ipfs://bafyLIVE/art.png"
    assert token["refs"] == ["ipfs://bafyLIVE/art.png"]


async def test_eth_wallet_keeps_unreachable_chain_uri_instead_of_stale_index():
    token_uri = "ipfs://bafyMISSING/309.json"
    routes = {
        f"http://bs.internal/api/v2/addresses/{ETH_ADDR}/nft?type=ERC-721%2CERC-1155": {
            "status_code": 200,
            "json": {
                "items": [{
                    "id": "309",
                    "metadata": {"name": "Stale", "image": "ipfs://bafySTALE/old.png"},
                    "token": {"address_hash": "0xC0FFEE"},
                }],
                "next_page_params": None,
            },
        },
        "POST http://rpc.internal": {
            "status_code": 200,
            "json": {"jsonrpc": "2.0", "id": 1, "result": encode_abi_string(token_uri)},
        },
        "http://ipfs.internal/ipfs/bafyMISSING/309.json": {"status_code": 404},
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(ETH_ADDR, SETTINGS, client)
    token = result["tokens"][0]
    assert token["name"] is None
    assert token["metadata_source"] == "chain-unreachable"
    assert token["token_uri"] == token_uri
    assert token["primary_ref"] == token_uri
    assert token["refs"] == [token_uri]


async def test_eth_chain_metadata_without_media_remains_no_ref():
    token_uri = "ipfs://bafyTEXT/1.json"
    routes = {
        f"http://bs.internal/api/v2/addresses/{ETH_ADDR}/nft?type=ERC-721%2CERC-1155": {
            "status_code": 200,
            "json": {
                "items": [{
                    "id": "1",
                    "metadata": {"image": "ipfs://bafySTALE/old.png"},
                    "token": {"address_hash": "0xC0FFEE"},
                }],
                "next_page_params": None,
            },
        },
        "POST http://rpc.internal": {
            "status_code": 200,
            "json": {"jsonrpc": "2.0", "id": 1, "result": encode_abi_string(token_uri)},
        },
        "http://ipfs.internal/ipfs/bafyTEXT/1.json": {
            "status_code": 200,
            "json": {"name": "Text only"},
        },
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(ETH_ADDR, SETTINGS, client)
    token = result["tokens"][0]
    assert token["metadata_source"] == "chain"
    assert token["token_uri"] == token_uri
    assert token["primary_ref"] is None
    assert token["refs"] == []


async def test_eth_wallet_rejects_malformed_blockscout_items_shape():
    routes = {
        f"http://bs.internal/api/v2/addresses/{ETH_ADDR}/nft?type=ERC-721%2CERC-1155": {
            "status_code": 200,
            "json": {"items": "not-a-list", "next_page_params": None},
        },
    }
    client, _ = fake_net(routes)
    async with client:
        with pytest.raises(ValueError, match="Blockscout"):
            await list_wallet_tokens(ETH_ADDR, SETTINGS, client)


async def test_eth_wallet_limit_only_enriches_requested_tokens():
    token_uri = "ipfs://bafyONE/1.json"
    routes = {
        f"http://bs.internal/api/v2/addresses/{ETH_ADDR}/nft?type=ERC-721%2CERC-1155": {
            "status_code": 200,
            "json": {
                "items": [
                    {"id": "1", "metadata": {}, "token": {"address_hash": "0xC0FFEE"}},
                    {"id": "2", "metadata": {}, "token": {"address_hash": "0xC0FFEE"}},
                ],
                "next_page_params": None,
            },
        },
        "POST http://rpc.internal": {
            "status_code": 200,
            "json": {"jsonrpc": "2.0", "id": 1, "result": encode_abi_string(token_uri)},
        },
        "http://ipfs.internal/ipfs/bafyONE/1.json": {
            "status_code": 200,
            "json": {"image": "ipfs://bafyLIVE/one.png"},
        },
    }
    client, log = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(ETH_ADDR, SETTINGS, client, limit=1)
    assert result["count"] == 1
    assert sum(line == "POST http://rpc.internal" for line in log) == 1


async def test_wallet_inventory_rejects_non_wallets():
    client, _ = fake_net({})
    async with client:
        assert await list_wallet_tokens("ipfs://bafyCID", SETTINGS, client) is None


async def test_wallet_inventory_published_scope():
    routes = {
        published_url(0): {
            "status_code": 200,
            "json": [
                {
                    "contract": {"alias": "objkt", "address": "KT1abc"},
                    "tokenId": "7",
                    "metadata": {"name": "Temple VII", "artifactUri": "ipfs://bafyART"},
                }
            ],
        },
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="published")
    assert result["scope"] == "published"
    assert result["count"] == 1
    token = result["tokens"][0]
    assert token["contract"] == "KT1abc"  # the object flattened to its address
    assert token["name"] == "Temple VII"
    assert token["primary_ref"] == "ipfs://bafyART"


def test_wallet_route_rejects_bogus_scope(http_client):
    response = http_client.get("/wallet", params={"ref": TZ_ADDR, "scope": "bogus"})
    assert response.status_code == 400
    assert "scope" in response.json()["error"]


def test_wallet_route_contract_scope_round_trip(http_client, monkeypatch):
    from resolver import app as app_module
    from resolver.config import get_settings

    monkeypatch.setenv("RESOLVER_TZKT_BASE", "http://tzkt.internal/v1")
    get_settings.cache_clear()
    routes = {
        contract_url(0): {
            "status_code": 200,
            "json": [
                {
                    "contract": {"alias": "gallery", "address": KT1_ADDR},
                    "tokenId": "1",
                    "metadata": {"name": "Edition 1", "artifactUri": "ipfs://bafyART"},
                }
            ],
        },
    }
    fake_client, _ = fake_net(routes)
    real_client = app_module.app.state.client
    app_module.app.state.client = fake_client
    try:
        response = http_client.get("/wallet", params={"ref": KT1_ADDR, "scope": "contract"})
    finally:
        app_module.app.state.client = real_client
        get_settings.cache_clear()
    assert response.status_code == 200
    body = response.json()
    assert body["scope"] == "contract"
    assert body["chain"] == "tezos"
    assert body["count"] == 1
    token = body["tokens"][0]
    assert token["contract"] == KT1_ADDR
    assert token["name"] == "Edition 1"
    assert token["primary_ref"] == "ipfs://bafyART"


# --- status=1: the audit view -----------------------------------------------


async def test_token_status_classification(tmp_path):
    overrides = tmp_path / "overrides.toml"
    overrides.write_text(
        '[[override]]\nref = "ipfs://bafyGONE/x"\n'
        'replacement = "ipfs://bafyOK/art.png"\nstatus = "alternate-master"\n'
    )
    settings = SETTINGS.model_copy(update={"overrides_path": str(overrides), "ipfs_public_base": "http://box:8080"})
    txid = "A" * 43
    refs = [
        "ipfs://bafyOK/art.png", "ipfs://bafyDEAD", f"ar://{txid}", "ipfs://bafyGONE/x",
        "ipfs://bafyMETA/dead.json", "ipfs://bafyMETA/unsupported.json", None,
    ]
    routes = {
        published_url(0): {"status_code": 200, "json": [
            {"contract": {"address": "KT1abc"}, "tokenId": str(i),
             "metadata": {"artifactUri": ref} if ref else {}}
            for i, ref in enumerate(refs)
        ]},
        "HEAD http://ipfs.internal/ipfs/bafyOK/art.png": {"status_code": 200, "headers": {"content-type": "image/png"}},
        "HEAD http://ipfs.internal/ipfs/bafyDEAD": {"status_code": 404},
        f"HEAD http://ar.internal/{txid}": {"status_code": 504},
        "http://ipfs.internal/ipfs/bafyMETA/dead.json": {"status_code": 200, "json": {"image": "ipfs://bafyDEAD"}},
        "http://ipfs.internal/ipfs/bafyMETA/unsupported.json": {"status_code": 200, "json": {"image": "ftp://example.com/art.png"}},
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(TZ_ADDR, settings, client, scope="published", status=True)

    assert result["status_counts"] == {"ok": 1, "unreachable": 3, "substituted": 1, "unresolvable": 1, "no-ref": 1}
    assert [(t["status"], t.get("resolved_url")) for t in result["tokens"]] == [
        ("ok", "http://box:8080/ipfs/bafyOK/art.png"),
        ("unreachable", None),
        ("unreachable", None),
        ("substituted", "http://box:8080/ipfs/bafyOK/art.png"),
        ("unreachable", None),
        ("unresolvable", None),
        ("no-ref", None),
    ]


async def test_wallet_status_audit_and_creators():
    routes = {
        published_url(0): {
            "status_code": 200,
            "json": [
                {
                    "contract": {"alias": "objkt", "address": "KT1abc"},
                    "tokenId": "7",
                    "metadata": {
                        "name": "Temple VII",
                        # known extension resolves mechanically — no probe
                        "artifactUri": "ipfs://bafyART/work.png",
                        "creators": [TZ_ADDR],
                    },
                }
            ],
        },
        "http://ipfs.internal/ipfs/bafyART/work.png": {"status_code": 200, "headers": {"content-type": "image/png"}},
        f"http://tzkt.internal/v1/accounts?address.in={TZ_ADDR}&select=address%2Calias&limit=1": {
            "status_code": 200, "json": [],
        },
    }
    client, _ = fake_net(routes)
    async with client:
        result = await list_wallet_tokens(
            TZ_ADDR, SETTINGS, client, scope="published", status=True
        )
    token = result["tokens"][0]
    assert token["status"] == "ok"
    assert token["creators"] == [TZ_ADDR]
    assert token["creator_credits"] == [{"address": TZ_ADDR, "name": None, "name_source": None}]
    assert token["resolved_url"].endswith("/ipfs/bafyART/work.png")
    assert result["status_counts"] == {"ok": 1}


def _synthetic_address(prefix: str, number: int) -> str:
    return prefix + "".join("abcdefghij"[int(digit)] for digit in f"{number:033d}")


async def test_tezos_creator_credits_name_only_the_addresses_the_metadata_credits():
    artist, partner, unlabeled, bls = (_synthetic_address(p, n) for p, n in (
        ("tz1", 1), ("tz2", 2), ("KT1", 3), ("tz4", 4)))
    crowd = [_synthetic_address("tz1", 100 + n) for n in range(75)]
    # TzKT would name the minter if asked: it must never be asked for an uncredited account.
    aliases = {TZ_ADDR: "Minter", artist: "Ada", partner: "Lone \ud800", unlabeled: "  ", crowd[59]: "Last kept"}
    tokens = [
        {"creators": [artist, partner], "authors": [artist, "Studio North", unlabeled]},
        {"creators": [bls, 7, "", f" {artist} "]},
        {"name": "Uncredited"},
        *({"creators": crowd[start:start + 25]} for start in (0, 25, 50)),
    ]
    asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/accounts"):
            batch = request.url.params["address.in"].split(",")
            assert request.url.params["limit"] == str(len(batch))
            asked.append(batch)
            rows = [{"address": a, "alias": aliases[a]} for a in batch if a in aliases]
            # json.dumps escapes the lone surrogate; httpx's json= would refuse to encode it.
            return httpx.Response(200, content=json.dumps([*rows, {"address": batch[0], "alias": None}, "junk"]))
        assert request.url.path.endswith("/tokens")
        return httpx.Response(200, json=[
            {"contract": {"address": "KT1abc"}, "tokenId": str(i), "metadata": metadata}
            for i, metadata in enumerate(tokens)
        ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="published")

    def credit(address, name=None, source=None):
        return {"address": address, "name": name, "name_source": source}

    duet, odd, uncredited, *crowded = (token["creator_credits"] for token in result["tokens"])
    assert duet == [
        credit(artist, "Ada", "tzkt_alias"),
        credit(partner),  # an unusable alias is no name
        credit(None, "Studio North", "token_metadata"),
        credit(unlabeled),
    ]
    assert odd == [credit(bls), credit(artist, "Ada", "tzkt_alias")]  # a tz4 address is not a name
    assert uncredited == []
    # Each token keeps its first 20 credits; 64 addresses need two requests, not one per token.
    assert [[c["address"] for c in credits] for credits in crowded] == [
        crowd[0:20], crowd[25:45], crowd[50:70]]
    assert crowded[2][9] == credit(crowd[59], "Last kept", "tzkt_alias")
    assert [len(batch) for batch in asked] == [50, 14]
    assert TZ_ADDR not in {address for batch in asked for address in batch}


@pytest.mark.parametrize("failure,batches", [
    ({"status_code": 500}, 2),
    ({"status_code": 200, "json": {"error": "busy"}}, 2),
    ({"status_code": 200, "text": "<html>busy</html>"}, 2),
    (httpx.ConnectTimeout("unreachable"), 1),  # no second timeout once TzKT cannot be reached
])
async def test_tezos_alias_lookup_failure_keeps_tokens_and_other_batches(failure, batches):
    crowd = [_synthetic_address("tz1", 100 + n) for n in range(60)]
    aliases = {crowd[0]: "First", crowd[55]: "Late"}
    asked = []
    holdings_status = 200

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/accounts"):
            batch = request.url.params["address.in"].split(",")
            asked.append(batch)
            if len(asked) == 1:
                if isinstance(failure, Exception):
                    raise failure
                return httpx.Response(**failure)
            return httpx.Response(200, json=[{"address": a, "alias": aliases[a]} for a in batch if a in aliases])
        return httpx.Response(holdings_status, json=[
            {"contract": {"address": "KT1abc"}, "tokenId": str(i),
             "metadata": {"creators": crowd[i * 20:(i + 1) * 20]}}
            for i in range(3)
        ])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="published")
        credits = [credit for token in result["tokens"] for credit in token["creator_credits"]]
        assert [credit["address"] for credit in credits] == crowd  # every credited address survives
        assert asked == [crowd[:50], crowd[50:]][:batches]
        named = {credit["address"]: credit["name"] for credit in credits if credit["name"]}
        assert named == ({crowd[55]: "Late"} if batches == 2 else {})  # crowd[0] was in the failed batch
        holdings_status = 500  # the holdings themselves stay strict
        with pytest.raises(httpx.HTTPStatusError):
            await list_wallet_tokens(TZ_ADDR, SETTINGS, client, scope="published")
