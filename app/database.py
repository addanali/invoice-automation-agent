"""Store complete extracted invoices in SQLite."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3


class DuplicateInvoiceError(Exception):
    """An invoice with the same vendor and invoice number already exists."""


def initialize_database(db_path: str | Path) -> None:
    """Create the invoice table if needed."""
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


def _normalize_identifier(invoice: dict, field: str) -> str:
    value = invoice.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string.")
    return value.strip().casefold()


def save_invoice(invoice: dict, db_path: str | Path) -> int:
    """Insert an invoice into an initialized database and return its record ID."""
    if not isinstance(invoice, dict):
        raise ValueError("Invoice must be a dictionary.")
    vendor = _normalize_identifier(invoice, "vendor")
    number = _normalize_identifier(invoice, "invoice_number")
    invoice_json = json.dumps(invoice, allow_nan=False)

    with closing(sqlite3.connect(db_path)) as connection, connection:
        cursor = connection.execute("""
            INSERT INTO invoices (normalized_vendor, normalized_invoice_number, invoice_json)
            VALUES (?, ?, ?)
            ON CONFLICT (normalized_vendor, normalized_invoice_number) DO NOTHING
        """, (vendor, number, invoice_json))
        if cursor.rowcount == 0:
            raise DuplicateInvoiceError("An invoice with this vendor and invoice number already exists.")
        return cursor.lastrowid


def get_all_invoices(db_path: str | Path) -> list[dict]:
    """Return the saved invoice dictionaries in insertion order."""
    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute("SELECT invoice_json FROM invoices ORDER BY id").fetchall()
    return [json.loads(row[0]) for row in rows]
