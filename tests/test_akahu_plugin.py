"""Checks the plugin's mapping, and its payload against Securo's own contract.

Two kinds of test here:

* the mapping tests run anywhere, and check the decisions that matter - the New
  Zealand ledger date, signed amounts, card debt, payee and provider category;
* the contract tests hand the payload to `app.plugins.contract.parse_payload`,
  which is exactly what Securo does with a sync reply, so a field that drifts
  fails here instead of in a live sync.

The contract tests need a Securo checkout, because the contract lives in Securo
and not in this repository. Point `SECURO_BACKEND` at its `backend/` directory.
Importing Securo loads its settings, which want an instance secret; a throwaway
`SECRET_KEY` satisfies that without a database:

    SECRET_KEY=$(python -c 'print("k" * 40)') \
    SECURO_BACKEND=../securo/backend python -m pytest -q

Without the checkout those three tests skip - naming the import error that made
them skip, so a broken environment cannot look like a pass - and the rest run.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import akahu_plugin as akahu  # noqa: E402

_backend = os.environ.get("SECURO_BACKEND")
if _backend:
    sys.path.insert(0, str(Path(_backend).resolve()))

try:  # Securo is not a dependency of this plugin; only the contract tests need it.
    from app.plugins.contract import parse_payload
    from app.plugins.manifest import parse_manifest

    SECURO_IMPORT_ERROR = None
except Exception as exc:  # noqa: BLE001 - any import failure means "no Securo here"
    parse_payload = None
    SECURO_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

HAS_SECURO = SECURO_IMPORT_ERROR is None
needs_securo = pytest.mark.skipif(
    not HAS_SECURO,
    reason=f"Securo's contract did not import (set SECURO_BACKEND and SECRET_KEY): {SECURO_IMPORT_ERROR}",
)

CHECKING = {
    "_id": "acc_checking",
    "name": "Streamline",
    "type": "CHECKING",
    "status": "ACTIVE",
    "formatted_account": "12-1234-0123456-00",
    "balance": {"current": 1234.56, "currency": "NZD"},
    "connection": {
        "_id": "conn_asb",
        "name": "ASB",
        "logo": "https://cdn.akahu.nz/logos/institutions/asb.png",
    },
}

CARD = {
    "_id": "acc_card",
    "name": "Zero Visa",
    "type": "CREDITCARD",
    "status": "ACTIVE",
    "formatted_account": "4517-0000-0000-3023",
    "balance": {"current": -842.15, "currency": "NZD", "limit": 4000},
    "connection": {"_id": "conn_kiwibank", "name": "Kiwibank"},
}

GONE = {**CHECKING, "_id": "acc_gone", "status": "INACTIVE"}

DEBIT = {
    "_id": "trans_debit",
    "date": "2026-12-03T11:00:00.000Z",  # NZ midnight under NZDT
    "amount": -12.5,
    "description": "PAK N SAVE SILVERDALE",
    "merchant": {"name": "Pak n Save"},
    "category": {
        "name": "Groceries",
        "groups": {"personal_finance": {"name": "Food & Dining"}},
    },
}

CREDIT = {
    "_id": "trans_credit",
    # NZ midnight on 1 July under NZST is 2026-06-30T12:00Z: the UTC date is
    # the day before, which is the mistake this conversion exists to avoid.
    "date": "2026-06-30T12:00:00.000Z",
    "amount": 3210.55,
    "description": "Salary",
}


@needs_securo
def test_manifest_is_accepted() -> None:
    manifest = json.loads((ROOT / "securo-plugin.json").read_text())
    parsed = parse_manifest(manifest)
    [integration] = parsed.contributes.integrations
    assert integration.provides == ["accounts", "transactions"]
    assert integration.complete_feed is True
    assert {field.key for field in integration.fields} == {"user_token", "app_token", "only_accounts"}
    # The two tokens are sealed; the account filter is not a secret, so it is
    # shown again on the connection.
    sealed = {field.key: field.secret for field in integration.fields}
    assert sealed == {"user_token": True, "app_token": True, "only_accounts": False}
    assert {field.key: field.required for field in integration.fields}["only_accounts"] is False


def test_the_manifest_names_this_repository() -> None:
    manifest = json.loads((ROOT / "securo-plugin.json").read_text())
    assert manifest["id"] == "no1ookpass/akahu"
    assert manifest["repository"] == "https://github.com/no1ookpass/securo-akahu"
    # The hosts the code is allowed to reach, and the ones a logo may point at.
    hosts = {entry["host"] for entry in manifest["network"]}
    assert hosts == {"api.akahu.io", "cdn.akahu.nz"}
    assert akahu.API_BASE.startswith("https://api.akahu.io/")


def test_tokens_accept_either_field_or_a_combined_paste() -> None:
    user, app = akahu._tokens({"user_token": "user_token_abc", "app_token": "app_token_def"})
    assert (user, app) == ("user_token_abc", "app_token_def")

    combined = "user_token_abc app_token_def"
    user, app = akahu._tokens({"user_token": combined, "app_token": ""})
    assert (user, app) == ("user_token_abc", "app_token_def")

    try:
        akahu._tokens({"user_token": "nonsense", "app_token": ""})
    except akahu.NeedsAuth:
        pass
    else:  # pragma: no cover
        raise AssertionError("a paste without both prefixes must ask to reconnect")


def test_ledger_date_is_the_new_zealand_day() -> None:
    # NZ midnight on 4 Dec (NZDT, UTC+13) and on 1 Jul (NZST, UTC+12).
    assert akahu._ledger_date("2026-12-03T11:00:00.000Z") == date(2026, 12, 4)
    assert akahu._ledger_date("2026-06-30T12:00:00.000Z") == date(2026, 7, 1)
    assert akahu._ledger_date("2026-03-01") == date(2026, 3, 1)
    assert akahu._ledger_date(None) is None


def test_accounts_map_types_signs_and_institution() -> None:
    checking = akahu.build_account(CHECKING)
    assert checking["type"] == "checking"
    assert checking["balance"] == "1234.56"
    # The tail of "12-1234-0123456-00" with separators stripped, as Securo's
    # own mask_last4 does, so existing rows keep the same identifier.
    assert checking["masked_number"] == "5600"
    assert checking["institution_name"] == "ASB"
    assert checking["institution_logo_url"].startswith("https://cdn.akahu.nz/")

    card = akahu.build_account(CARD)
    # Akahu reports debt negative; Securo stores it positive.
    assert card["type"] == "credit_card"
    assert card["balance"] == "842.15"
    assert card["credit_limit"] == "4000.00"
    assert card["masked_number"] == "3023"
    # No logo on this connection: the field is left out rather than sent empty.
    assert "institution_logo_url" not in card

    assert akahu.build_account(GONE) is None
    assert akahu.build_account({"name": "no id"}) is None


def test_logos_may_only_point_at_a_declared_host() -> None:
    logo = "https://cdn.akahu.nz/logos/institutions/asb.png"
    assert akahu._logo_url(logo) == logo
    # Securo refuses a logo URL outside the manifest's network, because showing
    # one makes every viewer's browser fetch it.
    assert akahu._logo_url("https://example.com/logo.png") is None
    assert akahu._logo_url("http://cdn.akahu.nz/logo.png") is None


def test_transactions_carry_direction_payee_and_provider_category() -> None:
    debit = akahu.build_transaction(DEBIT)
    assert debit["type"] == "debit"
    assert debit["amount"] == "12.50"  # positive, direction in `type`
    assert debit["date"] == "2026-12-04"
    assert debit["payee"] == "Pak n Save"
    assert debit["provider_category"] == "Food & Dining"
    assert debit["raw_data"]["_id"] == "trans_debit"

    credit = akahu.build_transaction(CREDIT)
    assert credit["type"] == "credit"
    assert credit["amount"] == "3210.55"
    assert credit["date"] == "2026-07-01"
    assert "payee" not in credit


def test_collection_needs_an_items_list() -> None:
    try:
        akahu._items({"success": True}, "accounts")
    except RuntimeError as error:
        assert "items" in str(error)
    else:  # pragma: no cover
        raise AssertionError("a reply without items must not read as empty")


class _FakeClient:
    """What `Client.request` returns, without a network."""

    def __init__(self, pages: dict) -> None:
        self.pages = pages
        self.calls: list[tuple[str, str]] = []
        # (path, params) per call, for the tests that care what was asked for.
        self.queries: list[tuple[str, dict]] = []

    def request(self, method: str, path: str, params=None) -> dict:
        self.calls.append((method, path))
        self.queries.append((path, dict(params or {})))
        if path == "/refresh":
            return {"success": True}
        if path == "/accounts":
            return {"success": True, "items": [CHECKING, CARD, GONE]}
        if path == "/transactions/pending" and path not in self.pages:
            return {"success": True, "items": []}
        transactions = self.pages.get(path)
        if isinstance(transactions, Exception):
            raise transactions
        return transactions


def _sync(monkeypatch, pages: dict, since=None, config=None, state=None) -> tuple[dict, _FakeClient]:
    fake = _FakeClient(pages)
    monkeypatch.setattr(akahu, "Client", lambda user, app: fake)
    reply = akahu.plugin.sync(
        {"since": since, "state": dict(state or {})},
        type(
            "Ctx",
            (),
            {
                "secrets": {"user_token": "user_token_a", "app_token": "app_token_b"},
                "config": dict(config or {}),
            },
        )(),
    )
    return reply, fake


PAGES = {
    "/accounts/acc_checking/transactions": {"success": True, "items": [DEBIT, CREDIT]},
    "/accounts/acc_card/transactions": {"success": True, "items": []},
}


def test_sync_reads_accounts_and_refreshes_first(monkeypatch) -> None:
    reply, fake = _sync(monkeypatch, PAGES)
    assert ("POST", "/refresh") in fake.calls
    assert reply["state"]["last_sync"]
    # Inactive accounts are left out; the rest carry their transactions.
    assert [account["external_id"] for account in reply["data"]["accounts"]] == [
        "acc_checking",
        "acc_card",
    ]


@needs_securo
def test_payload_passes_the_contract(monkeypatch) -> None:
    reply, _ = _sync(monkeypatch, PAGES)
    # The hosts the manifest declares: Securo refuses a logo URL anywhere else.
    manifest = json.loads((ROOT / "securo-plugin.json").read_text())
    hosts = [entry["host"] for entry in manifest["network"]]
    payload = parse_payload(reply["data"], ["accounts", "transactions"], hosts=hosts)
    checking = payload.accounts[0]
    assert checking.balance == Decimal("1234.56")
    assert len(checking.transactions or []) == 2
    assert checking.transactions[0].amount == Decimal("12.50")


def test_a_truncated_account_is_a_partial_feed(monkeypatch) -> None:
    pages = {
        "/accounts/acc_checking/transactions": {
            "success": True,
            "items": [DEBIT],
            "cursor": {"next": "more"},
        },
        "/accounts/acc_card/transactions": {"success": True, "items": []},
    }
    reply, _ = _sync(monkeypatch, pages, since="2026-11-01")
    # Every page reports another waiting, so the page cap is hit and the
    # account is reported as a partial feed rather than a complete one.
    assert reply["data"]["accounts"][0]["transactions"] is None


# Akahu's pending feed names no `_id`: nothing is booked yet, so there is no
# ledger entry to name. This fixture is copied from a real reply for that
# reason - a fixture that invents an `_id` passes while every real row is
# dropped as unusable.
PENDING = {
    "_account": "acc_card",
    "date": "2026-12-06T02:00:00.000Z",
    "amount": -102.35,
    "description": "Capital-Hill Business Auckland NZ",
    "type": "DEBIT",
    "meta": {},
}


@needs_securo
def test_pending_rows_are_sent_and_parse_as_pending(monkeypatch) -> None:
    pages = {
        **PAGES,
        "/transactions/pending": {"success": True, "items": [PENDING]},
    }
    reply, _ = _sync(monkeypatch, pages)
    card = reply["data"]["accounts"][1]
    (sent,) = card["transactions"]
    assert sent["status"] == "pending"
    # Its own key, prefixed so it can never be read as an `_id` Akahu would give
    # the same charge once it books.
    assert sent["external_id"].startswith("pending:")

    payload = parse_payload(
        reply["data"],
        ["accounts", "transactions"],
        hosts=[entry["host"] for entry in json.loads((ROOT / "securo-plugin.json").read_text())["network"]],
    )
    card_payload = next(a for a in payload.accounts if a.external_id == "acc_card")
    (row,) = card_payload.transactions
    assert row.status == "pending"
    assert row.amount == Decimal("102.35")


def test_a_pending_key_holds_still_from_one_sync_to_the_next(monkeypatch) -> None:
    # The key is all Securo has to recognise the row it wrote last time, so a
    # second sync of the same feed must not add a second row.
    pages = {**PAGES, "/transactions/pending": {"success": True, "items": [PENDING]}}
    first, _ = _sync(monkeypatch, pages)
    second, _ = _sync(monkeypatch, pages)
    assert (
        first["data"]["accounts"][1]["transactions"][0]["external_id"]
        == second["data"]["accounts"][1]["transactions"][0]["external_id"]
    )


def test_two_identical_pending_charges_stay_apart(monkeypatch) -> None:
    # Two coffees, same card, same price, same day: Akahu names neither, so the
    # run has to keep them from hashing to one key and losing a row.
    pages = {
        **PAGES,
        "/transactions/pending": {"success": True, "items": [PENDING, dict(PENDING)]},
    }
    reply, _ = _sync(monkeypatch, pages)
    keys = [row["external_id"] for row in reply["data"]["accounts"][1]["transactions"]]
    assert len(keys) == 2
    assert keys[0] != keys[1]


def test_a_pending_twin_of_a_settled_row_is_dropped(monkeypatch) -> None:
    # The same charge sitting in both feeds as it settles must not become two
    # rows: the settled one is the truth, the pending one would be a duplicate.
    twin = {
        "_account": "acc_checking",
        "date": DEBIT["date"],
        "amount": DEBIT["amount"],
        "description": DEBIT["description"],
        "type": "DEBIT",
    }
    pages = {
        **PAGES,
        "/transactions/pending": {"success": True, "items": [twin, PENDING]},
    }
    reply, _ = _sync(monkeypatch, pages)
    checking = reply["data"]["accounts"][0]["transactions"]
    assert all(row["status"] == "posted" for row in checking)
    assert len(checking) == 2
    # The card's own pending row is untouched: nothing settled matches it.
    card = reply["data"]["accounts"][1]["transactions"]
    assert len(card) == 1 and card[0]["status"] == "pending"


def test_a_truncated_pending_feed_makes_the_run_partial(monkeypatch) -> None:
    # Half a pending feed is no evidence of what is still pending: reporting it
    # as complete would let Securo delete rows it simply did not see.
    pages = {
        **PAGES,
        "/transactions/pending": {
            "success": True,
            "items": [PENDING],
            "cursor": {"next": "more"},
        },
    }
    reply, _ = _sync(monkeypatch, pages)
    assert [a["transactions"] for a in reply["data"]["accounts"]] == [None, None]
