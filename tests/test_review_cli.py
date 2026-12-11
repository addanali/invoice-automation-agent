from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.database import (
    get_all_invoices,
    get_pending_reviews,
    initialize_database,
    reject_review,
    save_invoice,
    submit_invoice_for_review,
)
from app.review_cli import run_review_cli


class ReviewCliTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "invoices.db"
        initialize_database(self.db_path)
        self.invoice = {
            "vendor": "Example Supplies",
            "invoice_number": "INV-0001",
            "date": "03/05/2025",
            "date_iso": "2025-03-05",
            "total": 33.5,
            "currency": "USD",
        }

    def _submit_review(self, invoice=None):
        return submit_invoice_for_review(
            self.invoice if invoice is None else invoice,
            ["Subtotal plus tax does not match total."],
            ["Check payment terms."],
            self.db_path,
        )

    def _run_cli(self, *inputs, db_path=None):
        output = StringIO()
        with patch("builtins.input", side_effect=inputs), redirect_stdout(output):
            run_review_cli(self.db_path if db_path is None else db_path)
        return output.getvalue()

    def test_displays_pending_invoice_and_validation_messages(self):
        review_id = self._submit_review()
        output = self._run_cli("1", "4")

        for text in (
            f"Review ID: {review_id}", "Vendor: Example Supplies", "Invoice number: INV-0001",
            "Date: 2025-03-05", "Total: 33.5", "Currency: USD", "Validation errors:",
            "Subtotal plus tax does not match total.", "Warnings:", "Check payment terms.",
        ):
            with self.subTest(text=text):
                self.assertIn(text, output)
        self.assertEqual(get_pending_reviews(self.db_path)[0]["invoice"], self.invoice)

    def test_display_falls_back_to_printed_date_and_preserves_zero_total(self):
        self._submit_review({**self.invoice, "date_iso": None, "total": 0})
        output = self._run_cli("1", "4")
        self.assertIn("Date: 03/05/2025", output)
        self.assertIn("Total: 0", output)

    def test_displays_empty_review_queue(self):
        self.assertIn("No pending reviews.", self._run_cli("1", "4"))

    def test_approves_review_and_displays_invoice_database_id(self):
        review_id = self._submit_review()
        output = self._run_cli("2", str(review_id), "4")

        self.assertIn(f"Review {review_id} approved. Invoice database ID: 1.", output)
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(get_pending_reviews(self.db_path), [])

    def test_rejects_review_and_displays_confirmation(self):
        review_id = self._submit_review()
        output = self._run_cli("3", str(review_id), "4")

        self.assertIn(f"Review {review_id} rejected.", output)
        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.assertEqual(get_all_invoices(self.db_path), [])

    def test_handles_invalid_review_ids(self):
        output = self._run_cli("2", "abc", "3", "0", "2", str(2**63), "4")
        self.assertEqual(output.count("Invalid review ID."), 3)

    def test_handles_missing_and_already_decided_reviews(self):
        review_id = self._submit_review()
        reject_review(review_id, self.db_path)
        output = self._run_cli("2", str(review_id), "3", "999", "4")

        self.assertIn(f"Review {review_id} was not found or has already been decided.", output)
        self.assertIn("Review 999 was not found or has already been decided.", output)
        self.assertEqual(get_all_invoices(self.db_path), [])

    def test_duplicate_approval_leaves_review_pending(self):
        save_invoice(self.invoice, self.db_path)
        review_id = self._submit_review({**self.invoice, "vendor": " example supplies "})
        output = self._run_cli("2", str(review_id), "4")

        self.assertIn("This invoice is already saved. The review is still pending.", output)
        self.assertEqual(get_pending_reviews(self.db_path)[0]["review_id"], review_id)
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

    def test_exits_menu_cleanly(self):
        output = self._run_cli("4")
        self.assertIn("1. View pending invoices", output)
        self.assertIn("2. Approve an invoice", output)
        self.assertIn("3. Reject an invoice", output)
        self.assertIn("4. Exit", output)
        self.assertIn("Exiting review menu.", output)

    def test_uses_supplied_database_path_for_display_and_decisions(self):
        self._submit_review()
        other_path = self.db_path.with_name("other.db")
        initialize_database(other_path)
        other_invoice = {**self.invoice, "vendor": "Other Vendor"}
        other_id = submit_invoice_for_review(other_invoice, [], [], other_path)

        output = self._run_cli("1", "2", str(other_id), "4", db_path=other_path)

        self.assertIn("Vendor: Other Vendor", output)
        self.assertNotIn("Vendor: Example Supplies", output)
        self.assertEqual(get_all_invoices(other_path), [other_invoice])
        self.assertEqual(get_all_invoices(self.db_path), [])
        self.assertEqual(len(get_pending_reviews(self.db_path)), 1)
