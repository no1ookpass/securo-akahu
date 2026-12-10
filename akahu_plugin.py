"""Akahu (New Zealand open finance) as a Securo bank provider plugin.

This is the fork's native provider (`backend/app/providers/akahu.py` before the
plugin move) with its decisions kept and its core coupling removed. What it
does, in the same order the native one did:

* pastes two Personal App tokens from https://my.akahu.nz/developers, which are
  inherently personal, so there are no server-side credentials and no OAuth;
* asks Akahu for an on-demand refresh before reading, because Akahu serves a
  cached copy of the bank's data;
* reads `GET /v1/accounts` and each account's `GET /v1/accounts/{id}/transactions`,
  paging on `cursor.next`;
* files every transaction on the **New Zealand** ledger date. Akahu sends NZ
  midnight as a UTC instant, so reading the UTC date files each row a day early
  and the 1st of a month into the month before it;
* keeps each account's own institution (name and logo) because one Akahu
  Personal App spans many banks.

What changed: the tokens are two secret fields rather than one combined paste,
the records are returned as a payload instead of written through the provider
interface, and HTTP is the standard library rather than httpx, because a plugin
gets only the standard library unless it ships a hashed lockfile.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

#: Personal apps are granted 365 days of history, so backfill that far on the
#: first sync. Later syncs pass an explicit `since`.
HISTORY_DAYS = 365

#: Akahu pages 100 transactions at a time; this caps the pages per account.
PAGE_LIMIT = 25

HTTP_TIMEOUT = 30.0
#: Akahu's API host. The .io domain, not .nz: the native provider's own default
#: was `https://api.akahu.io`, and `api.akahu.nz` does not resolve.
API_BASE = "https://api.akahu.io/v1"

#: Akahu's ledger date is the New Zealand civil date, not the UTC one.
LEDGER_TZ = ZoneInfo("Pacific/Auckland")

USER_TOKEN_PREFIX = "user_token_"
APP_TOKEN_PREFIX = "app_token_"

#: Anything unmodelled (LOAN, TERMDEPOSIT, ...) falls back to `checking`.
ACCOUNT_TYPES = {
    "CHECKING": "checking",
    "SAVINGS": "savings",
    "CREDITCARD": "credit_card",
    "KIWISAVER": "investment",
    "INVESTMENT": "investment",
    "WALLET": "wallet",
}


class NeedsAuth(Exception):
    """The tokens are wrong or revoked. Securo marks the connection expired."""


class RateLimited(Exception):
    """Akahu is throttling us. Not a failure; Securo retries on its schedule."""


def _tokens(secrets: dict) -> tuple[str, str]:
    """The two Personal App tokens, tolerating a combined paste.

    The manifest asks for them in their own fields, but a value that carries
    both prefixes is split rather than refused, so a paste from the Akahu
    Developers page works in either field.
    """
    user = str(secrets.get("user_token") or "").strip()
    app = str(secrets.get("app_token") or "").strip()
    parts = f"{user} {app}".split()
    if not user or not app:
        found_user = next((p for p in parts if p.startswith(USER_TOKEN_PREFIX)), "")
        found_app = next((p for p in parts if p.startswith(APP_TOKEN_PREFIX)), "")
        user, app = found_user, found_app
    if not user or not app:
        raise NeedsAuth(
            "Akahu needs both a User Access Token (user_token_...) and an App ID "
            "Token (app_token_...) from https://my.akahu.nz/developers"
        )
    return user, app


def _decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _money(value: Decimal) -> str:
    """Amounts travel as strings; a float would lose cents on the way."""
    return str(Decimal(value).quantize(Decimal("0.01")))


def _ledger_date(value) -> date | None:
    """Akahu's `date` as the New Zealand calendar date of the entry.

    Akahu reports NZ midnight as `...T11:00:00.000Z` under NZDT and
    `...T12:00:00.000Z` under NZST, so the UTC date is a day behind. A value
    with no time component is taken as a plain date.
    """
    if not value:
        return None
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.date()
    return parsed.astimezone(LEDGER_TZ).date()


def _object(value, context: str) -> dict:
    if not isinstance(value, dict):
        raise RuntimeError(f"Akahu {context}: expected an object, got {type(value).__name__}")
    return value


def _optional_object(value, context: str) -> dict:
    return {} if value is None else _object(value, context)


def _items(payload: dict, context: str) -> list[dict]:
    """Collection entries, refusing a payload that omits or mistypes `items`.

    A `{"success": true}` with no `items` must not read as "no data": an account
    or transaction sync would then report an empty result and silently import
    nothing, which is indistinguishable from a genuinely empty account.
    """
    items = payload.get("items")
    if not isinstance(items, list):
        raise RuntimeError(f"Akahu {context}: expected an `items` list, got {type(items).__name__}")
    return [_object(item, f"{context} item") for item in items]


def _last4(value) -> str | None:
    """The last four characters of a formatted account number."""
    text = "".join(ch for ch in str(value or "") if ch.isalnum())
    return text[-4:] if len(text) >= 4 else None


def account_type(akahu_type) -> str:
    return ACCOUNT_TYPES.get(str(akahu_type or "").upper(), "checking")


def _logo_url(value) -> str | None:
    """Akahu's logo, only over https and only on a host the manifest declares."""
    url = str(value or "").strip()
    if not url.startswith("https://"):
        return None
    host = urllib.parse.urlsplit(url).hostname or ""
    if not (host == "cdn.akahu.nz" or host.endswith(".akahu.nz")):
        return None
    return url[:500]


