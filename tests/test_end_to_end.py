from contextlib import closing, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import invoice_pipeline
from app.database import get_all_invoices, get_pending_reviews
from app.review_cli import run_review_cli


class InvoiceWorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "invoices.db"

        synthetic = Path(__file__).resolve().parents[1] / "data" / "synthetic"
        self.pdf_path = synthetic / "pdfs" / "invoice_0001.pdf"
        labels = json.loads((synthetic / "labels.json").read_text(encoding="utf-8"))
        fixture = labels[self.pdf_path.name]
        self.layout = fixture["layout"]
        self.invoice = {
            field: fixture[field]
            for field in (
                "vendor", "invoice_number", "date", "date_iso", "currency", "line_items",
                "subtotal", "tax", "total",
            )
        }

    def _process_invoice(self, invoice):
        # Replace only the Gemini extraction step. The pipeline still reads the real PDF.
        with patch.object(invoice_pipeline, "extract_invoice_data", return_value=deepcopy(invoice)) as extract:
            result = invoice_pipeline.process_invoice_with_database(
                self.pdf_path, self.db_path, layout=self.layout
            )

        extract.assert_called_once()
        text = extract.call_args.args[0]
        self.assertIn("Davis and Sons", text)
        self.assertIn("INV-0001", text)
        self.assertEqual(extract.call_args.kwargs, {"layout": self.layout})
        return result

    def test_invalid_invoice_is_queued_then_approved_through_review_cli(self):
        invoice = {**self.invoice, "total": 5000.00}
        result = self._process_invoice(invoice)

        self.assertEqual(result["status"], "pending_review")
        self.assertEqual(result["errors"], ["Subtotal plus tax does not match total."])
        self.assertIsNone(result["database_id"])
        review_id = result["review_id"]
        self.assertIsInstance(review_id, int)
        self.assertGreater(review_id, 0)
        review, = get_pending_reviews(self.db_path)
        self.assertEqual(review["review_id"], review_id)
        self.assertEqual(review["status"], "pending")
        self.assertEqual(review["invoice"], invoice)
        self.assertEqual(review["errors"], result["errors"])
        self.assertEqual(review["warnings"], result["warnings"])
        self.assertEqual(get_all_invoices(self.db_path), [])

        output = StringIO()
        with patch("builtins.input", side_effect=["2", str(review_id), "4"]), redirect_stdout(output):
            run_review_cli(self.db_path)

        self.assertIn(f"Review {review_id} approved.", output.getvalue())
        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.assertEqual(get_all_invoices(self.db_path), [invoice])
        with closing(sqlite3.connect(self.db_path)) as connection:
            status, decided_at = connection.execute(
                "SELECT status, decided_at FROM review_queue WHERE id = ?", (review_id,)
            ).fetchone()
        self.assertEqual(status, "approved")
        self.assertIsNotNone(decided_at)

    def test_valid_unique_invoice_is_automatically_approved_and_saved(self):
        result = self._process_invoice(self.invoice)

        self.assertEqual(result["status"], "approved")
        self.assertIsInstance(result["database_id"], int)
        self.assertGreater(result["database_id"], 0)
        self.assertIsNone(result["review_id"])
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(get_pending_reviews(self.db_path), [])

    def test_second_processing_of_same_invoice_creates_no_invoice_or_review(self):
        first = self._process_invoice(self.invoice)
        second = self._process_invoice(self.invoice)

        self.assertEqual(first["status"], "approved")
        self.assertEqual(second["status"], "duplicate")
        self.assertTrue(second["is_duplicate"])
        self.assertIsNone(second["database_id"])
        self.assertIsNone(second["review_id"])
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(get_pending_reviews(self.db_path), [])
