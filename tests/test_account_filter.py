"""The connection's `only_accounts` setting: publish some accounts, not all.

One Personal App reaches every account of every bank that person connected, so
a second Securo instance for a business needs a way to take only the accounts
that belong to it. These tests are about that filter and nothing else: what the
payload holds, and what the run says about what it left behind.
"""
from __future__ import annotations

import pytest

import akahu_plugin as akahu
from test_akahu_plugin import (
    CARD,
    CHECKING,
    DEBIT,
    PAGES,
    PENDING,
    _sync,
    needs_securo,
)

# A name, an id, either alone or mixed, spaces and newlines around them.
ONLY_BY_NAME = {"only_accounts": " streamline "}
ONLY_BY_ID = {"only_accounts": "acc_card"}
ONLY_BOTH = {"only_accounts": "Streamline,\nacc_card"}


def _names(reply: dict) -> list[str]:
    return [account["name"] for account in reply["data"]["accounts"]]


def test_without_the_setting_every_account_is_published(monkeypatch) -> None:
    reply, _ = _sync(monkeypatch, PAGES)
    assert _names(reply) == ["Streamline", "Zero Visa"]
    # `acc_gone` is inactive, so it is not published either way, and the filter
    # did not leave anything out.
    assert reply["state"]["accounts_published"] == 2
    assert reply["state"]["accounts_left_out"] == 0


def test_a_name_publishes_that_account_alone(monkeypatch) -> None:
    reply, _ = _sync(monkeypatch, PAGES, config=ONLY_BY_NAME)
    assert _names(reply) == ["Streamline"]
    # `acc_gone` carries the same name, so the filter keeps it too; it is
    # inactive, so it is still not published. Only the card is left out.
    assert reply["state"] == {
        "last_sync": reply["state"]["last_sync"],
        "accounts_published": 1,
        "accounts_left_out": 1,
        "accounts": ["acc_checking"],
    }
    # The one published account still carries its own transactions.
    checking = reply["data"]["accounts"][0]
    assert [row["external_id"] for row in checking["transactions"]] == ["trans_debit", "trans_credit"]


def test_an_id_publishes_that_account_alone(monkeypatch) -> None:
    reply, _ = _sync(monkeypatch, PAGES, config=ONLY_BY_ID)
    assert _names(reply) == ["Zero Visa"]


def test_names_and_ids_together(monkeypatch) -> None:
    reply, _ = _sync(monkeypatch, PAGES, config=ONLY_BOTH)
    assert _names(reply) == ["Streamline", "Zero Visa"]


def test_a_name_that_matches_nothing_publishes_nothing_and_says_so(monkeypatch) -> None:
    # A typo must not look like an empty bank: nothing is published, and the
    # count in the run's state is what names the mistake.
    reply, _ = _sync(monkeypatch, PAGES, config={"only_accounts": "Buisness"})
    assert reply["data"]["accounts"] == []
    assert reply["state"]["accounts_published"] == 0
    assert reply["state"]["accounts_left_out"] == 3


def test_an_account_left_out_takes_its_pending_rows_with_it(monkeypatch) -> None:
    pages = {**PAGES, "/transactions/pending": {"success": True, "items": [PENDING]}}
    reply, _ = _sync(monkeypatch, pages, config=ONLY_BY_NAME)
    (checking,) = reply["data"]["accounts"]
    assert checking["name"] == "Streamline"
    # The pending row belongs to the card, which this connection does not
    # publish, so it appears nowhere in the payload.
    published = [row for account in reply["data"]["accounts"] for row in account["transactions"]]
    assert all(row["status"] == "posted" for row in published)


def test_an_empty_setting_reads_as_no_filter(monkeypatch) -> None:
    # Saving the form with the field blank must not hide every account.
    for blank in ("", "   ", ",\n,", None):
        reply, _ = _sync(monkeypatch, PAGES, config={"only_accounts": blank})
        assert _names(reply) == ["Streamline", "Zero Visa"], blank


@pytest.mark.parametrize(
    "value",
    [None, "", "  ", ",\n,", 42, {"a": "b"}],
)
def test_a_setting_the_form_never_sends_filters_nothing(value) -> None:
    assert akahu.wanted_accounts(value) is None


def test_the_setting_is_read_case_insensitively_and_trimmed() -> None:
    assert akahu.wanted_accounts(" ASB Business , \n acc_123 ") == {"asb business", "acc_123"}


@needs_securo
def test_a_single_account_payload_still_passes_the_contract(monkeypatch) -> None:
    from app.plugins.contract import parse_payload

    reply, _ = _sync(monkeypatch, PAGES, config=ONLY_BY_NAME)
    payload = parse_payload(
        reply["data"],
        ["accounts", "transactions"],
        hosts=[entry["host"] for entry in _manifest_hosts()],
    )
    (account,) = payload.accounts
    assert account.external_id == CHECKING["_id"]
    assert {row.external_id for row in account.transactions} == {DEBIT["_id"], "trans_credit"}
    # The card is not in the payload at all.
    assert all(a.external_id != CARD["_id"] for a in payload.accounts)


def _manifest_hosts() -> list[dict]:
    import json

    from test_akahu_plugin import ROOT

    return json.loads((ROOT / "securo-plugin.json").read_text())["network"]
