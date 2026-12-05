import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

SEED_PAYOUTS = [
    {
        "id": "INV-8841",
        "vendor_name": "Northstar Logistics",
        "amount_cents": 1850000,
        "amount_display": "$18,500.00",
        "expected_pin": "4821",
        "expected_bank_last4": "7392",
        "due_date": "2026-12-10",
        "po_reference": "PO-4491",
        "line_item": "Q4 West Coast refrigerated freight settlement",
    },
    {
        "id": "INV-8842",
        "vendor_name": "Harborline Freight",
        "amount_cents": 925000,
        "amount_display": "$9,250.00",
        "expected_pin": "6104",
        "expected_bank_last4": "3018",
        "due_date": "2026-12-12",
        "po_reference": "PO-4510",
        "line_item": "Port container customs clearance and drayage",
    },
    {
        "id": "INV-8843",
        "vendor_name": "Peak Medical Supply",
        "amount_cents": 2400000,
        "amount_display": "$24,000.00",
        "expected_pin": "9530",
        "expected_bank_last4": "8415",
        "due_date": "2026-12-15",
        "po_reference": "PO-4528",
        "line_item": "Sterile surgical packaging and cold-chain supply",
    },
]


def utc_now_iso() -> str:
    """Return current UTC timestamp in compact ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@contextmanager
def get_connection(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open a short-lived SQLite connection with row dictionary access."""
    conn = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        yield conn
        conn.commit()
    finally:
        conn.close()


def _row_to_payout(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["pin_ok"] = bool(data["pin_ok"])
    data["bank_ok"] = bool(data["bank_ok"])
    return data


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Ensure context columns exist when upgrading an existing SQLite file."""
    existing = {row[1] for row in conn.execute("PRAGMA table_info(payouts)").fetchall()}
    migrations = {
        "due_date": "TEXT NOT NULL DEFAULT ''",
        "po_reference": "TEXT NOT NULL DEFAULT ''",
        "line_item": "TEXT NOT NULL DEFAULT ''",
    }
    for col, col_def in migrations.items():
        if col not in existing:
            conn.execute(f"ALTER TABLE payouts ADD COLUMN {col} {col_def}")


def init_db(db_path: str) -> None:
    """Create tables if needed and seed default pending payouts when empty."""
    with get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payouts (
                id TEXT PRIMARY KEY,
                vendor_name TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                amount_display TEXT NOT NULL,
                expected_pin TEXT NOT NULL,
                expected_bank_last4 TEXT NOT NULL,
                due_date TEXT NOT NULL DEFAULT '',
                po_reference TEXT NOT NULL DEFAULT '',
                line_item TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                pin_attempts INTEGER NOT NULL DEFAULT 0,
                pin_ok INTEGER NOT NULL DEFAULT 0,
                bank_ok INTEGER NOT NULL DEFAULT 0,
                decision_reason TEXT,
                call_sid TEXT,
                caller_phone TEXT,
                receipt_code TEXT,
                receipt_hash TEXT,
                sms_status TEXT,
                sms_body TEXT,
                decided_at_utc TEXT,
                updated_at_utc TEXT NOT NULL
            )
            """
        )
        _ensure_columns(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS call_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payout_id TEXT NOT NULL,
                call_sid TEXT,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                meta_json TEXT,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        count = conn.execute("SELECT COUNT(*) FROM payouts").fetchone()[0]
        if count == 0:
            _seed_rows(conn)
        else:
            # Backfill invoice context fields if migrating from an older DB
            for item in SEED_PAYOUTS:
                conn.execute(
                    """
                    UPDATE payouts
                    SET due_date = CASE WHEN due_date = '' THEN ? ELSE due_date END,
                        po_reference = CASE WHEN po_reference = '' THEN ? ELSE po_reference END,
                        line_item = CASE WHEN line_item = '' THEN ? ELSE line_item END
                    WHERE id = ?
                    """,
                    (item["due_date"], item["po_reference"], item["line_item"], item["id"]),
                )


def _seed_rows(conn: sqlite3.Connection) -> None:
    now = utc_now_iso()
    for item in SEED_PAYOUTS:
        conn.execute(
            """
            INSERT INTO payouts (
                id, vendor_name, amount_cents, amount_display,
                expected_pin, expected_bank_last4, due_date, po_reference, line_item,
                status, pin_attempts, pin_ok, bank_ok, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0, 0, 0, ?)
            """,
            (
                item["id"],
                item["vendor_name"],
                item["amount_cents"],
                item["amount_display"],
                item["expected_pin"],
                item["expected_bank_last4"],
                item["due_date"],
                item["po_reference"],
                item["line_item"],
                now,
            ),
        )


def reset_demo_db(db_path: str) -> list[dict[str, Any]]:
    """Reset all payouts to PENDING and clear call event logs."""
    init_db(db_path)
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM call_events")
        conn.execute("DELETE FROM payouts")
        _seed_rows(conn)
    return list_payouts(db_path)


def list_payouts(db_path: str) -> list[dict[str, Any]]:
    """Return all payout records ordered by invoice ID."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM payouts ORDER BY id ASC").fetchall()
    return [_row_to_payout(r) for r in rows if r is not None]


def get_payout(db_path: str, payout_id: str) -> dict[str, Any] | None:
    """Return a single payout by ID, or None if not found."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone()
    return _row_to_payout(row)


def get_top_pending_payout(db_path: str) -> dict[str, Any] | None:
    """Return an active call payout if present, otherwise the first PENDING payout."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM payouts
            WHERE status IN ('CALLING', 'COLLECTING_PIN', 'VERIFYING_BANK', 'PENDING')
            ORDER BY CASE status
                WHEN 'CALLING' THEN 0
                WHEN 'COLLECTING_PIN' THEN 0
                WHEN 'VERIFYING_BANK' THEN 0
                ELSE 1
            END, id ASC
            LIMIT 1
            """
        ).fetchone()
    return _row_to_payout(row)


