#!/usr/bin/env python3
"""Keep the Allowance Ledger and Kinboard pocket money in step, entry by entry.

Kinboard is the source of truth for the children's pocket money; this
ledger is the record-keeping copy. This client reconciles the two over
Kinboard's stock Integration API transaction routes:

    GET    /api/integration/v1/pocket-money/transactions
    POST   /api/integration/v1/pocket-money/transactions  (pocket_money:manage)
    DELETE /api/integration/v1/pocket-money/transactions/{id}

Pairings between ledger entries and board transactions live in the
ledger DB itself (table kinboard_pairs, holding the last-agreed content
as a snapshot). Each run:

  * adopts a pairing for a ledger entry that exactly matches an
    unpaired board transaction (person, amount, date, note);
  * pushes ledger-side changes: a new entry is POSTed, an edited entry
    is replaced (DELETE + POST -- the API has no update, so the entry
    gets a new transaction id), a deleted entry is DELETEd on the board;
  * pulls board-side changes: a transaction with no ledger entry is
    recorded here, an edited transaction rewrites its ledger entry,
    and a paired transaction that has vanished takes its ledger entry
    with it -- unless the ledger entry moved too, in which case the
    edit is re-posted (that is also how an interrupted replace heals);
  * when both sides changed the same entry, Kinboard wins.

Every POST carries a deterministic Idempotency-Key derived from the
entry and its content, so a retry never books twice; the adoption step
heals any run that died between the board write and the local commit.

The bulk full-state push this replaces (sync/api_sync.py, POST
/pocket-money/ledger-sync) is kept, unused, as a fallback. One
behaviour the stock API cannot reproduce: an entry the ledger marks
auto (its own weekly allowance) is booked on the board as a plain
deposit -- the transactions API books deposits and withdrawals only.
Content comparisons therefore use amount, note and date, never type.

Stdlib only. Env (script mode):
    LEDGER_DB               ledger SQLite file (default /ledger/ledger.db)
    KINBOARD_API_URL        base URL (default http://kinboard-webapp:3000)
    KINBOARD_API_TOKEN      the integration token, or
    KINBOARD_API_TOKEN_FILE a file holding it (default /kinboard-api-token)
"""
import hashlib
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

KID_TO_PERSON = {
    1: "2a9574f0-db54-4712-b317-5b4cde428d61",  # Emma
    2: "4186a1b7-4248-4304-8b0a-cc916e10dba2",  # Matthew
}
PERSON_TO_KID = {v: k for k, v in KID_TO_PERSON.items()}


class SyncError(Exception):
    pass


def _now_iso():
    try:
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:
        from datetime import timezone

        tz = timezone.utc
    return datetime.now(tz).isoformat(timespec="seconds")


def _note_norm(note):
    return (note or "").strip()


def _idem_key(kind, entry_id, person_id, content):
    raw = "|".join([person_id, str(content[0]), content[1], content[2]])
    digest = hashlib.sha1(raw.encode()).hexdigest()[:20]
    return f"ledger-tx-{kind}-{entry_id}-{digest}"


class KinboardApi:
    def __init__(self, base_url, token):
        self.base = base_url.rstrip("/")
        self.token = token

    def _request(self, method, path, body=None, idem_key=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read() or b"{}")
            except Exception:
                payload = {}
            return e.code, payload

    def list_transactions(self):
        out, offset = [], 0
        while True:
            status, payload = self._request(
                "GET",
                "/api/integration/v1/pocket-money/transactions"
                f"?limit=500&offset={offset}",
            )
            if status != 200:
                raise SyncError(f"GET transactions failed ({status}): {payload}")
            out.extend(payload["transactions"])
            if not payload.get("has_more"):
                return out
            offset += len(payload["transactions"])

    def create(self, person_id, amount_cents, note, entry_date, idem_key):
        body = {
            "person_id": person_id,
            "amount": abs(amount_cents) / 100,
            "type": "deposit" if amount_cents >= 0 else "withdrawal",
            "entry_date": entry_date,
        }
        if note:
            body["note"] = note
        status, payload = self._request(
            "POST", "/api/integration/v1/pocket-money/transactions", body, idem_key
        )
        if status != 201:
            raise SyncError(f"POST transaction refused ({status}): {payload}")
        return payload["transaction"]

    def delete(self, tx_id):
        status, payload = self._request(
            "DELETE", f"/api/integration/v1/pocket-money/transactions/{tx_id}"
        )
        if status == 404:
            return False
        if status != 200:
            raise SyncError(f"DELETE transaction {tx_id} refused ({status}): {payload}")
        return True


def _ledger_content(entry):
    return (entry["amount_cents"], _note_norm(entry["note"]), entry["entry_date"])


