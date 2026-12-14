#!/usr/bin/env python3
"""Mirror Allowance Ledger entries into Kinboard pocket money — via the API.

The Allowance Ledger (SQLite) is the single source of truth. The ledger app
pushes its full state to Kinboard's Integration API on every save; this is
the 5-minute backstop (Dagu DAG ledger-kinboard-sync) in case a push was
missed, and it makes exactly the same push:

    POST /api/integration/v1/pocket-money/ledger-sync
    { accounts: [{ account_id, entries: [{ entry_id, amount_cents, note,
      entry_date, auto }] }] }

The endpoint reconciles: entries are adopted, inserted, updated and deleted
until Kinboard matches the push, and each balance becomes the ledger's sum.
A repeat push is a no-op. This client never touches Kinboard's database —
the direct-DB sync it replaces lives on in sync_pocket_money.py and the
ledger-sync:pre-api image, kept for rollback.

Stdlib only. Env:
    LEDGER_DB               ledger SQLite file (default /ledger/ledger.db)
    KINBOARD_API_URL        base URL of the Kinboard webapp
                            (default http://kinboard-webapp:3000, its name
                            and port on the docker_kinboard network)
    KINBOARD_API_TOKEN_FILE file holding the integration token
                            (default /kinboard-api-token)
"""
import json
import os
import sqlite3
import urllib.request

LEDGER_DB = os.environ.get("LEDGER_DB", "/ledger/ledger.db")
API_URL = os.environ.get("KINBOARD_API_URL", "http://kinboard-webapp:3000")
TOKEN_FILE = os.environ.get("KINBOARD_API_TOKEN_FILE", "/kinboard-api-token")

KID_TO_ACCOUNT = {
    1: "299a0f01-9999-4198-ad7d-ff2346f4d3a0",  # Emma
    2: "e1831a10-bd9c-4623-ae5e-0205b7299549",  # Matthew
}


def main():
    with open(TOKEN_FILE) as f:
        token = f.read().strip()

    led = sqlite3.connect(f"file:{LEDGER_DB}?mode=ro", uri=True)
    entries = led.execute(
        "SELECT id, kid_id, amount_cents, note, entry_date, auto "
        "FROM entries ORDER BY id"
    ).fetchall()
    kids = dict(led.execute("SELECT id, name FROM kids"))
    led.close()

    accounts = {}
    sums = {}
    for eid, kid, amount, note, edate, auto in entries:
        account = KID_TO_ACCOUNT[kid]
        accounts.setdefault(account, []).append({
            "entry_id": eid,
            "amount_cents": amount,
            "note": note,
            "entry_date": edate,
            "auto": bool(auto),
        })
        sums[kid] = sums.get(kid, 0) + amount

    payload = json.dumps({
        "accounts": [
            {"account_id": account, "entries": ents}
            for account, ents in accounts.items()
        ]
    }).encode()
    req = urllib.request.Request(
        f"{API_URL}/api/integration/v1/pocket-money/ledger-sync",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read())

    print(
        f"sync ok (api): adopted={result['adopted']} "
        f"inserted={result['inserted']} updated={result['updated']} "
        f"deleted={result['deleted']} "
        + " ".join(
            f"{kids[k]}=${sums.get(k, 0) / 100:.2f}"
            for k in sorted(KID_TO_ACCOUNT)
        )
    )


if __name__ == "__main__":
    main()