def update_payout(db_path: str, payout_id: str, **fields: Any) -> dict[str, Any] | None:
    """Update explicit columns on a payout and return the updated record."""
    if not fields:
        return get_payout(db_path, payout_id)

    normalized: dict[str, Any] = {}
    for key, value in fields.items():
        if isinstance(value, bool):
            normalized[key] = 1 if value else 0
        else:
            normalized[key] = value
    normalized["updated_at_utc"] = utc_now_iso()

    assignments = ", ".join(f"{col} = ?" for col in normalized)
    values = list(normalized.values()) + [payout_id]

    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE payouts SET {assignments} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone()
    return _row_to_payout(row)


def log_call_event(
    db_path: str,
    payout_id: str,
    event_type: str,
    message: str,
    call_sid: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append an event row to the call_events audit log."""
    created_at = utc_now_iso()
    meta_json = json.dumps(meta) if meta is not None else None
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO call_events (payout_id, call_sid, event_type, message, meta_json, created_at_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (payout_id, call_sid, event_type, message, meta_json, created_at),
        )
        event_id = cursor.lastrowid
    return {
        "id": event_id,
        "payout_id": payout_id,
        "call_sid": call_sid,
        "event_type": event_type,
        "message": message,
        "meta": meta or {},
        "created_at_utc": created_at,
    }


def list_call_events(db_path: str, payout_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    """Return recent call events, optionally filtered by payout_id."""
    with get_connection(db_path) as conn:
        if payout_id:
            rows = conn.execute(
                "SELECT * FROM call_events WHERE payout_id = ? ORDER BY id DESC LIMIT ?",
                (payout_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM call_events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    results = []
    for row in reversed(rows):
        item = dict(row)
        item["meta"] = json.loads(item["meta_json"]) if item["meta_json"] else {}
        item.pop("meta_json", None)
        results.append(item)
    return results
