"""Process one invoice through extraction, validation, and duplicate checking."""

from pathlib import Path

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
