"""Local account snapshots. Only an explicit refresh starts network work."""

import asyncio
import logging
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .config import Settings
from .database import library_engine
from .models import Account, AccountToken, Resolution, TokenReview
from .refs import canonical_ref_key
from .wallets import (
    ETH_ADDRESS_RE,
    ETH_CHAIN_CONCURRENCY,
    TEZOS_ADDRESS_RE,
    DiscoveryToken,
    add_tezos_aliases,
    discover_items,
    eth_chain_item,
    eth_holdings_pages,
    parse_account_id,
    tezos_creator_credits,
)

_CHAINS = ("eip155:1", "tezos:NetXdQprcVkpaWU")
_running: dict[str, asyncio.Task] = {}


def list_accounts(root: str) -> list[dict]:
    with Session(library_engine(Path(root))) as db:
        rows = db.scalars(select(Account).order_by(Account.chain_id, Account.address))
        return [
            {"account_id": f"{a.chain_id}:{a.address}", "chain_id": a.chain_id,
             "address": a.address, "label": a.label, "ens_name": a.ens_name}
            for a in rows
        ]


def add_accounts(root: str, chains: list[str], address: str, label: str | None,
                 ens_name: str | None = None) -> list[str]:
    added = []
    with Session(library_engine(Path(root))) as db, db.begin():
        db.connection(execution_options={"immediate": True})
        if ens_name and db.scalar(select(Account.address).where(
            Account.ens_name == ens_name, Account.address != address,
        )):
            raise ValueError(f"{ens_name} now resolves to a different address. Review saved accounts first.")
        for chain in chains:
            row = db.get(Account, (chain, address))
            if row is None:
                db.add(Account(chain_id=chain, address=address, label=label, ens_name=ens_name))
                added.append(f"{chain}:{address}")
            elif ens_name and not row.ens_name:
                row.ens_name = ens_name
    return added


def update_account(root: str, chain_id: str, address: str, label: str | None) -> bool:
    with library_engine(Path(root)).begin() as db:
        return db.execute(update(Account).where(
            Account.chain_id == chain_id, Account.address == address,
        ).values(label=label)).rowcount == 1


async def remove_account(root: str, chain_id: str, address: str) -> bool:
    if chain_id in _CHAINS:
        await cancel(address)
    with library_engine(Path(root)).begin() as db:
        db.execute(delete(AccountToken).where(
            AccountToken.chain_id == chain_id, AccountToken.address == address,
        ))
        return db.execute(delete(Account).where(
            Account.chain_id == chain_id, Account.address == address,
        )).rowcount == 1


def _account(db: Session, account_id: str) -> Account:
    key = parse_account_id(account_id)
    if key[0] not in _CHAINS:
        raise ValueError("Inventory is available for Ethereum mainnet and Tezos mainnet only")
    account = db.get(Account, key)
    if account is None:
        raise ValueError("Register this account first")
    return account


def _tokens(chain: str, address: str):
    return select(AccountToken).where(
        AccountToken.chain_id == chain, AccountToken.address == address,
    )


def classify(root: str, account_id: str, contract: str, token_id: str,
             classification: str) -> dict:
    with Session(library_engine(Path(root))) as db, db.begin():
        db.connection(execution_options={"immediate": True})
        account = _account(db, account_id)
        if account.chain_id == "eip155:1":
            contract = contract.lower()
        if db.get(AccountToken, (account.chain_id, account.address, contract, token_id)) is None:
            raise ValueError("Token not in this account's inventory")
        key = (account.chain_id, contract, token_id)
        review = db.get(TokenReview, key)
        if classification == "unreviewed":
            if review:
                db.delete(review)
        elif review:
            review.classification = classification
        else:
            db.add(TokenReview(chain_id=account.chain_id, contract=contract, token_id=token_id,
                               classification=classification))
        return {"chain_id": account.chain_id, "contract": contract, "token_id": token_id,
                "classification": classification}


