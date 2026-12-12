"""Store invoices, human reviews, uploads, and processing history in SQLite."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3


_PROCESSING_OUTCOMES = ("approved", "pending_review", "rejected", "duplicate", "failed")


class DuplicateInvoiceError(Exception):
    """An invoice with the same vendor and invoice number already exists."""


class ReviewNotPendingError(LookupError):
    """The review does not exist or already has a decision."""


def initialize_database(db_path: str | Path) -> None:
    """Create the database tables if needed."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("BEGIN")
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
        connection.execute("""
            CREATE TABLE IF NOT EXISTS uploads (
                upload_id TEXT PRIMARY KEY NOT NULL,
                original_filename TEXT NOT NULL,
                uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS invoice_processing_history (
                processing_id INTEGER PRIMARY KEY,
                upload_id TEXT REFERENCES uploads (upload_id),
                original_filename TEXT,
                vendor TEXT,
                invoice_number TEXT,
                status TEXT NOT NULL DEFAULT 'processing'
                    CHECK (status IN ('processing', 'approved', 'pending_review', 'rejected', 'duplicate', 'failed')),
                validation_errors_json TEXT NOT NULL DEFAULT '[]',
                processing_error TEXT,
                started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                completed_at TEXT,
                database_id INTEGER REFERENCES invoices (id),
                review_id INTEGER REFERENCES review_queue (id)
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


def save_invoice(invoice: dict, db_path: str | Path, *, processing_id: int | None = None) -> int:
    """Insert an invoice and optionally record its approval in the same transaction."""
    values = _invoice_values(invoice)
    with closing(sqlite3.connect(db_path)) as connection, connection:
        if processing_id is not None:
            _begin_processing_transaction(connection)
        database_id = _insert_invoice(connection, values)
        if processing_id is not None:
            history_values = _processing_outcome_values(
                processing_id, "approved", vendor=invoice["vendor"], invoice_number=invoice["invoice_number"],
                database_id=database_id,
            )
            _update_processing_record(connection, history_values, require_processing=True)
    return database_id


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


def get_processing_analytics(db_path: str | Path) -> dict[str, int | float | None]:
    """Calculate attempt counts and percentage rates from one SQLite snapshot."""
    with closing(sqlite3.connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        analytics = connection.execute("""
            WITH attempts AS (
                SELECT history.status, history.review_id, history.database_id, review.status AS review_status,
                       history.completed_at IS NOT NULL AND history.status <> 'processing' AS completed
                FROM invoice_processing_history AS history
                LEFT JOIN review_queue AS review ON review.id = history.review_id
            ), counts AS (
                SELECT COUNT(*) AS total_attempts,
                       COUNT(CASE WHEN completed THEN 1 END) AS completed_attempts,
                       COUNT(CASE WHEN completed AND status IN ('approved', 'rejected', 'duplicate', 'failed')
                                  THEN 1 END) AS resolved_attempts,
                       COUNT(CASE WHEN completed AND status = 'approved' AND database_id IS NOT NULL
                                  THEN 1 END) AS approved_attempts,
                       COUNT(CASE WHEN completed AND status = 'approved' AND database_id IS NOT NULL
                                  AND review_id IS NULL THEN 1 END) AS automatically_approved,
                       COUNT(CASE WHEN completed AND status = 'approved' AND database_id IS NOT NULL
                                  AND review_id IS NOT NULL THEN 1 END) AS human_approved,
                       COUNT(CASE WHEN completed AND status = 'pending_review' AND review_status = 'pending'
                                  THEN 1 END) AS tracked_pending_reviews,
                       COUNT(CASE WHEN completed AND status = 'failed' THEN 1 END) AS failed_attempts,
                       COUNT(CASE WHEN completed AND status = 'duplicate' THEN 1 END) AS duplicate_attempts,
                       COUNT(CASE WHEN completed AND status = 'rejected' THEN 1 END) AS rejected_attempts,
                       COUNT(CASE WHEN completed AND review_id IS NOT NULL THEN 1 END) AS human_review_attempts
                FROM attempts
            )
            SELECT counts.*,
                   100.0 * human_review_attempts / NULLIF(completed_attempts, 0) AS human_review_rate,
                   100.0 * approved_attempts / NULLIF(resolved_attempts, 0) AS approval_rate
            FROM counts
        """).fetchone()
    return dict(analytics)


def _insert_review(connection: sqlite3.Connection, values: tuple[str, str, str]) -> int:
    cursor = connection.execute("""
        INSERT INTO review_queue (invoice_json, errors_json, warnings_json)
        VALUES (?, ?, ?)
    """, values)
    return cursor.lastrowid


def submit_invoice_for_review(
    invoice: dict, errors: list[str], warnings: list[str], db_path: str | Path,
    *, processing_id: int | None = None,
) -> int:
    """Store a pending review and optionally link it to its processing attempt."""
    if not isinstance(invoice, dict):
        raise ValueError("Invoice must be a dictionary.")
    for name, messages in (("errors", errors), ("warnings", warnings)):
        if not isinstance(messages, list) or not all(isinstance(message, str) for message in messages):
            raise ValueError(f"{name} must be a list of strings.")

    values = (json.dumps(invoice, allow_nan=False), json.dumps(errors), json.dumps(warnings))
    with closing(sqlite3.connect(db_path)) as connection, connection:
        if processing_id is not None:
            _begin_processing_transaction(connection)
        review_id = _insert_review(connection, values)
        if processing_id is not None:
            vendor = invoice.get("vendor")
            invoice_number = invoice.get("invoice_number")
            history_values = _processing_outcome_values(
                processing_id, "pending_review",
                vendor=vendor if isinstance(vendor, str) else None,
                invoice_number=invoice_number if isinstance(invoice_number, str) else None,
                validation_errors=errors, review_id=review_id,
            )
            _update_processing_record(connection, history_values, require_processing=True)
    return review_id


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


def _set_review_processing_decision(
    connection: sqlite3.Connection, review_id: int, status: str, *, database_id: int | None = None
) -> None:
    rows = connection.execute("""
        SELECT processing_id FROM invoice_processing_history WHERE review_id = ? LIMIT 2
    """, (review_id,)).fetchall()
    if not rows:
        return
    if len(rows) > 1:
        raise sqlite3.IntegrityError("Multiple processing records are linked to this review.")

    cursor = connection.execute("""
        UPDATE invoice_processing_history
        SET status = ?, database_id = COALESCE(?, database_id)
        WHERE processing_id = ?
    """, (status, database_id, rows[0][0]))
    if cursor.rowcount != 1:
        raise sqlite3.IntegrityError("Could not update the processing record for this review.")


def approve_review(review_id: int, db_path: str | Path) -> int:
    """Save a pending invoice and record approval in the same transaction."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        # Lock out competing writers before reading the pending review.
        _begin_processing_transaction(connection)
        invoice = json.loads(_get_pending_invoice_json(connection, review_id))
        invoice_id = _insert_invoice(connection, _invoice_values(invoice))
        _set_review_decision(connection, review_id, "approved")
        _set_review_processing_decision(connection, review_id, "approved", database_id=invoice_id)
        return invoice_id


def reject_review(review_id: int, db_path: str | Path) -> None:
    """Record rejection while preserving the original review data."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        _begin_processing_transaction(connection)
        _get_pending_invoice_json(connection, review_id)
        _set_review_decision(connection, review_id, "rejected")
        _set_review_processing_decision(connection, review_id, "rejected")


def save_upload_metadata(upload_id: str, original_filename: str, db_path: str | Path) -> None:
    """Store the original filename for a new upload in an initialized database."""
    if not isinstance(upload_id, str) or not upload_id.strip():
        raise ValueError("upload_id must be a non-empty string.")
    if not isinstance(original_filename, str) or not original_filename.strip():
        raise ValueError("original_filename must be a non-empty string.")

    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("""
            INSERT INTO uploads (upload_id, original_filename) VALUES (?, ?)
        """, (upload_id, original_filename))


def _begin_processing_transaction(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("BEGIN IMMEDIATE")


def create_processing_record(
    db_path: str | Path, *, upload_id: str | None = None, original_filename: str | None = None
) -> int:
    """Start an attempt and return its ID, using the stored filename for a linked upload."""
    if upload_id is not None and (not isinstance(upload_id, str) or not upload_id.strip()):
        raise ValueError("upload_id must be a non-empty string or None.")
    if original_filename is not None and not isinstance(original_filename, str):
        raise ValueError("original_filename must be a string or None.")

    with closing(sqlite3.connect(db_path)) as connection, connection:
        _begin_processing_transaction(connection)
        cursor = connection.execute("""
            INSERT INTO invoice_processing_history (upload_id, original_filename)
            VALUES (?, COALESCE((SELECT original_filename FROM uploads WHERE upload_id = ?), ?))
        """, (upload_id, upload_id, original_filename))
        return cursor.lastrowid


def _processing_outcome_values(
    processing_id: int,
    status: str,
    *,
    vendor: str | None = None,
    invoice_number: str | None = None,
    validation_errors: list[str] | None = None,
    processing_error: str | None = None,
    database_id: int | None = None,
    review_id: int | None = None,
) -> dict[str, str | int | None]:
    if not isinstance(status, str) or status not in _PROCESSING_OUTCOMES:
        raise ValueError(f"status must be one of: {', '.join(_PROCESSING_OUTCOMES)}.")
    if type(processing_id) is not int or not 1 <= processing_id <= 2**63 - 1:
        raise ValueError("processing_id must be a positive SQLite integer.")
    for name, value in (("database_id", database_id), ("review_id", review_id)):
        if value is not None and (type(value) is not int or not 1 <= value <= 2**63 - 1):
            raise ValueError(f"{name} must be a positive SQLite integer.")
    for name, value in (
        ("vendor", vendor), ("invoice_number", invoice_number), ("processing_error", processing_error),
    ):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string or None.")
    if validation_errors is None:
        validation_errors = []
    if not isinstance(validation_errors, list) or not all(isinstance(error, str) for error in validation_errors):
        raise ValueError("validation_errors must be a list of strings or None.")

    return {
        "processing_id": processing_id,
        "status": status,
        "vendor": vendor,
        "invoice_number": invoice_number,
        "validation_errors_json": json.dumps(validation_errors, allow_nan=False),
        "processing_error": processing_error,
        "database_id": database_id,
        "review_id": review_id,
    }


def _update_processing_record(
    connection: sqlite3.Connection, values: dict[str, str | int | None], *, require_processing: bool = False
) -> None:
    if values["review_id"] is not None:
        existing = connection.execute("""
            SELECT 1 FROM invoice_processing_history
            WHERE review_id = :review_id AND processing_id <> :processing_id
            LIMIT 1
        """, values).fetchone()
        if existing is not None:
            raise sqlite3.IntegrityError("This review is already linked to another processing record.")

    cursor = connection.execute("""
        UPDATE invoice_processing_history
        SET status = :status, vendor = :vendor, invoice_number = :invoice_number,
            validation_errors_json = :validation_errors_json, processing_error = :processing_error,
            completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP),
            database_id = :database_id, review_id = :review_id
        WHERE processing_id = :processing_id AND (:require_processing = 0 OR status = 'processing')
    """, {**values, "require_processing": require_processing})
    if cursor.rowcount != 1:
        if require_processing:
            raise LookupError("No processing record in 'processing' status exists for this ID.")
        raise LookupError("No processing record exists for this ID.")


def update_processing_record(
    processing_id: int,
    status: str,
    db_path: str | Path,
    *,
    vendor: str | None = None,
    invoice_number: str | None = None,
    validation_errors: list[str] | None = None,
    processing_error: str | None = None,
    database_id: int | None = None,
    review_id: int | None = None,
) -> None:
    """Replace all outcome fields and set the UTC completion time on the first update.

    Omitted outcome fields are cleared. The attempt's source and start time are retained.
    """
    values = _processing_outcome_values(
        processing_id, status, vendor=vendor, invoice_number=invoice_number, validation_errors=validation_errors,
        processing_error=processing_error, database_id=database_id, review_id=review_id,
    )
    with closing(sqlite3.connect(db_path)) as connection, connection:
        _begin_processing_transaction(connection)
        _update_processing_record(connection, values)


def get_processing_history(db_path: str | Path) -> list[dict]:
    """Return attempts newest first with validation errors decoded as lists."""
    with closing(sqlite3.connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("""
            SELECT processing_id, upload_id, original_filename, vendor, invoice_number, status,
                   validation_errors_json, processing_error, started_at, completed_at, database_id, review_id
            FROM invoice_processing_history
            ORDER BY started_at DESC, processing_id DESC
        """).fetchall()

    history = []
    for row in rows:
        record = dict(row)
        record["validation_errors"] = json.loads(record.pop("validation_errors_json"))
        history.append(record)
    return history
