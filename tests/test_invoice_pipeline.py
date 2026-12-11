from pathlib import Path
import unittest
from unittest.mock import patch

from app import invoice_pipeline as pipeline
from app.invoice_extraction import InvoiceAPIError


class ProcessInvoiceTest(unittest.TestCase):
    def setUp(self):
        self.path = Path("invoice_0001.pdf")
        self.invoice = {
            "vendor": "Example Supplies",
            "invoice_number": "INV-0001",
            "date_iso": "2025-03-05",
            "currency": "USD",
            "line_items": [{"quantity": 2, "unit_price": 15, "line_total": 30}],
            "subtotal": 30,
            "tax": 3,
            "total": 33,
        }
        pdf_patch = patch.object(pipeline, "extract_pdf_text", return_value="Sample invoice text")
        invoice_patch = patch.object(pipeline, "extract_invoice_data", return_value=self.invoice)
        self.extract_pdf_text = pdf_patch.start()
        self.extract_invoice_data = invoice_patch.start()
        self.addCleanup(pdf_patch.stop)
        self.addCleanup(invoice_patch.stop)

    def test_approves_valid_unique_invoice(self):
        result = pipeline.process_invoice(self.path, [], layout="classic")

        self.assertEqual(result, {
            "invoice": self.invoice,
            "status": "approved",
            "errors": [],
            "warnings": [],
            "is_duplicate": False,
            "processing_error": None,
        })
        self.extract_pdf_text.assert_called_once_with(self.path)
        self.extract_invoice_data.assert_called_once_with("Sample invoice text", layout="classic")

    def test_rejects_invalid_invoice_even_if_duplicate(self):
        self.invoice["total"] = 99
        result = pipeline.process_invoice(self.path, [self.invoice.copy()])

        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["invoice"], self.invoice)
        self.assertEqual(result["errors"], ["Subtotal plus tax does not match total."])
        self.assertTrue(result["is_duplicate"])
        self.assertIsNone(result["processing_error"])

    def test_flags_valid_duplicate(self):
        existing = [{"vendor": " example supplies ", "invoice_number": "inv-0001"}]
        result = pipeline.process_invoice(self.path, existing)

        self.assertEqual(result["status"], "duplicate")
        self.assertEqual(result["invoice"], self.invoice)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["is_duplicate"])

    def test_preserves_validation_warnings(self):
        validation = {"is_valid": True, "errors": [], "warnings": ["Review payment terms."]}
        with patch.object(pipeline, "validate_invoice", return_value=validation):
            result = pipeline.process_invoice(self.path, [])

        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["warnings"], ["Review payment terms."])

    def test_handles_pdf_failure_without_calling_gemini(self):
        self.extract_pdf_text.side_effect = ValueError("Private PDF details")
        result = pipeline.process_invoice(self.path, [])

        self.assertEqual(result, {
            "invoice": None,
            "status": "failed",
            "errors": [],
            "warnings": [],
            "is_duplicate": None,
            "processing_error": "Could not extract text from the invoice PDF.",
        })
        self.extract_invoice_data.assert_not_called()

    def test_handles_invoice_extraction_failure_without_exposing_details(self):
        self.extract_invoice_data.side_effect = InvoiceAPIError("Private API details")
        result = pipeline.process_invoice(self.path, [])

        self.assertEqual(result, {
            "invoice": None,
            "status": "failed",
            "errors": [],
            "warnings": [],
            "is_duplicate": None,
            "processing_error": "Could not extract structured invoice data.",
        })