def browse(root: str, account_id: str, q: str, contract: str | None,
           limit: int, offset: int, classification: str) -> dict:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Use limit 1–100 and a nonnegative offset")
    with Session(library_engine(Path(root))) as db:
        account = _account(db, account_id)
        query = _tokens(account.chain_id, account.address)
        ethereum = account.chain_id == "eip155:1"
        source = "chain" if ethereum else "indexer"
        total, complete, oldest = db.execute(query.with_only_columns(
            func.count(), func.count(AccountToken.metadata_at), func.min(AccountToken.metadata_at),
        )).one()
        if contract:
            query = query.where(AccountToken.contract == (contract.lower() if ethereum else contract))
        if q:
            query = query.where(AccountToken.name.icontains(q, autoescape=True) |
                                AccountToken.collection_name.icontains(q, autoescape=True) |
                                AccountToken.description.icontains(q, autoescape=True))
        label = func.coalesce(TokenReview.classification, "unreviewed")
        query = query.add_columns(label).outerjoin(TokenReview, (
            (TokenReview.chain_id == AccountToken.chain_id) &
            (TokenReview.contract == AccountToken.contract) &
            (TokenReview.token_id == AccountToken.token_id)
        ))
        if classification != "all":
            query = query.where(label == classification)
        query = query.order_by(AccountToken.contract, AccountToken.token_id)
        rows = db.execute(query.limit(limit + 1).offset(offset)).all()
        keys = {}
        for token, _ in rows:
            if token.primary_ref:
                try:
                    keys[token.primary_ref] = canonical_ref_key(token.primary_ref)
                except ValueError:
                    pass  # saved before references were validated: list it without a catalogue match
        statuses = dict(db.execute(select(Resolution.canonical_ref, Resolution.status).where(
            Resolution.canonical_ref.in_(keys.values()),
        )).all())
        return {
            "holdings_at": account.holdings_at, "refresh_phase": account.refresh_phase,
            "total": total, "metadata_missing": total - complete, "oldest_metadata_at": oldest,
            "next_offset": offset + limit if len(rows) > limit else None,
            "tokens": [{
                "classification": decision,
                "contract": t.contract, "token_id": t.token_id, "standard": t.standard,
                "collection_name": t.collection_name, "metadata_issue": t.metadata_issue,
                "name": t.name, "description": t.description, "creator_credits": t.creator_credits,
                "token_uri": t.token_uri,
                "metadata_at": t.metadata_at, "metadata_source": source if t.metadata_at else None,
                "primary_ref": t.primary_ref, "catalogue_status": statuses.get(keys.get(t.primary_ref)),
            } for t, decision in rows[:limit]],
        }


class _UnconfirmedEmpty(Exception):
    pass


def _confirm_empty(db: Session, account: Account, found: dict, confirmed: bool) -> None:
    # An indexer can answer 200 with no rows. One such scan must not erase a stored
    # inventory: only the refresh that directly follows it may publish an empty one.
    if not found and not confirmed and db.scalars(_tokens(account.chain_id, account.address)).first():
        raise _UnconfirmedEmpty


async def _holdings(engine, address, settings, client, confirmed):
    # Publish discovery fields only after the last page. Never use indexed media.
    found = {}
    async for page in eth_holdings_pages(address, settings, client):
        for item in page:
            contract, token_id = item.contract, str(item.token_id)
            if (not isinstance(contract, str) or not ETH_ADDRESS_RE.fullmatch(contract)
                    or not token_id.isascii() or not token_id.isdecimal()):
                raise ValueError("Invalid holding coordinates")
            if int(token_id) >= 2**256 or item.standard not in ("ERC-721", "ERC-1155"):
                raise ValueError("Invalid Ethereum token")
            name = item.collection_name
            found[contract.lower(), str(int(token_id))] = (
                item.standard, name[:256] if isinstance(name, str) else None,
            )
    with Session(engine) as db, db.begin():
        db.connection(execution_options={"immediate": True})
        account = db.get(Account, ("eip155:1", address))
        if not account or account.refresh_phase != "holdings":
            return
        _confirm_empty(db, account, found, confirmed)
        for row in db.scalars(_tokens("eip155:1", address)):
            holding = found.pop((row.contract, row.token_id), None)
            if holding is None:
                db.delete(row)
            else:
                row.standard, row.collection_name = holding
        for (contract, token_id), (standard, collection_name) in found.items():
            db.add(AccountToken(chain_id=account.chain_id, address=address, contract=contract,
                                token_id=token_id, standard=standard, collection_name=collection_name))
        account.holdings_at = datetime.now(timezone.utc).isoformat()
        account.refresh_phase = "metadata"


def _reference(value: str | None) -> str | None:
    # Never put inline artwork or a truncated, unusable URL into browse results.
    if value and len(value) <= 2048 and not value.lower().startswith("data:"):
        canonical_ref_key(value)  # reject malformed URLs before persisting
        return value
    return None


def _metadata_fields(chain: str, item: DiscoveryToken) -> dict:
    # Raises ValueError for a malformed reference or text SQLite cannot store (lone
    # surrogates), so the caller can mark that one token instead of failing the scan.
    name = item.name(chain)
    description = item.metadata.get("description")
    primary, _ = item.media()
    fields = {
        "name": name[:256] if name else None,
        "description": description[:1024] if isinstance(description, str) else None,
        "primary_ref": _reference(primary),
    }
    credits = tezos_creator_credits(item.metadata) if chain == "tezos" else None
    for value in [*fields.values(), *(credit.name for credit in credits or ())]:
        (value or "").encode()
    return {**fields, "creator_credits": credits, "metadata_issue": None,
            "metadata_at": datetime.now(timezone.utc).isoformat()}


def _tezos_fields(item: DiscoveryToken) -> dict:
    if item.metadata:
        try:
            return _metadata_fields("tezos", item)
        except ValueError:
            pass
    return {"metadata_issue": "metadata_unreadable"}


