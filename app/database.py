"""Store complete extracted invoices and human review decisions in SQLite."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3


class DuplicateInvoiceError(Exception):
    """An invoice with the same vendor and invoice number already exists."""


class ReviewNotPendingError(LookupError):
    """The review does not exist or already has a decision."""


def initialize_database(db_path: str | Path) -> None:
    """Create the invoice and review tables if needed."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS invoices (
                id INTEGER PRIMARY KEY,
                normalized_vendor TEXT NOT NULL,
                normalized_invoice_number TEXT NOT NULL,
                invoice_json TEXT NOT NULL,
                UNIQUE (normalized_vendor, normalized_invoice_number)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS review_queue (
                id INTEGER PRIMARY KEY,
                invoice_json TEXT NOT NULL,
                errors_json TEXT NOT NULL,
                warnings_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                decided_at TEXT
            )
        """)


def _normalize_identifier(invoice: dict, field: str) -> str:
    value = invoice.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string.")
    return value.strip().casefold()


def _invoice_values(invoice: dict) -> tuple[str, str, str]:
    if not isinstance(invoice, dict):
        raise ValueError("Invoice must be a dictionary.")
    vendor = _normalize_identifier(invoice, "vendor")
    number = _normalize_identifier(invoice, "invoice_number")
    return vendor, number, json.dumps(invoice, allow_nan=False)


def _insert_invoice(connection: sqlite3.Connection, values: tuple[str, str, str]) -> int:
    cursor = connection.execute("""
        INSERT INTO invoices (normalized_vendor, normalized_invoice_number, invoice_json)
        VALUES (?, ?, ?)
        ON CONFLICT (normalized_vendor, normalized_invoice_number) DO NOTHING
    """, values)
    if cursor.rowcount == 0:
        raise DuplicateInvoiceError("An invoice with this vendor and invoice number already exists.")
    return cursor.lastrowid


def save_invoice(invoice: dict, db_path: str | Path) -> int:
    """Insert an invoice into an initialized database and return its record ID."""
    values = _invoice_values(invoice)
    with closing(sqlite3.connect(db_path)) as connection, connection:
        return _insert_invoice(connection, values)


def get_all_invoices(db_path: str | Path) -> list[dict]:
    """Return the saved invoice dictionaries in insertion order."""
    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute("SELECT invoice_json FROM invoices ORDER BY id").fetchall()
    return [json.loads(row[0]) for row in rows]


def get_approved_invoice_summaries(db_path: str | Path) -> list[dict]:
    """Return saved invoice IDs and the fields shown in the dashboard."""
    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute("SELECT id, invoice_json FROM invoices ORDER BY id").fetchall()

    summaries = []
    for database_id, invoice_json in rows:
        invoice = json.loads(invoice_json)
        summaries.append({
            "database_id": database_id,
            "vendor": invoice.get("vendor"),
            "invoice_number": invoice.get("invoice_number"),
            "date": invoice.get("date_iso") or invoice.get("date"),
            "total": invoice.get("total"),
            "currency": invoice.get("currency"),
        })
    return summaries


def get_dashboard_metrics(db_path: str | Path) -> dict[str, int]:
    """Count saved invoices and reviews in an initialized database."""
    with closing(sqlite3.connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        counts = connection.execute("""
            SELECT
                (SELECT COUNT(*) FROM invoices) AS total_saved_invoices,
                COUNT(CASE WHEN status = ? THEN 1 END) AS pending_reviews,
                COUNT(CASE WHEN status = ? THEN 1 END) AS approved_reviews,
                COUNT(CASE WHEN status = ? THEN 1 END) AS rejected_reviews,
                COUNT(*) AS total_reviews
            FROM review_queue
        """, ("pending", "approved", "rejected")).fetchone()
    return dict(counts)


def submit_invoice_for_review(
    invoice: dict, errors: list[str], warnings: list[str], db_path: str | Path
) -> int:
    """Store a pending review in an initialized database and return its ID."""
    if not isinstance(invoice, dict):
        raise ValueError("Invoice must be a dictionary.")
    for name, messages in (("errors", errors), ("warnings", warnings)):
        if not isinstance(messages, list) or not all(isinstance(message, str) for message in messages):
            raise ValueError(f"{name} must be a list of strings.")

    values = (json.dumps(invoice, allow_nan=False), json.dumps(errors), json.dumps(warnings))
    with closing(sqlite3.connect(db_path)) as connection, connection:
        cursor = connection.execute("""
            INSERT INTO review_queue (invoice_json, errors_json, warnings_json)
            VALUES (?, ?, ?)
        """, values)
        return cursor.lastrowid


def get_pending_reviews(db_path: str | Path) -> list[dict]:
    """Return the pending review records in submission order."""
    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute("""
            SELECT id, invoice_json, errors_json, warnings_json, status, created_at, decided_at
            FROM review_queue WHERE status = ? ORDER BY id
        """, ("pending",)).fetchall()

    return [
        {
            "review_id": review_id,
            "invoice": json.loads(invoice),
            "errors": json.loads(errors),
            "warnings": json.loads(warnings),
            "status": status,
            "created_at": created_at,
            "decided_at": decided_at,
        }
        for review_id, invoice, errors, warnings, status, created_at, decided_at in rows
    ]


def _get_pending_invoice_json(connection: sqlite3.Connection, review_id: int) -> str:
    if type(review_id) is not int or not 1 <= review_id <= 2**63 - 1:
        raise ValueError("Review ID must be a positive SQLite integer.")
    row = connection.execute("""
        SELECT invoice_json FROM review_queue WHERE id = ? AND status = ?
    """, (review_id, "pending")).fetchone()
    if row is None:
        raise ReviewNotPendingError("No pending review exists for this ID.")
    return row[0]


def _set_review_decision(connection: sqlite3.Connection, review_id: int, status: str) -> None:
    cursor = connection.execute("""
        UPDATE review_queue SET status = ?, decided_at = CURRENT_TIMESTAMP
        WHERE id = ? AND status = ?
    """, (status, review_id, "pending"))
    if cursor.rowcount != 1:
        raise ReviewNotPendingError("No pending review exists for this ID.")


def approve_review(review_id: int, db_path: str | Path) -> int:
    """Save a pending invoice and record approval in the same transaction."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        # Lock out competing writers before reading the pending review.
        connection.execute("BEGIN IMMEDIATE")
        invoice = json.loads(_get_pending_invoice_json(connection, review_id))
        invoice_id = _insert_invoice(connection, _invoice_values(invoice))
        _set_review_decision(connection, review_id, "approved")
        return invoice_id


def reject_review(review_id: int, db_path: str | Path) -> None:
    """Record rejection while preserving the original review data."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        _get_pending_invoice_json(connection, review_id)
        _set_review_decision(connection, review_id, "rejected")
