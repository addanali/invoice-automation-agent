"""Process one invoice through extraction, validation, and duplicate checking."""

import logging
from pathlib import Path
import sqlite3

from app.database import (
    DuplicateInvoiceError,
    create_processing_record,
    get_all_invoices,
    initialize_database,
    save_invoice,
    submit_invoice_for_review,
    update_processing_record,
)
from app.duplicate_detection import is_duplicate_invoice
from app.invoice_extraction import InvoiceExtractionError, extract_invoice_data
from app.invoice_validation import validate_invoice
from app.pdf_extraction import extract_pdf_text


_LOGGER = logging.getLogger(__name__)
_DATABASE_ERRORS = (sqlite3.Error, OSError, TypeError, ValueError, OverflowError)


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
    processing_id = None
    result = {}
    try:
        try:
            initialize_database(db_path)
            processing_id = create_processing_record(db_path, upload_id=upload_id, original_filename=original_filename)
            existing_invoices = get_all_invoices(db_path)
        except _DATABASE_ERRORS:
            result = {
                "invoice": None,
                "status": "failed",
                "errors": [],
                "warnings": [],
                "is_duplicate": None,
                "processing_error": "Could not load the invoice database.",
                "database_id": None,
                "review_id": None,
            }
            if processing_id is not None:
                _record_processing_outcome(processing_id, db_path, result)
            return result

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
                    result["invoice"], result["errors"], result["warnings"], db_path, processing_id=processing_id,
                )
            except (*_DATABASE_ERRORS, LookupError):
                result.update(status="failed", processing_error="Could not submit the invoice for review.")
            else:
                result["status"] = "pending_review"
                return result
        elif result["status"] == "approved":
            try:
                result["database_id"] = save_invoice(result["invoice"], db_path, processing_id=processing_id)
            except DuplicateInvoiceError:
                # Another process may have saved the invoice since we loaded the history.
                result.update(status="duplicate", is_duplicate=True)
            except (*_DATABASE_ERRORS, LookupError):
                result.update(status="failed", processing_error="Could not save the invoice to the database.")
            else:
                return result
    except Exception:
        if processing_id is not None:
            _record_processing_outcome(
                processing_id, db_path,
                {**result, "status": "failed", "processing_error": "Could not process the invoice."},
            )
        raise

    _record_processing_outcome(processing_id, db_path, result)
    return result


def _record_processing_outcome(processing_id: int, db_path: str | Path, result: dict) -> None:
    """Record an outcome without a committed invoice or review, on a best-effort basis."""
    invoice = result.get("invoice")
    vendor = invoice.get("vendor") if isinstance(invoice, dict) else None
    invoice_number = invoice.get("invoice_number") if isinstance(invoice, dict) else None
    try:
        update_processing_record(
            processing_id, result["status"], db_path,
            vendor=vendor if isinstance(vendor, str) else None,
            invoice_number=invoice_number if isinstance(invoice_number, str) else None,
            validation_errors=result.get("errors"), processing_error=result.get("processing_error"),
        )
    except Exception:
        _LOGGER.warning("Could not update processing history for record %s.", processing_id)
