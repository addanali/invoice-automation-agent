"""Process one invoice through extraction, validation, and duplicate checking."""

from pathlib import Path
import sqlite3

from app.database import (
    DuplicateInvoiceError,
    create_processing_record,
    get_all_invoices,
    initialize_database,
    save_invoice,
    submit_invoice_for_review,
)
from app.duplicate_detection import is_duplicate_invoice
from app.invoice_extraction import InvoiceExtractionError, extract_invoice_data
from app.invoice_validation import validate_invoice
from app.pdf_extraction import extract_pdf_text


def process_invoice(
    pdf_path: str | Path,
    existing_invoices: list[dict],
    *,
    layout: str | None = None,
) -> dict:
    """Process a PDF, using a known layout for date parsing when supplied."""
    result = {
        "invoice": None,
        "status": "failed",
        "errors": [],
        "warnings": [],
        "is_duplicate": None,
        "processing_error": None,
    }

    try:
        text = extract_pdf_text(pdf_path)
    except Exception:
        # PDF parser exceptions can contain details from the document.
        result["processing_error"] = "Could not extract text from the invoice PDF."
        return result

    try:
        invoice = extract_invoice_data(text, layout=layout)
    except InvoiceExtractionError:
        result["processing_error"] = "Could not extract structured invoice data."
        return result

    validation = validate_invoice(invoice)
    duplicate = is_duplicate_invoice(invoice, existing_invoices)
    if not validation["is_valid"]:
        status = "rejected"
    elif duplicate:
        status = "duplicate"
    else:
        status = "approved"

    result.update(
        invoice=invoice,
        status=status,
        errors=validation["errors"],
        warnings=validation["warnings"],
        is_duplicate=duplicate,
    )
    return result


def process_invoice_with_database(
    pdf_path: str | Path,
    db_path: str | Path,
    *,
    layout: str | None = None,
    upload_id: str | None = None,
    original_filename: str | None = None,
) -> dict:
    """Record the attempt, then process the invoice and save or queue it."""
    try:
        initialize_database(db_path)
        create_processing_record(db_path, upload_id=upload_id, original_filename=original_filename)
        existing_invoices = get_all_invoices(db_path)
    except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        return {
            "invoice": None,
            "status": "failed",
            "errors": [],
            "warnings": [],
            "is_duplicate": None,
            "processing_error": "Could not load the invoice database.",
            "database_id": None,
            "review_id": None,
        }

    result = process_invoice(pdf_path, existing_invoices, layout=layout)
    result.update(database_id=None, review_id=None)
    if (
        result["status"] == "rejected"
        and result["invoice"] is not None
        and result["errors"]
        and not result["is_duplicate"]
    ):
        try:
            result["review_id"] = submit_invoice_for_review(
                result["invoice"], result["errors"], result["warnings"], db_path
            )
            result["status"] = "pending_review"
        except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
            result.update(status="failed", processing_error="Could not submit the invoice for review.")
        return result

    if result["status"] != "approved":
        return result

    try:
        result["database_id"] = save_invoice(result["invoice"], db_path)
    except DuplicateInvoiceError:
        # Another process may have saved the invoice since we loaded the history.
        result.update(status="duplicate", is_duplicate=True)
    except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        result.update(status="failed", processing_error="Could not save the invoice to the database.")
    return result