def build_account(raw: dict) -> dict | None:
    """One Akahu account as a payload account, or None when it can't be used."""
    account = _object(raw, "account")
    account_id = account.get("_id")
    if not account_id:
        return None
    if str(account.get("status") or "ACTIVE").upper() == "INACTIVE":
        # Akahu lost access to this account. The stored Securo row and its
        # history stay put; it is simply not refreshed this run.
        return None

    balance_obj = _optional_object(account.get("balance"), "balance")
    balance = _decimal(balance_obj.get("current")) or Decimal("0")
    currency = str(balance_obj.get("currency") or "NZD")
    kind = account_type(account.get("type"))
    if kind == "credit_card" and balance < 0:
        # Akahu reports card debt as a negative balance; Securo stores
        # positive-for-debt, as Pluggy and Enable Banking do.
        balance = -balance

    connection = _optional_object(account.get("connection"), "connection")
    built = {
        "external_id": str(account_id),
        "name": str(account.get("name") or "Account")[:255],
        "type": kind,
        "balance": _money(balance),
        "currency": currency[:3],
        "masked_number": _last4(account.get("formatted_account")),
        # One Akahu connection spans many institutions, so the institution
        # belongs to the account rather than to the connection.
        "institution_external_id": (connection.get("_id") or None),
        "institution_name": (str(connection.get("name"))[:255] if connection.get("name") else None),
        "institution_logo_url": _logo_url(connection.get("logo")),
    }
    if kind == "credit_card":
        limit = _decimal(balance_obj.get("limit"))
        if limit is not None:
            built["credit_limit"] = _money(limit)
    return {key: value for key, value in built.items() if value is not None}


def build_transaction(
    raw: dict,
    payee_source: str = "auto",
    *,
    status: str = "posted",
    external_id: str | None = None,
) -> dict | None:
    """One Akahu transaction as a payload transaction, or None when unusable.

    `external_id` stands in for a row Akahu does not name itself, which is every
    row in the pending feed: nothing booked yet, so there is no ledger entry to
    key it by (see `_pending_key`). A settled row without an `_id` is still
    unusable, because Securo could never match it to the same entry again.
    """
    txn_id = raw.get("_id") or external_id
    amount = _decimal(raw.get("amount"))
    txn_date = _ledger_date(raw.get("date"))
    if not txn_id or amount is None or txn_date is None:
        return None

    # Akahu signs the amount; `type` carries the direction and the amount is
    # positive, as the contract requires.
    kind = "debit" if amount < 0 else "credit"

    payee = None
    if payee_source in ("auto", "merchant"):
        merchant = _optional_object(raw.get("merchant"), "merchant")
        payee = (str(merchant.get("name") or "").strip() or None)

    category = _optional_object(raw.get("category"), "category")
    groups = _optional_object(category.get("groups"), "category groups")
    personal = _optional_object(groups.get("personal_finance"), "category groups")
    provider_category = personal.get("name") or category.get("name") or None

    built = {
        "external_id": str(txn_id),
        "description": str(raw.get("description") or "Transaction").strip()[:500] or "Transaction",
        "amount": _money(amount.copy_abs()),
        "date": txn_date.isoformat(),
        "type": kind,
        "status": status,
        "payee": (payee[:200] if payee else None),
        "provider_category": (str(provider_category)[:100] if provider_category else None),
        # Kept for search, rules and the merchant logo already in the row.
        "raw_data": raw,
    }
    return {key: value for key, value in built.items() if value is not None}


