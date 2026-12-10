# Akahu — New Zealand banks as a Securo provider plugin

Connects your New Zealand banks to Securo through
[Akahu](https://akahunz.zendesk.com/hc/en-us) using a **free Personal App**:
there is no server-side credential, no OAuth redirect and no per-user fee.

## Why a plugin

Akahu was carried as a native provider in the fork
(`backend/app/providers/akahu.py`). ADR 0023 says a new bank provider is a
plugin, and the plugin contract now covers everything that provider needed:
credentials, an entrypoint, declared hosts, and a payload of accounts and
transactions that goes through the same sync pipeline as Pluggy, Enable Banking
and SimpleFIN. Keeping it as a plugin means it never conflicts with an upstream
merge again, and other New Zealand users can install it.

## Setting it up

1. Create a free Personal App at <https://my.akahu.nz/developers> and copy its
   **User Access Token** (`user_token_…`) and **App ID Token** (`app_token_…`).
2. Install this plugin, and add an **Akahu** connection with both tokens. Either
   token field accepts a combined paste of both if that is easier.
3. **Only these accounts** is optional. Fill it in when the Personal App reaches
   more accounts than this Securo workspace should hold — a second instance for
   a business, say, fed by the same tokens as the household one. List account
   names or `acc_…` ids, comma or newline separated; leave it empty to publish
   every account. A name that matches nothing publishes nothing, and the sync's
   state reports `accounts_published` so that is visible rather than silent.
4. The first sync reads 365 days of history, because that is what a Personal
   App is granted. Later syncs read from 14 days before the last full sync.

## What it does

- Reads `GET /v1/accounts` and each account's transactions, paging on
  `cursor.next`.
- Also reads `GET /v1/transactions/pending`, and sends those rows with
  `status: "pending"`. Akahu holds a card authorisation there until it books,
  so without this feed a charge taken today can be missing from Securo until
  the next day. A pending row the settled feed also carries is dropped from the
  payload, so a charge settling does not show twice. The plugin syncs hourly,
  which is as often as Akahu lets a refresh run.
- Asks Akahu for an on-demand refresh before reading. Akahu serves a cached copy
  and re-pulls from the bank on its own schedule, so without this a sync can read
  data a day older than the bank's. A refresh too soon for Akahu answers 429,
  which means the data is as fresh as it gets and is not treated as a failure.
- Files each transaction on the **New Zealand** ledger date. Akahu reports NZ
  midnight as a UTC instant, so the UTC date is a day behind and the 1st of a
  month lands in the previous one.
- Reads a **full year** for an account this connection has not published before,
  even when it was added to a connection that has synced for months. The window
  Securo hands a sync belongs to the connection, so a newly added account would
  otherwise arrive with a fortnight of rows and look like a bank that opened
  last week. Which accounts were published is kept in the sync's state.
- Keeps each account's own institution name and logo, because one Personal App
  spans several banks.
- Reports a truncated account as a partial feed (`transactions: null`) rather
  than claiming a complete one, so a page limit can never expire rows.

## Tokens are personal

Both tokens are secret fields, sealed by Securo and sent only to this plugin's
process. The plugin reaches `api.akahu.nz` and `cdn.akahu.nz` and nothing else.

## Installing it

Through a Securo catalog, the normal way: install the plugin from the catalog,
then add an **Akahu** connection and paste the two tokens. On an instance that
had Akahu as a built-in provider before this plugin existed, the connection has
to be moved onto the plugin once — that migration is not part of this
repository.

## Tests

```bash
python -m pytest -q
SECRET_KEY=$(python -c 'print("k" * 40)') \
SECURO_BACKEND=../securo/backend python -m pytest -q   # also checks the contract
```

The mapping tests run anywhere. The three contract tests hand the payload to
Securo's own `parse_payload`, which is what it does with a sync reply, so a
field that drifts fails here instead of in a live sync — they need a Securo
checkout, because the contract lives in Securo and not here, plus a throwaway
`SECRET_KEY` for Securo's settings. Without those they skip and the skip names
the import error that caused it.
