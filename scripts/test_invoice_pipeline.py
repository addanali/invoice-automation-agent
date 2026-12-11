"""Run the live invoice pipeline with python -m scripts.test_invoice_pipeline."""

import json
from pathlib import Path
import sys

from app.invoice_extraction import InvoiceExtractionError, extract_invoice_data
from app.pdf_extraction import extract_pdf_text


INVOICE_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "synthetic" / "pdfs" / "invoice_0001.pdf"
)


def main() -> int:
    try:
        text = extract_pdf_text(INVOICE_PATH)
    except Exception:
        # PDF parser errors can include details from the document.
        print(f"Could not extract PDF text from {INVOICE_PATH.name}.", file=sys.stderr)
        return 1

    try:
        invoice = extract_invoice_data(text, layout="classic")
    except InvoiceExtractionError as error:
        print(f"Invoice extraction failed. {error}", file=sys.stderr)
        return 1

    print(json.dumps(invoice, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