class Client:
    """Akahu's HTTP surface, over the standard library."""

    def __init__(self, user_token: str, app_token: str, base: str = API_BASE) -> None:
        self._base = base.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {user_token}",
            "X-Akahu-Id": app_token,
            "Accept": "application/json",
            "User-Agent": "Securo/0.1 (+https://usesecuro.com)",
        }

    def request(self, method: str, path: str, params: dict | None = None) -> dict:
        url = f"{self._base}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url, method=method, headers=self._headers)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            detail = error.read()[:200].decode("utf-8", "replace")
            if status in (401, 403):
                # Revoked tokens, or the app isn't scoped for this resource.
                # Either way the person must paste fresh tokens.
                raise NeedsAuth(
                    f"Akahu rejected the credentials ({status} for {path}). "
                    "Reconnect with fresh tokens from https://my.akahu.nz/developers"
                ) from error
            if status == 429:
                raise RateLimited(f"Akahu {method} {path} is throttled") from error
            raise RuntimeError(f"Akahu {method} {path} answered {status}: {detail}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Akahu {method} {path} couldn't be reached: {error.reason}") from error

        try:
            data = json.loads(body)
        except ValueError as error:
            raise RuntimeError(f"Akahu {method} {path} didn't answer JSON") from error
        if not isinstance(data, dict):
            raise RuntimeError(f"Akahu {method} {path} answered {type(data).__name__}")
        if not data.get("success", True):
            raise RuntimeError(f"Akahu {method} {path} reported failure: {str(data)[:200]}")
        return data


def _try_refresh(client: Client) -> None:
    """Ask Akahu to re-pull from the bank before we read.

    Akahu serves a cached copy and refreshes it on its own schedule, so without
    this a sync can read data a day older than the bank has. A refresh that is
    too soon answers 429, which means the data is as fresh as it gets: not a
    failure. Anything else is ignored too, so a refresh problem never costs a
    sync.
    """
    try:
        client.request("POST", "/refresh")
    except NeedsAuth:
        raise
    except Exception:  # noqa: BLE001 - a refresh problem must not fail the sync
        return


def _transactions(client: Client, account_id: str, since: date) -> list[dict] | None:
    """Every transaction of the account from `since` on, or None if truncated.

    None tells Securo this is a partial feed: it keeps what it has and does no
    clean-up, which is what `complete_feed` promises only when we really did
    read the whole window.
    """
    end = datetime.now(timezone.utc)
    midnight = datetime.combine(since, time.min, tzinfo=LEDGER_TZ)
    params = {
        # `start` is exclusive and compared in UTC, so ask for the instant just
        # before NZ midnight of the first wanted day.
        "start": (midnight.astimezone(timezone.utc) - timedelta(milliseconds=1)).isoformat(),
        "end": end.isoformat(),
    }

    found: list[dict] = []
    for _ in range(PAGE_LIMIT):
        page = client.request("GET", f"/accounts/{account_id}/transactions", params)
        for raw in _items(page, "transactions"):
            built = build_transaction(raw)
            if built is not None:
                found.append(built)
        cursor = _optional_object(page.get("cursor"), "cursor").get("next")
        if not cursor:
            return found
        params["cursor"] = cursor
    return None


def _pending_transactions(client: Client) -> dict[str, list[dict]] | None:
    """Pending rows, grouped by account, or None when the feed was truncated.

    Akahu keeps pending rows in a feed of their own, workspace-wide, and they
    are what a person sees at the bank before anything settles. None means a
    page was lost: Securo must then treat the run as partial, because a pending
    row missing from half a feed looks exactly like a cancelled one.
    """
    found: dict[str, list[dict]] = {}
    seen: dict[str, int] = {}
    params: dict[str, str] = {}
    for _ in range(PAGE_LIMIT):
        page = client.request("GET", "/transactions/pending", params)
        for raw in _items(page, "transactions"):
            account_id = str(raw.get("_account") or "")
            built = build_transaction(raw, status="pending", external_id=_pending_key(raw, seen))
            if account_id and built is not None:
                found.setdefault(account_id, []).append(built)
        cursor = _optional_object(page.get("cursor"), "cursor").get("next")
        if not cursor:
            return found
        params["cursor"] = cursor
    return None


#: What a pending row's key starts with, so it can never be confused with an
#: `_id` Akahu would itself give the entry once it books.
PENDING_KEY_PREFIX = "pending:"


def _pending_key(raw: dict, seen: dict[str, int]) -> str:
    """A key for a pending row, which Akahu does not name.

    Akahu's pending feed is what the bank has authorised and not yet booked, so
    the rows carry no `_id`: there is no ledger entry to name. A key built from
    what the row does say - account, date, amount, direction and description -
    survives from one sync to the next, so the next sync updates the row it
    already made instead of adding it again. A settled entry arrives under its
    own `_id`, which Securo's pending/posted twin match then folds into this
    row, so the two keys never both live.

    Two identical charges on one day (two coffees, same card, same price) hash
    the same, so the run counts occurrences and keeps them apart by their order
    in the feed.
    """
    fingerprint = "|".join(
        str(raw.get(field) or "")
        for field in ("_account", "date", "amount", "type", "description")
    )
    digest = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:20]
    seen[digest] = seen.get(digest, 0) + 1
    return f"{PENDING_KEY_PREFIX}{digest}:{seen[digest]}"