def _tx_content(tx):
    return (int(round(tx["amount"] * 100)), _note_norm(tx["note"]), tx["entry_date"])


def reconcile(db_path, api_url, token, log=print):
    api = KinboardApi(api_url, token)
    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout = 30000")
        con.execute(
            """CREATE TABLE IF NOT EXISTS kinboard_pairs (
                   ledger_entry_id INTEGER PRIMARY KEY,
                   kinboard_tx_id TEXT NOT NULL UNIQUE,
                   amount_cents INTEGER NOT NULL,
                   note TEXT NOT NULL DEFAULT '',
                   entry_date TEXT NOT NULL)"""
        )
        entries = {
            r["id"]: dict(r)
            for r in con.execute(
                "SELECT id, kid_id, amount_cents, note, entry_date, auto "
                "FROM entries ORDER BY id"
            )
        }
        kids = dict(con.execute("SELECT id, name FROM kids"))
        for e in entries.values():
            if e["kid_id"] not in KID_TO_PERSON:
                raise SyncError(
                    f"ledger entry {e['id']} belongs to kid {e['kid_id']}, "
                    "who has no Kinboard account mapping"
                )
        txs = api.list_transactions()
        tx_by_id = {t["id"]: t for t in txs}
        pairs = {
            r["ledger_entry_id"]: dict(r)
            for r in con.execute(
                "SELECT ledger_entry_id, kinboard_tx_id, amount_cents, note, "
                "entry_date FROM kinboard_pairs"
            )
        }
        # Transactions paired when the run began: the pull step at the
        # end works from this run's (now stale) transaction list, so a
        # transaction this very run replaced or removed must never be
        # "discovered" there and pulled back in as a new entry.
        paired_at_start = {p["kinboard_tx_id"] for p in pairs.values()}
        counts = {
            "adopted": 0, "inserted": 0, "updated": 0, "deleted": 0,
            "pulled": 0, "pulled_new": 0, "pulled_deleted": 0,
            "conflicts": 0, "unchanged": 0,
        }

        def save_pair(eid, tx_id, content):
            con.execute(
                "INSERT OR REPLACE INTO kinboard_pairs VALUES (?, ?, ?, ?, ?)",
                (eid, tx_id, content[0], content[1], content[2]),
            )
            pairs[eid] = {
                "ledger_entry_id": eid, "kinboard_tx_id": tx_id,
                "amount_cents": content[0], "note": content[1],
                "entry_date": content[2],
            }

        def drop_pair(eid):
            con.execute(
                "DELETE FROM kinboard_pairs WHERE ledger_entry_id = ?", (eid,)
            )
            pairs.pop(eid, None)

        # -- adoption: pair unpaired ledger entries with the unpaired
        # board transactions they exactly match, in order.
        paired_tx = {p["kinboard_tx_id"] for p in pairs.values()}
        candidates = {}
        for tx in txs:
            if tx["id"] in paired_tx:
                continue
            key = (tx["person_id"],) + _tx_content(tx)
            candidates.setdefault(key, []).append(tx)
        for lst in candidates.values():
            lst.sort(key=lambda t: (t["created_at"], t["id"]))
        for eid in sorted(entries):
            if eid in pairs:
                continue
            e = entries[eid]
            key = (KID_TO_PERSON[e["kid_id"]],) + _ledger_content(e)
            lst = candidates.get(key)
            if lst:
                tx = lst.pop(0)
                save_pair(eid, tx["id"], _ledger_content(e))
                counts["adopted"] += 1

        # -- paired entries: push or pull the difference.
        for eid, pair in list(pairs.items()):
            snap = (pair["amount_cents"], pair["note"], pair["entry_date"])
            entry = entries.get(eid)
            tx = tx_by_id.get(pair["kinboard_tx_id"])
            if entry is None:
                # Deleted in the ledger: delete on the board.
                if tx is not None:
                    api.delete(tx["id"])
                drop_pair(eid)
                counts["deleted"] += 1
                continue
            lc = _ledger_content(entry)
            person = KID_TO_PERSON[entry["kid_id"]]
            if tx is None:
                if lc == snap:
                    # Gone on the board and untouched here: the board's
                    # deletion wins (Kinboard is the source of truth).
                    con.execute("DELETE FROM entries WHERE id = ?", (eid,))
                    entries.pop(eid, None)
                    drop_pair(eid)
                    counts["pulled_deleted"] += 1
                else:
                    # Our copy moved and the board's is gone -- an
                    # interrupted replace, most likely: book it afresh.
                    new = api.create(
                        person, entry["amount_cents"], entry["note"],
                        entry["entry_date"],
                        _idem_key("edit", eid, person, lc),
                    )
                    save_pair(eid, new["id"], lc)
                    counts["updated"] += 1
                continue
            kc = _tx_content(tx)
            if lc == snap and kc == snap:
                counts["unchanged"] += 1
            elif kc == snap:
                # Ledger-side edit: replace the board entry.
                api.delete(tx["id"])
                new = api.create(
                    person, entry["amount_cents"], entry["note"],
                    entry["entry_date"], _idem_key("edit", eid, person, lc),
                )
                save_pair(eid, new["id"], lc)
                counts["updated"] += 1
            elif lc == snap:
                # Board-side edit: record it here.
                con.execute(
                    "UPDATE entries SET amount_cents = ?, note = ?, "
                    "entry_date = ?, auto = ? WHERE id = ?",
                    (kc[0], tx["note"] or "", kc[2],
                     1 if tx["type"] == "allowance" else 0, eid),
                )
                entry.update(
                    amount_cents=kc[0], note=tx["note"] or "", entry_date=kc[2]
                )
                save_pair(eid, tx["id"], kc)
                counts["pulled"] += 1
            elif lc == kc:
                save_pair(eid, tx["id"], lc)
                counts["unchanged"] += 1
            else:
                # Both moved: Kinboard wins.
                con.execute(
                    "UPDATE entries SET amount_cents = ?, note = ?, "
                    "entry_date = ?, auto = ? WHERE id = ?",
                    (kc[0], tx["note"] or "", kc[2],
                     1 if tx["type"] == "allowance" else 0, eid),
                )
                entry.update(
                    amount_cents=kc[0], note=tx["note"] or "", entry_date=kc[2]
                )
                save_pair(eid, tx["id"], kc)
                counts["conflicts"] += 1
                counts["pulled"] += 1

        # -- ledger entries with no pair and no match: book them.
        for eid in sorted(entries):
            if eid in pairs:
                continue
            e = entries[eid]
            if e["amount_cents"] == 0:
                raise SyncError(
                    f"ledger entry {eid} is 0.00; the API books at least 0.01"
                )
            person = KID_TO_PERSON[e["kid_id"]]
            lc = _ledger_content(e)
            new = api.create(
                person, e["amount_cents"], e["note"], e["entry_date"],
                _idem_key("create", eid, person, lc),
            )
            save_pair(eid, new["id"], lc)
            counts["inserted"] += 1

        # -- board transactions nobody here knows: record them. (Ones
        # paired when the run began are skipped even if this run has
        # since unpaired them: they are our own replace/remove at work,
        # not new board entries.)
        paired_tx = {p["kinboard_tx_id"] for p in pairs.values()}
        for tx in sorted(txs, key=lambda t: (t["created_at"], t["id"])):
            if tx["id"] in paired_tx or tx["id"] in paired_at_start:
                continue
            kid = PERSON_TO_KID.get(tx["person_id"])
            if kid is None:
                log(f"sync (tx): skipping board transaction {tx['id']} "
                    f"for unmapped person {tx['person_id']}")
                continue
            cents, _, _ = _tx_content(tx)
            cur = con.execute(
                "INSERT INTO entries (kid_id, amount_cents, note, entry_date, "
                "auto, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (kid, cents, tx["note"] or "", tx["entry_date"],
                 1 if tx["type"] == "allowance" else 0, _now_iso()),
            )
            save_pair(cur.lastrowid, tx["id"], _tx_content(tx))
            counts["pulled_new"] += 1

        con.commit()
        sums = {}
        for (kid_id, total) in con.execute(
            "SELECT kid_id, SUM(amount_cents) FROM entries GROUP BY kid_id"
        ):
            sums[kid_id] = total or 0
        log(
            "sync ok (tx): "
            + " ".join(f"{k}={v}" for k, v in counts.items())
            + " "
            + " ".join(
                f"{kids[k]}=${sums.get(k, 0) / 100:.2f}"
                for k in sorted(KID_TO_PERSON)
            )
        )
        return counts
    finally:
        con.close()


def main():
    db_path = (
        os.environ.get("LEDGER_DB")
        or os.environ.get("DB_PATH")
        or "/ledger/ledger.db"
    )
    api_url = os.environ.get("KINBOARD_API_URL", "http://kinboard-webapp:3000")
    token = os.environ.get("KINBOARD_API_TOKEN")
    if not token:
        token_file = os.environ.get(
            "KINBOARD_API_TOKEN_FILE", "/kinboard-api-token"
        )
        with open(token_file) as f:
            token = f.read().strip()
    try:
        reconcile(db_path, api_url, token)
    except SyncError as e:
        print(f"sync FAILED (tx): {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
