from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from app.database import (
    DuplicateInvoiceError,
    ReviewNotPendingError,
    _insert_invoice,
    _invoice_values,
    approve_review,
    create_processing_record,
    get_all_invoices,
    get_dashboard_metrics,
    get_pending_reviews,
    get_processing_analytics,
    get_processing_history,
    initialize_database,
    reject_review,
    save_invoice,
    save_upload_metadata,
    submit_invoice_for_review,
    update_processing_record,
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

    def test_failed_initialization_rolls_back_tables_created_before_the_failure(self):
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("CREATE TABLE existing (value TEXT)")
            connection.execute("CREATE INDEX review_queue ON existing (value)")
            connection.execute("INSERT INTO existing VALUES (?)", ("preserved",))

        with self.assertRaisesRegex(sqlite3.OperationalError, "review_queue"):
            initialize_database(self.db_path)

        with closing(sqlite3.connect(self.db_path)) as connection:
            names = connection.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
            self.assertEqual(names, [("existing",), ("review_queue",)])
            self.assertEqual(connection.execute("SELECT value FROM existing").fetchall(), [("preserved",)])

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

    def _submit_linked_review(self, upload_id="upload-1"):
        save_upload_metadata(upload_id, "original.pdf", self.db_path)
        processing_id = create_processing_record(self.db_path, upload_id=upload_id)
        review_id = submit_invoice_for_review(self.invoice, ["Check total"], [], self.db_path, processing_id=processing_id)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                UPDATE invoice_processing_history
                SET started_at = '2025-01-01 00:00:00', completed_at = '2025-01-02 00:00:00',
                    processing_error = 'Original processing note.'
                WHERE processing_id = ?
            """, (processing_id,))
        return review_id

    def test_linked_review_decisions_preserve_processing_details(self):
        initialize_database(self.db_path)
        approval_id = self._submit_linked_review()
        rejection_id = self._submit_linked_review("upload-2")
        before_rejection, before_approval = get_processing_history(self.db_path)

        database_id = approve_review(approval_id, self.db_path)

        approved = {**before_approval, "status": "approved", "database_id": database_id}
        self.assertEqual(get_processing_history(self.db_path), [before_rejection, approved])
        self.assertEqual(self._review_history(approval_id)[3], "approved")
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

        self.assertIsNone(reject_review(rejection_id, self.db_path))

        self.assertEqual(get_processing_history(self.db_path), [{**before_rejection, "status": "rejected"}, approved])
        self.assertEqual(self._review_history(rejection_id)[3], "rejected")
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        reviews = [self._review_history(review_id) for review_id in (approval_id, rejection_id)]
        history = get_processing_history(self.db_path)
        for review_id in (approval_id, rejection_id):
            for decide in (approve_review, reject_review):
                with self.subTest(review_id=review_id, decide=decide.__name__), self.assertRaises(ReviewNotPendingError):
                    decide(review_id, self.db_path)
        self.assertEqual([self._review_history(review_id) for review_id in (approval_id, rejection_id)], reviews)
        self.assertEqual(get_processing_history(self.db_path), history)
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

    def test_history_update_failure_rolls_back_both_review_decisions(self):
        initialize_database(self.db_path)
        review_id = self._submit_linked_review()
        before_review = self._review_history(review_id)
        before_history = get_processing_history(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER block_history_decision AFTER UPDATE ON invoice_processing_history
                BEGIN SELECT RAISE(ABORT, 'Forced history decision failure'); END
            """)

        for decide in (approve_review, reject_review):
            with self.subTest(decide=decide.__name__):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "Forced history decision failure"):
                    decide(review_id, self.db_path)
                self.assertEqual(get_all_invoices(self.db_path), [])
                self.assertEqual(self._review_history(review_id), before_review)
                self.assertEqual(get_processing_history(self.db_path), before_history)

    def test_duplicate_approval_preserves_pending_review_and_processing_history(self):
        initialize_database(self.db_path)
        save_invoice(self.invoice, self.db_path)
        review_id = self._submit_linked_review()
        before_review = self._review_history(review_id)
        before_history = get_processing_history(self.db_path)

        with self.assertRaises(DuplicateInvoiceError):
            approve_review(review_id, self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(self._review_history(review_id), before_review)
        self.assertEqual(get_processing_history(self.db_path), before_history)

    def test_failed_commit_rolls_back_both_review_decisions(self):
        initialize_database(self.db_path)
        review_id = self._submit_linked_review()
        before_review = self._review_history(review_id)
        before_history = get_processing_history(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                CREATE TABLE deferred_review_reference (
                    upload_id TEXT REFERENCES uploads (upload_id) DEFERRABLE INITIALLY DEFERRED
                )
            """)
            connection.execute("""
                CREATE TRIGGER add_deferred_review_reference AFTER UPDATE ON invoice_processing_history
                BEGIN INSERT INTO deferred_review_reference VALUES ('missing'); END
            """)

        for decide in (approve_review, reject_review):
            with self.subTest(decide=decide.__name__):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY constraint failed"):
                    decide(review_id, self.db_path)
                self.assertEqual(get_all_invoices(self.db_path), [])
                self.assertEqual(self._review_history(review_id), before_review)
                self.assertEqual(get_processing_history(self.db_path), before_history)

    def test_review_decisions_leave_unlinked_processing_history_untouched(self):
        initialize_database(self.db_path)
        create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)
        approval_id = submit_invoice_for_review(self.invoice, [], [], self.db_path)
        rejection_id = submit_invoice_for_review(self.invoice, [], [], self.db_path)

        self.assertEqual(approve_review(approval_id, self.db_path), 1)
        self.assertIsNone(reject_review(rejection_id, self.db_path))

        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(get_processing_history(self.db_path), before)

    def test_ambiguous_review_link_rolls_back_without_updating_history(self):
        initialize_database(self.db_path)
        review_id = self._submit_linked_review()
        extra_id = create_processing_record(self.db_path)
        # Simulate an ambiguous link persisted before link validation was added.
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                UPDATE invoice_processing_history
                SET review_id = ?, status = 'pending_review', completed_at = CURRENT_TIMESTAMP
                WHERE processing_id = ?
            """, (review_id, extra_id))
        before_review = self._review_history(review_id)
        before_history = get_processing_history(self.db_path)

        for decide in (approve_review, reject_review):
            with self.subTest(decide=decide.__name__):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "Multiple processing records"):
                    decide(review_id, self.db_path)
                self.assertEqual(get_all_invoices(self.db_path), [])
                self.assertEqual(self._review_history(review_id), before_review)
                self.assertEqual(get_processing_history(self.db_path), before_history)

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

    def test_concurrent_normalized_duplicate_insert_loses_after_first_commit(self):
        initialize_database(self.db_path)
        duplicate = {**self.invoice, "vendor": " o'BRIEN supplies ", "invoice_number": " inv-0001 "}
        loser_entered_insert = Event()

        def mark_insert(statement):
            if "INSERT INTO invoices" in statement:
                loser_entered_insert.set()

        def insert_duplicate():
            with closing(sqlite3.connect(self.db_path)) as loser, loser:
                loser.execute("BEGIN")
                loser.set_trace_callback(mark_insert)
                return _insert_invoice(loser, _invoice_values(duplicate))

        with ThreadPoolExecutor(max_workers=1) as executor:
            with closing(sqlite3.connect(self.db_path)) as winner, winner:
                winner.execute("BEGIN IMMEDIATE")
                _insert_invoice(winner, _invoice_values(self.invoice))
                losing_insert = executor.submit(insert_duplicate)
                self.assertTrue(loser_entered_insert.wait(timeout=5), "Losing connection did not reach the INSERT")

            with self.assertRaises(DuplicateInvoiceError):
                losing_insert.result(timeout=5)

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


class ProcessingHistoryDatabaseTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "invoices.db"
        initialize_database(self.db_path)

    def test_analytics_keep_rates_undefined_without_completed_attempts(self):
        empty = get_processing_analytics(self.db_path)
        self.assertEqual(empty, {
            "total_attempts": 0, "completed_attempts": 0, "resolved_attempts": 0, "approved_attempts": 0,
            "automatically_approved": 0, "human_approved": 0, "tracked_pending_reviews": 0,
            "failed_attempts": 0, "duplicate_attempts": 0, "rejected_attempts": 0, "human_review_attempts": 0,
            "human_review_rate": None, "approval_rate": None,
        })

        create_processing_record(self.db_path)

        self.assertEqual(get_processing_analytics(self.db_path), {**empty, "total_attempts": 1})

    def test_analytics_distinguish_pending_reviews_from_resolved_rejections(self):
        processing_id = create_processing_record(self.db_path)
        review_id = submit_invoice_for_review({}, ["Missing fields"], [], self.db_path, processing_id=processing_id)

        pending = get_processing_analytics(self.db_path)
        self.assertEqual(pending["completed_attempts"], 1)
        self.assertEqual(pending["tracked_pending_reviews"], 1)
        self.assertEqual(pending["resolved_attempts"], 0)
        self.assertEqual(pending["human_review_attempts"], 1)
        self.assertEqual(pending["human_review_rate"], 100.0)
        self.assertIsNone(pending["approval_rate"])

        reject_review(review_id, self.db_path)

        self.assertEqual(get_processing_analytics(self.db_path), {
            **pending, "tracked_pending_reviews": 0, "resolved_attempts": 1,
            "rejected_attempts": 1, "approval_rate": 0.0,
        })

    def test_analytics_report_a_real_zero_review_rate_for_completed_attempts(self):
        processing_id = create_processing_record(self.db_path)
        update_processing_record(processing_id, "failed", self.db_path)

        analytics = get_processing_analytics(self.db_path)

        self.assertEqual(analytics["completed_attempts"], 1)
        self.assertEqual(analytics["resolved_attempts"], 1)
        self.assertEqual(analytics["human_review_attempts"], 0)
        self.assertEqual(analytics["human_review_rate"], 0.0)
        self.assertEqual(analytics["approval_rate"], 0.0)

    def test_analytics_count_tracked_attempts_and_distinguish_approval_paths(self):
        save_upload_metadata("upload-1", "invoice.pdf", self.db_path)
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        automatic_id = create_processing_record(self.db_path, upload_id="upload-1")
        save_invoice(invoice, self.db_path, processing_id=automatic_id)
        duplicate_id = create_processing_record(self.db_path, upload_id="upload-1")
        update_processing_record(duplicate_id, "duplicate", self.db_path)

        for number, decide in (("INV-2", approve_review), ("INV-3", reject_review), ("INV-4", None)):
            processing_id = create_processing_record(self.db_path)
            review_id = submit_invoice_for_review(
                {**invoice, "invoice_number": number}, ["Check tax"], [], self.db_path, processing_id=processing_id,
            )
            if decide is not None:
                decide(review_id, self.db_path)
        for status in ("failed", "rejected"):
            update_processing_record(create_processing_record(self.db_path), status, self.db_path)
        create_processing_record(self.db_path)

        submit_invoice_for_review(invoice, [], [], self.db_path)
        legacy_review = submit_invoice_for_review({**invoice, "invoice_number": "INV-5"}, [], [], self.db_path)
        approve_review(legacy_review, self.db_path)

        self.assertEqual(get_processing_analytics(self.db_path), {
            "total_attempts": 8, "completed_attempts": 7, "resolved_attempts": 6, "approved_attempts": 2,
            "automatically_approved": 1, "human_approved": 1, "tracked_pending_reviews": 1,
            "failed_attempts": 1, "duplicate_attempts": 1, "rejected_attempts": 2, "human_review_attempts": 3,
            "human_review_rate": 300 / 7, "approval_rate": 200 / 6,
        })
        self.assertEqual(get_dashboard_metrics(self.db_path)["pending_reviews"], 2)
        self.assertEqual(get_dashboard_metrics(self.db_path)["total_saved_invoices"], 3)

    def assert_utc_timestamp(self, timestamp, earliest):
        parsed = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(parsed, earliest)
        self.assertLessEqual(parsed, datetime.now(timezone.utc))

    def test_initialization_is_additive_and_preserves_data_when_repeated(self):
        self.assertEqual(get_processing_history(self.db_path), [])
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("DROP TABLE invoice_processing_history")
            connection.execute("DROP TABLE uploads")
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        save_invoice(invoice, self.db_path)
        review_id = submit_invoice_for_review(invoice, ["Check tax"], [], self.db_path)

        initialize_database(self.db_path)
        save_upload_metadata("upload-1", "original.pdf", self.db_path)
        processing_id = create_processing_record(self.db_path, upload_id="upload-1")
        initialize_database(self.db_path)

        self.assertEqual(get_all_invoices(self.db_path), [invoice])
        self.assertEqual(get_pending_reviews(self.db_path)[0]["review_id"], review_id)
        self.assertEqual(get_processing_history(self.db_path)[0]["processing_id"], processing_id)

    def test_saves_upload_metadata_with_utc_time_and_preserves_original_on_duplicate(self):
        earliest = datetime.now(timezone.utc).replace(microsecond=0)
        filename = "Supplier's invoice.pdf"
        save_upload_metadata("upload-1", filename, self.db_path)
        save_upload_metadata("upload-2", filename, self.db_path)
        with self.assertRaises(sqlite3.IntegrityError):
            save_upload_metadata("upload-1", "different.pdf", self.db_path)

        with closing(sqlite3.connect(self.db_path)) as connection:
            rows = connection.execute("""
                SELECT upload_id, original_filename, uploaded_at FROM uploads ORDER BY upload_id
            """).fetchall()
        self.assertEqual([(row[0], row[1]) for row in rows], [("upload-1", filename), ("upload-2", filename)])
        for _, _, uploaded_at in rows:
            self.assert_utc_timestamp(uploaded_at, earliest)

    def test_creates_distinct_attempts_for_same_upload_and_uses_saved_filename(self):
        earliest = datetime.now(timezone.utc).replace(microsecond=0)
        save_upload_metadata("upload-1", "original.pdf", self.db_path)
        first = create_processing_record(self.db_path, upload_id="upload-1")
        second = create_processing_record(self.db_path, upload_id="upload-1", original_filename="fallback.pdf")

        history = get_processing_history(self.db_path)
        self.assertGreater(second, first)
        self.assertEqual([row["processing_id"] for row in history], [second, first])
        for processing_id, row in zip((second, first), history):
            self.assert_utc_timestamp(row["started_at"], earliest)
            self.assertEqual(row, {
                "processing_id": processing_id,
                "upload_id": "upload-1",
                "original_filename": "original.pdf",
                "vendor": None,
                "invoice_number": None,
                "status": "processing",
                "validation_errors": [],
                "processing_error": None,
                "started_at": row["started_at"],
                "completed_at": None,
                "database_id": None,
                "review_id": None,
            })

    def test_orders_by_start_time_then_id_and_allows_legacy_uploads(self):
        older_id = create_processing_record(self.db_path, original_filename="legacy.pdf")
        newer_id = create_processing_record(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.executemany("""
                UPDATE invoice_processing_history SET started_at = ? WHERE processing_id = ?
            """, [("2025-01-02 00:00:00", older_id), ("2025-01-01 00:00:00", newer_id)])

        first, second = get_processing_history(self.db_path)
        self.assertEqual((first["processing_id"], second["processing_id"]), (older_id, newer_id))
        self.assertEqual(first["original_filename"], "legacy.pdf")
        self.assertIsNone(first["upload_id"])
        self.assertIsNone(second["original_filename"])

        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("UPDATE invoice_processing_history SET started_at = '2025-01-02 00:00:00'")
        self.assertEqual([row["processing_id"] for row in get_processing_history(self.db_path)], [newer_id, older_id])

    def test_records_outcomes_with_json_errors_and_optional_references(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        database_id = save_invoice(invoice, self.db_path)
        review_id = submit_invoice_for_review(invoice, [], [], self.db_path)
        errors = ['Check "total"', "Tax amount €20\nexpected"]
        cases = {
            "approved": {**invoice, "database_id": database_id},
            "pending_review": {**invoice, "review_id": review_id, "validation_errors": errors},
            "rejected": {"validation_errors": errors},
            "duplicate": invoice,
            "failed": {"processing_error": "Could not extract structured invoice data."},
        }
        for status, fields in cases.items():
            with self.subTest(status=status):
                processing_id = create_processing_record(self.db_path, original_filename="invoice.pdf")
                started = get_processing_history(self.db_path)[0]
                earliest = datetime.now(timezone.utc).replace(microsecond=0)
                update_processing_record(processing_id, status, self.db_path, **fields)

                completed = get_processing_history(self.db_path)[0]
                self.assert_utc_timestamp(completed["completed_at"], earliest)
                self.assertGreaterEqual(completed["completed_at"], started["started_at"])
                self.assertEqual(completed, {
                    **started, "status": status, "completed_at": completed["completed_at"], **fields,
                })

        with closing(sqlite3.connect(self.db_path)) as connection:
            stored = connection.execute("""
                SELECT validation_errors_json FROM invoice_processing_history WHERE status = 'pending_review'
            """).fetchone()[0]
        self.assertEqual(json.loads(stored), errors)

    def test_invoice_insert_commits_with_approved_history(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        processing_id = create_processing_record(self.db_path)

        database_id = save_invoice(invoice, self.db_path, processing_id=processing_id)

        self.assertEqual(get_all_invoices(self.db_path), [invoice])
        record, = get_processing_history(self.db_path)
        self.assertEqual(record["processing_id"], processing_id)
        self.assertEqual(record["status"], "approved")
        self.assertEqual(record["database_id"], database_id)
        self.assertIsNone(record["review_id"])
        self.assertEqual(record["vendor"], invoice["vendor"])
        self.assertEqual(record["invoice_number"], invoice["invoice_number"])
        self.assertIsNotNone(record["completed_at"])

    def test_review_insert_commits_with_pending_history(self):
        invoice = {"vendor": False, "invoice_number": "INV-1"}
        errors = ["Vendor must be a non-empty string."]
        warnings = ["Check the source document."]
        processing_id = create_processing_record(self.db_path)

        review_id = submit_invoice_for_review(invoice, errors, warnings, self.db_path, processing_id=processing_id)

        review, = get_pending_reviews(self.db_path)
        self.assertEqual(review["review_id"], review_id)
        self.assertEqual(review["invoice"], invoice)
        self.assertEqual(review["errors"], errors)
        self.assertEqual(review["warnings"], warnings)
        record, = get_processing_history(self.db_path)
        self.assertEqual(record["processing_id"], processing_id)
        self.assertEqual(record["status"], "pending_review")
        self.assertEqual(record["review_id"], review_id)
        self.assertIsNone(record["database_id"])
        self.assertIsNone(record["vendor"])
        self.assertEqual(record["invoice_number"], invoice["invoice_number"])
        self.assertEqual(record["validation_errors"], errors)
        self.assertIsNotNone(record["completed_at"])

    def test_finalized_attempt_cannot_be_reused_for_another_invoice_or_review(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        approval_id = create_processing_record(self.db_path)
        save_invoice(invoice, self.db_path, processing_id=approval_id)
        review_attempt_id = create_processing_record(self.db_path)
        submit_invoice_for_review(invoice, ["Check tax"], [], self.db_path, processing_id=review_attempt_id)
        before_history = get_processing_history(self.db_path)
        before_reviews = get_pending_reviews(self.db_path)
        next_invoice = {**invoice, "invoice_number": "INV-2"}

        for processing_id in (approval_id, review_attempt_id):
            with self.subTest(processing_id=processing_id):
                with self.assertRaisesRegex(LookupError, "'processing' status"):
                    save_invoice(next_invoice, self.db_path, processing_id=processing_id)
                with self.assertRaisesRegex(LookupError, "'processing' status"):
                    submit_invoice_for_review(next_invoice, [], [], self.db_path, processing_id=processing_id)
                self.assertEqual(get_all_invoices(self.db_path), [invoice])
                self.assertEqual(get_pending_reviews(self.db_path), before_reviews)
                self.assertEqual(get_processing_history(self.db_path), before_history)

    def test_review_cannot_be_linked_to_a_second_processing_attempt(self):
        original_id = create_processing_record(self.db_path)
        review_id = submit_invoice_for_review({}, ["Missing fields"], [], self.db_path, processing_id=original_id)
        other_id = create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)

        with self.assertRaisesRegex(sqlite3.IntegrityError, "already linked to another processing record"):
            update_processing_record(other_id, "pending_review", self.db_path, review_id=review_id)

        self.assertEqual(get_processing_history(self.db_path), before)
        self.assertEqual(get_pending_reviews(self.db_path)[0]["review_id"], review_id)

    def test_history_update_failure_rolls_back_invoice_and_review_inserts(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        processing_id = create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER block_processing_outcome BEFORE UPDATE ON invoice_processing_history
                BEGIN SELECT RAISE(ABORT, 'Forced history update failure'); END
            """)

        for write in (
            lambda: save_invoice(invoice, self.db_path, processing_id=processing_id),
            lambda: submit_invoice_for_review(invoice, [], [], self.db_path, processing_id=processing_id),
        ):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Forced history update failure"):
                write()
            self.assertEqual(get_dashboard_metrics(self.db_path)["total_saved_invoices"], 0)
            self.assertEqual(get_dashboard_metrics(self.db_path)["total_reviews"], 0)
            self.assertEqual(get_processing_history(self.db_path), before)

    def test_commit_failure_rolls_back_invoice_and_history(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        processing_id = create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                CREATE TABLE deferred_upload_reference (
                    upload_id TEXT REFERENCES uploads (upload_id) DEFERRABLE INITIALLY DEFERRED
                )
            """)
            connection.execute("""
                CREATE TRIGGER add_deferred_reference AFTER UPDATE ON invoice_processing_history
                BEGIN INSERT INTO deferred_upload_reference VALUES ('missing'); END
            """)

        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY constraint failed"):
            save_invoice(invoice, self.db_path, processing_id=processing_id)

        self.assertEqual(get_all_invoices(self.db_path), [])
        self.assertEqual(get_processing_history(self.db_path), before)

    def test_inserts_without_processing_id_leave_history_untouched(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)

        self.assertEqual(save_invoice(invoice, self.db_path), 1)
        self.assertEqual(submit_invoice_for_review(invoice, [], [], self.db_path), 1)

        self.assertEqual(get_all_invoices(self.db_path), [invoice])
        self.assertEqual(get_pending_reviews(self.db_path)[0]["invoice"], invoice)
        self.assertEqual(get_processing_history(self.db_path), before)

    def test_updating_a_review_outcome_preserves_first_completion_time(self):
        invoice = {"vendor": "Paper Supply", "invoice_number": "INV-1"}
        errors = ["Check total"]
        review_id = submit_invoice_for_review(invoice, errors, [], self.db_path)
        processing_id = create_processing_record(self.db_path, original_filename="invoice.pdf")
        update_processing_record(
            processing_id, "pending_review", self.db_path,
            **invoice, review_id=review_id, validation_errors=errors,
        )
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("""
                UPDATE invoice_processing_history
                SET started_at = '2025-01-01 00:00:00', completed_at = '2025-01-02 00:00:00'
                WHERE processing_id = ?
            """, (processing_id,))
        before = get_processing_history(self.db_path)[0]

        database_id = approve_review(review_id, self.db_path)
        update_processing_record(
            processing_id, "approved", self.db_path,
            **invoice, review_id=review_id, validation_errors=errors, database_id=database_id,
        )

        self.assertEqual(get_processing_history(self.db_path), [{**before, "status": "approved", "database_id": database_id}])

    def test_rejects_unknown_foreign_keys_without_changing_history(self):
        with self.assertRaises(sqlite3.IntegrityError):
            create_processing_record(self.db_path, upload_id="missing")
        self.assertEqual(get_processing_history(self.db_path), [])
        processing_id = create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)
        for field in ("database_id", "review_id"):
            with self.subTest(field=field), self.assertRaises(sqlite3.IntegrityError):
                update_processing_record(processing_id, "approved", self.db_path, **{field: 1})
        self.assertEqual(get_processing_history(self.db_path), before)

    def test_validates_upload_and_attempt_metadata(self):
        for value in (None, 42, True, "", " "):
            with self.subTest(field="upload_id", value=value), self.assertRaisesRegex(ValueError, "upload_id"):
                save_upload_metadata(value, "invoice.pdf", self.db_path)
            with self.subTest(field="original_filename", value=value), self.assertRaisesRegex(ValueError, "original_filename"):
                save_upload_metadata("upload-1", value, self.db_path)
        for fields in ({"upload_id": 42}, {"upload_id": " "}, {"original_filename": False}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, next(iter(fields))):
                create_processing_record(self.db_path, **fields)
        self.assertEqual(get_processing_history(self.db_path), [])

    def test_validates_outcomes_and_rejects_missing_records(self):
        processing_id = create_processing_record(self.db_path)
        before = get_processing_history(self.db_path)
        for value in (None, True, [], "processing", "unknown"):
            with self.subTest(status=value), self.assertRaisesRegex(ValueError, "status"):
                update_processing_record(processing_id, value, self.db_path)
        for value in (None, True, "1", 0, -1, 1.5, 2**63):
            with self.subTest(processing_id=value), self.assertRaisesRegex(ValueError, "processing_id"):
                update_processing_record(value, "failed", self.db_path)
        for field, values in {
            "vendor": [1], "invoice_number": [False], "processing_error": [b"private"],
            "validation_errors": ["error", ("error",), [1], [float("nan")]],
            "database_id": [True, 0, 2**63], "review_id": ["1", -1, 1.5],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    update_processing_record(processing_id, "failed", self.db_path, **{field: value})
        with self.assertRaises(LookupError):
            update_processing_record(processing_id + 1, "failed", self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE invoice_processing_history SET status = 'unknown'")
        self.assertEqual(get_processing_history(self.db_path), before)