async def _tezos_snapshot(engine, chain, address, settings, client, confirmed):
    # TzKT returns metadata alongside balances. Publish both in one transaction.
    found = {}
    async for item in discover_items("tezos", address, settings, client):
        contract, token_id = item.contract, str(item.token_id)
        if not isinstance(contract, str) or not contract.startswith("KT1") or not TEZOS_ADDRESS_RE.fullmatch(contract):
            raise ValueError("Invalid Tezos contract")
        if not token_id.isascii() or not token_id.isdecimal():
            raise ValueError("Invalid Tezos token ID")
        found[contract, token_id] = _tezos_fields(item)
    # Names are saved with the scan so browsing never needs the network. A failed
    # lookup saves the credited addresses unnamed; it never fails the scan.
    await add_tezos_aliases([fields["creator_credits"] for fields in found.values()
                             if "creator_credits" in fields], settings, client)
    for fields in found.values():
        if "creator_credits" in fields:
            fields["creator_credits"] = [asdict(credit) for credit in fields["creator_credits"]]
    with Session(engine) as db, db.begin():
        db.connection(execution_options={"immediate": True})
        account = db.get(Account, (chain, address))
        if not account or account.refresh_phase != "holdings":
            return
        _confirm_empty(db, account, found, confirmed)
        for row in db.scalars(_tokens(chain, address)):
            fields = found.pop((row.contract, row.token_id), None)
            if fields is None:
                db.delete(row)
            elif "metadata_at" in fields or not row.metadata_at:
                # Otherwise TzKT omitted metadata: keep the last successful read.
                for column, value in fields.items():
                    setattr(row, column, value)
        db.add_all(AccountToken(chain_id=chain, address=address, contract=contract, token_id=token_id,
                                standard="FA2", **fields)
                   for (contract, token_id), fields in found.items())
        account.holdings_at = datetime.now(timezone.utc).isoformat()
        account.refresh_phase = None


async def _metadata(engine, address, settings, client):
    with Session(engine) as db:
        pending = iter(db.execute(_tokens("eip155:1", address).where(AccountToken.metadata_at.is_(None))
                                  .with_only_columns(AccountToken.contract, AccountToken.token_id,
                                                     AccountToken.standard)).all())
    sem = asyncio.Semaphore(ETH_CHAIN_CONCURRENCY)

    async def worker():
        for contract, token_id, standard in pending:
            item = DiscoveryToken(contract=contract, token_id=token_id, standard=standard)
            uri = None
            issue = None
            try:
                current = await eth_chain_item(item, settings, client, sem)
                uri = _reference(current.token_uri)
                if current.metadata_source == "indexer-fallback":
                    issue = "token_uri_unavailable"
                elif current.metadata_source == "chain-unreachable":
                    issue = "metadata_unreadable"
                else:
                    fields = _metadata_fields("ethereum", current)
            except (ValueError, httpx.HTTPError):
                issue = "metadata_unreadable"
            with Session(engine) as db, db.begin():
                row = db.get(AccountToken, ("eip155:1", address, contract, token_id))
                if row is None:
                    return
                row.metadata_issue = issue
                row.token_uri = uri
                if not issue:
                    for column, value in fields.items():
                        setattr(row, column, value)

    async with asyncio.TaskGroup() as group:
        for _ in range(ETH_CHAIN_CONCURRENCY):
            group.create_task(worker())


async def _run(engine, chain, address, phase, confirmed, settings, client):
    try:
        if chain == "tezos:NetXdQprcVkpaWU":
            await _tezos_snapshot(engine, chain, address, settings, client, confirmed)
        else:
            if phase == "holdings":
                await _holdings(engine, address, settings, client, confirmed)
            await _metadata(engine, address, settings, client)
        result = None
    except _UnconfirmedEmpty:
        result = "empty_unconfirmed"
    except Exception:
        logging.exception("Inventory refresh failed for %s", address)
        result = "failed"
    # Cancellation skips this write: startup resumes the durable phase.
    with Session(engine) as db, db.begin():
        account = db.get(Account, (chain, address))
        if account and account.refresh_phase in ("holdings", "metadata"):
            account.refresh_phase = result


def refresh(account_id: str, settings: Settings, client: httpx.AsyncClient) -> dict:
    engine = library_engine(Path(settings.static_root))
    with Session(engine) as db, db.begin():
        account = _account(db, account_id)
        chain, address = account.chain_id, account.address
        confirmed = account.refresh_phase == "empty_unconfirmed"
        if account.refresh_phase not in ("holdings", "metadata"):
            account.refresh_phase = "holdings"
        phase = account.refresh_phase
    if address not in _running or _running[address].done():
        task = asyncio.create_task(_run(engine, chain, address, phase, confirmed, settings, client))
        _running[address] = task

        def finished(done):
            if _running.get(address) is done:
                del _running[address]

        task.add_done_callback(finished)
    return {"account_id": f"{chain}:{address}", "refresh_phase": phase}


def resume(settings: Settings, client: httpx.AsyncClient) -> None:
    with Session(library_engine(Path(settings.static_root))) as db:
        accounts = db.execute(select(Account.chain_id, Account.address).where(
            Account.chain_id.in_(_CHAINS), Account.refresh_phase.in_(("holdings", "metadata")),
        )).all()
    for chain, address in accounts:
        refresh(f"{chain}:{address}", settings, client)


async def cancel(address: str | None = None) -> None:
    tasks = [task for key, task in _running.items() if address is None or key == address]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
