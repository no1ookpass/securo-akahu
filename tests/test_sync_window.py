"""What window each account is read over.

Securo hands the plugin one `since`: the connection's last full sync minus an
overlap, which is right for accounts the connection has been reading all along
and wrong for one added since. These tests pin the difference, because getting
it wrong is invisible - the account simply looks like a bank that opened last
week.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from test_akahu_plugin import PAGES, _sync

import akahu_plugin as akahu


def _ledger_today():
    return datetime.now(timezone.utc).astimezone(akahu.LEDGER_TZ).date()


def _since_asked_for(fake, account_id: str) -> str:
    """The first ledger day the plugin asked for on that account."""
    paths = [params for path, params in fake.queries if path == f"/accounts/{account_id}/transactions"]
    assert len(paths) == 1, paths
    # `start` is the instant one millisecond before NZ midnight of that day.
    start = datetime.fromisoformat(paths[0]["start"])
    return (start.astimezone(akahu.LEDGER_TZ) + timedelta(milliseconds=1)).date().isoformat()


def test_a_known_account_is_read_from_securo_s_window(monkeypatch) -> None:
    reply, fake = _sync(
        monkeypatch,
        PAGES,
        since="2026-11-26",
        state={"accounts": ["acc_checking", "acc_card"]},
    )
    assert _since_asked_for(fake, "acc_checking") == "2026-11-26"
    assert _since_asked_for(fake, "acc_card") == "2026-11-26"
    assert reply["state"]["accounts"] == ["acc_checking", "acc_card"]


def test_an_account_new_to_the_connection_reads_its_own_year(monkeypatch) -> None:
    # The card was added to a connection that synced before, so Securo's window
    # is a fortnight. It has a year of history and must be asked for it.
    reply, fake = _sync(
        monkeypatch,
        PAGES,
        since="2026-11-26",
        state={"accounts": ["acc_checking"]},
    )
    expected = (_ledger_today() - timedelta(days=akahu.HISTORY_DAYS)).isoformat()
    assert _since_asked_for(fake, "acc_checking") == "2026-11-26"
    assert _since_asked_for(fake, "acc_card") == expected
    assert reply["state"]["accounts"] == ["acc_checking", "acc_card"]


def test_a_state_from_before_this_field_reads_every_account_in_full(monkeypatch) -> None:
    # No `accounts` list means the connection has published accounts without
    # recording them. Re-reading a year is the safe reading of that.
    _, fake = _sync(monkeypatch, PAGES, since="2026-11-26")
    expected = (_ledger_today() - timedelta(days=akahu.HISTORY_DAYS)).isoformat()
    assert _since_asked_for(fake, "acc_checking") == expected
    assert _since_asked_for(fake, "acc_card") == expected


def test_a_full_window_is_never_narrowed(monkeypatch) -> None:
    # A first sync already asks for 365 days; an unknown account keeps it.
    expected = (_ledger_today() - timedelta(days=akahu.HISTORY_DAYS)).isoformat()
    _, fake = _sync(monkeypatch, PAGES, since=expected, state={"accounts": []})
    assert _since_asked_for(fake, "acc_checking") == expected


def test_the_window_helper_prefers_the_wider_of_the_two() -> None:
    today = _ledger_today()
    year = today - timedelta(days=akahu.HISTORY_DAYS)
    # Known: exactly Securo's window, even when that is wider than a year.
    assert akahu._since_for("acc_1", year - timedelta(days=30), {"acc_1"}, today) == year - timedelta(days=30)
    # Unknown: a year, even when Securo's window is narrower.
    assert akahu._since_for("acc_2", today - timedelta(days=14), set(), today) == year
    # Unknown with an already wider window: it stays wider.
    assert akahu._since_for("acc_2", year - timedelta(days=30), set(), today) == year - timedelta(days=30)