# The same charge can sit in both feeds for a while as it settles. Two rows for
# one purchase is worse than a day without it, so a pending row that matches a
# settled one on the day, amount, direction and description is dropped. Keying
# on the description as well keeps two identical purchases on one day apart.
def _pending_only(settled: list[dict], pending: list[dict]) -> list[dict]:
    if not settled:
        return pending
    seen = {
        (row["date"], row["amount"], row["type"], (row.get("description") or "").lower())
        for row in settled
    }
    return [
        row
        for row in pending
        if (row["date"], row["amount"], row["type"], (row.get("description") or "").lower())
        not in seen
    ]


#: The connection's optional `only_accounts` setting: which accounts to publish.
#: Empty means every account the Personal App can see, which is what a single
#: ledger wants and what a business one usually does not - the same tokens reach
#: every account of every bank that person connected, a partner's included.
ONLY_ACCOUNTS_FIELD = "only_accounts"


def wanted_accounts(value: object) -> set[str] | None:
    """The ids and names `only_accounts` lists, or None when it lists nothing.

    One setting, comma or newline separated, matched against each Akahu
    account's id (`acc_cmx...`) and its name, ignoring case and spaces around
    it. A name is what a person knows; the id is what survives a rename, and an
    account answers to either.
    """
    if not isinstance(value, str):
        return None
    wanted = {
        entry.strip().casefold()
        for line in value.splitlines()
        for entry in line.split(",")
        if entry.strip()
    }
    return wanted or None


def account_is_wanted(raw: dict, wanted: set[str]) -> bool:
    """Whether this raw Akahu account is one the connection asked for."""
    account = _object(raw, "account")
    for value in (account.get("_id"), account.get("name")):
        text = str(value or "").strip().casefold()
        if text and text in wanted:
            return True
    return False


def _published_before(state: object) -> set[str]:
    """The account ids this connection published on an earlier run.

    Older state has no `accounts` list, and reading that as "nothing was ever
    published" is the safe way round: every account then reads its own history
    once more, which is the same data it already has.
    """
    if not isinstance(state, dict):
        return set()
    ids = state.get("accounts")
    if not isinstance(ids, list):
        return set()
    return {str(account_id) for account_id in ids if account_id}


def _since_for(external_id: str, since: date, known: set[str], today: date) -> date:
    """The first day to read for one account.

    `since` is Securo's window: the connection's last full sync minus an
    overlap, so a run picks up what settled since the last one. An account
    added to a connection that has synced before would inherit that same small
    window and land with a fortnight of history, which looks like a bank that
    only just opened. An account this connection has not published yet reads
    its own year instead - the same window a first sync gives a new connection.
    """
    if external_id in known:
        return since
    return min(since, today - timedelta(days=HISTORY_DAYS))


class Plugin:
    def sync(self, params: dict, context) -> dict:
        """One sync: the accounts, each with its transactions.

        `params["since"]` is the first day Securo wants again (None on the first
        sync) and `params["state"]` is what the last sync returned. Secrets are
        sealed by Securo and arrive in `context.secrets`; the connection's
        non-secret settings, `only_accounts` among them, in `context.config`.
        """
        user_token, app_token = _tokens(context.secrets)
        client = Client(user_token, app_token)
        _try_refresh(client)

        seen_accounts = _items(client.request("GET", "/accounts"), "accounts")
        wanted = wanted_accounts(dict(getattr(context, "config", {}) or {}).get(ONLY_ACCOUNTS_FIELD))
        raw_accounts = [
            raw for raw in seen_accounts if wanted is None or account_is_wanted(raw, wanted)
        ]
        today = datetime.now(timezone.utc).astimezone(LEDGER_TZ).date()
        since = _ledger_date(params.get("since")) or (today - timedelta(days=HISTORY_DAYS))
        known = _published_before(params.get("state"))

        pending = _pending_transactions(client)

        accounts = []
        for raw in raw_accounts:
            built = build_account(raw)
            if built is None:
                continue
            if pending is None:
                # A half-read pending feed is no evidence of what is still
                # pending, so the run is partial and Securo deletes nothing.
                built["transactions"] = None
            else:
                settled = _transactions(
                    client, built["external_id"], _since_for(built["external_id"], since, known, today)
                )
                built["transactions"] = (
                    None
                    if settled is None
                    else settled + _pending_only(settled, pending.get(built["external_id"], []))
                )
            accounts.append(built)

        return {
            # The counts are here to read: a name in `only_accounts` that matches
            # nothing publishes no account, and 0 in `accounts_published` says so
            # instead of looking like an empty bank.
            "state": {
                "last_sync": today.isoformat(),
                "accounts_published": len(accounts),
                "accounts_left_out": len(seen_accounts) - len(raw_accounts),
                "accounts": [account["external_id"] for account in accounts],
            },
            "data": {"contract": 1, "accounts": accounts},
        }


plugin = Plugin()
