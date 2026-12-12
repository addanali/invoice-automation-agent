from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from app.database import (
    DuplicateInvoiceError,
    ReviewNotPendingError,
    approve_review,
    get_all_invoices,
    get_dashboard_metrics,
    get_pending_reviews,
    initialize_database,
    reject_review,
    save_invoice,
    submit_invoice_for_review,
)


class InvoiceDatabaseTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "invoices.db"
        self.invoice = {
            "vendor": "O'Brien Supplies",
            "invoice_number": "INV-0001",
            "date": "03/05/2025",
            "date_iso": "2025-03-05",
            "currency": "USD",
            "line_items": [
                {"description": "Paper", "quantity": 2, "unit_price": 15, "line_total": 30},
            ],
            "subtotal": 30,
            "tax": 3,
            "total": 33,
            "notes": None,
        }

    def test_initialization_creates_database_and_is_safe_to_repeat(self):
        self.assertFalse(self.db_path.exists())
        initialize_database(self.db_path)
        self.assertTrue(self.db_path.is_file())
        save_invoice(self.invoice, self.db_path)

        initialize_database(self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

    def test_empty_database_returns_empty_list(self):
        initialize_database(self.db_path)
        self.assertEqual(get_all_invoices(self.db_path), [])

    def test_dashboard_metrics_are_zero_for_empty_database(self):
        initialize_database(self.db_path)
        self.assertEqual(get_dashboard_metrics(self.db_path), {
            "total_saved_invoices": 0,
            "pending_reviews": 0,
            "approved_reviews": 0,
            "rejected_reviews": 0,
            "total_reviews": 0,
        })

    def test_dashboard_metrics_count_saved_invoices_and_all_review_statuses(self):
        initialize_database(self.db_path)
        save_invoice(self.invoice, self.db_path)
        with self.assertRaises(DuplicateInvoiceError):
            save_invoice(self.invoice, self.db_path)
        another_invoice = {**self.invoice, "invoice_number": "INV-0002"}
        approved = submit_invoice_for_review(another_invoice, [], [], self.db_path)
        rejected = submit_invoice_for_review(self.invoice, [], [], self.db_path)
        submit_invoice_for_review(self.invoice, [], [], self.db_path)
        approve_review(approved, self.db_path)
        reject_review(rejected, self.db_path)

        self.assertEqual(get_dashboard_metrics(self.db_path), {
            "total_saved_invoices": 2,
            "pending_reviews": 1,
            "approved_reviews": 1,
            "rejected_reviews": 1,
            "total_reviews": 3,
        })

    def test_dashboard_metrics_update_as_reviews_are_decided(self):
        initialize_database(self.db_path)
        approved = submit_invoice_for_review(self.invoice, [], [], self.db_path)
        rejected = submit_invoice_for_review(self.invoice, [], [], self.db_path)
        expected = {
            "total_saved_invoices": 0, "pending_reviews": 2, "approved_reviews": 0,
            "rejected_reviews": 0, "total_reviews": 2,
        }
        self.assertEqual(get_dashboard_metrics(self.db_path), expected)

        approve_review(approved, self.db_path)
        expected.update(total_saved_invoices=1, pending_reviews=1, approved_reviews=1)
        self.assertEqual(get_dashboard_metrics(self.db_path), expected)

        reject_review(rejected, self.db_path)
        expected.update(pending_reviews=0, rejected_reviews=1)
        self.assertEqual(get_dashboard_metrics(self.db_path), expected)

    def _review_history(self, review_id):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute("""
                SELECT invoice_json, errors_json, warnings_json, status, created_at, decided_at
                FROM review_queue WHERE id = ?
            """, (review_id,)).fetchone()

    def test_submits_and_retrieves_pending_reviews(self):
        initialize_database(self.db_path)
        self.assertEqual(get_pending_reviews(self.db_path), [])
        review_id = submit_invoice_for_review(self.invoice, ["Wrong total"], ["Check tax"], self.db_path)
        second_id = submit_invoice_for_review({}, ["Missing fields"], [], self.db_path)
        initialize_database(self.db_path)

        first, second = get_pending_reviews(self.db_path)
        self.assertEqual(first, {
            "review_id": review_id,
            "invoice": self.invoice,
            "errors": ["Wrong total"],
            "warnings": ["Check tax"],
            "status": "pending",
            "created_at": first["created_at"],
            "decided_at": None,
        })
        self.assertIsInstance(datetime.fromisoformat(first["created_at"]), datetime)
        self.assertEqual(second["review_id"], second_id)
        self.assertEqual(second["invoice"], {})
        self.assertEqual(get_all_invoices(self.db_path), [])

    def test_approves_review_and_preserves_history(self):
        initialize_database(self.db_path)
        review_id = submit_invoice_for_review(self.invoice, ["Check amount"], [], self.db_path)
        before = self._review_history(review_id)

        invoice_id = approve_review(review_id, self.db_path)

        with closing(sqlite3.connect(self.db_path)) as connection:
            saved = connection.execute("SELECT invoice_json FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
        self.assertEqual(json.loads(saved[0]), self.invoice)
        self.assertEqual(get_pending_reviews(self.db_path), [])
        after = self._review_history(review_id)
        self.assertEqual(after[:3], before[:3])
        self.assertEqual(after[3], "approved")
        self.assertEqual(after[4], before[4])
        self.assertGreaterEqual(datetime.fromisoformat(after[5]), datetime.fromisoformat(after[4]))

    def test_rejects_review_and_preserves_history_without_saving(self):
        initialize_database(self.db_path)
        review_id = submit_invoice_for_review(self.invoice, ["Missing information"], ["Check vendor"], self.db_path)
        before = self._review_history(review_id)

        reject_review(review_id, self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [])
        self.assertEqual(get_pending_reviews(self.db_path), [])
        after = self._review_history(review_id)
        self.assertEqual(after[:3], before[:3])
        self.assertEqual(after[3], "rejected")
        self.assertEqual(after[4], before[4])
        self.assertGreaterEqual(datetime.fromisoformat(after[5]), datetime.fromisoformat(after[4]))

    def test_duplicate_or_invalid_invoice_approval_leaves_review_pending(self):
        initialize_database(self.db_path)
        save_invoice(self.invoice, self.db_path)
        duplicate = {**self.invoice, "vendor": " o'BRIEN supplies ", "invoice_number": " inv-0001 "}
        for invoice, error in ((duplicate, DuplicateInvoiceError), ({}, ValueError)):
            with self.subTest(invoice=invoice):
                review_id = submit_invoice_for_review(invoice, [], [], self.db_path)
                before = self._review_history(review_id)
                with self.assertRaises(error):
                    approve_review(review_id, self.db_path)
                self.assertEqual(self._review_history(review_id), before)
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(len(get_pending_reviews(self.db_path)), 2)

    def test_invalid_review_ids_and_repeated_decisions(self):
        initialize_database(self.db_path)
        for decide in (approve_review, reject_review):
            for bad_id in (None, True, "1", 0, -1, 2**63):
                with self.subTest(decision=decide.__name__, review_id=bad_id):
                    with self.assertRaises(ValueError):
                        decide(bad_id, self.db_path)
            with self.assertRaises(ReviewNotPendingError):
                decide(100, self.db_path)

        for decide in (approve_review, reject_review):
            review_id = submit_invoice_for_review(self.invoice, [], [], self.db_path)
            decide(review_id, self.db_path)
            before = self._review_history(review_id)
            for repeat in (approve_review, reject_review):
                with self.subTest(decision=decide.__name__, repeated=repeat.__name__):
                    with self.assertRaises(ReviewNotPendingError):
                        repeat(review_id, self.db_path)
                self.assertEqual(self._review_history(review_id), before)
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

    def test_rolls_back_invoice_insert_when_status_update_fails(self):
        initialize_database(self.db_path)
        review_id = submit_invoice_for_review(self.invoice, [], [], self.db_path)
        before = self._review_history(review_id)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER block_approval BEFORE UPDATE ON review_queue
                WHEN NEW.status = 'approved'
                BEGIN SELECT RAISE(ABORT, 'Forced status update failure'); END
            """)

        with self.assertRaises(sqlite3.IntegrityError):
            approve_review(review_id, self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [])
        self.assertEqual(self._review_history(review_id), before)

    def test_saves_distinct_ids_and_restores_complete_invoices(self):
        initialize_database(self.db_path)
        second = {**self.invoice, "invoice_number": "INV-0002"}
        third = {**self.invoice, "vendor": "Other Supplies"}

        ids = [save_invoice(invoice, self.db_path) for invoice in (self.invoice, second, third)]

        self.assertTrue(all(isinstance(record_id, int) and record_id > 0 for record_id in ids))
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice, second, third])

    def test_rejects_exact_and_normalized_duplicates(self):
        initialize_database(self.db_path)
        save_invoice(self.invoice, self.db_path)
        normalized_match = {
            **self.invoice, "vendor": "  o'BRIEN SUPPLIES ", "invoice_number": "\tinv-0001 ",
        }

        for candidate in (self.invoice, normalized_match):
            with self.subTest(invoice=candidate):
                with self.assertRaises(DuplicateInvoiceError):
                    save_invoice(candidate, self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

    def test_rejects_missing_empty_and_non_string_identifiers(self):
        initialize_database(self.db_path)
        for field in ("vendor", "invoice_number"):
            missing = self.invoice.copy()
            del missing[field]
            with self.subTest(field=field, value="missing"):
                with self.assertRaisesRegex(ValueError, field):
                    save_invoice(missing, self.db_path)

            for value in (None, "", " \t", 123, True):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, field):
                        save_invoice({**self.invoice, field: value}, self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [])
