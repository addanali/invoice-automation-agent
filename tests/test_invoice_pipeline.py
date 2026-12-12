from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import invoice_pipeline as pipeline
from app.database import (
    get_all_invoices,
    get_pending_reviews,
    get_processing_history,
    initialize_database,
    save_invoice,
    save_upload_metadata,
)
from app.invoice_extraction import InvoiceAPIError


class ProcessInvoiceTest(unittest.TestCase):
    def setUp(self):
        self.path = Path("invoice_0001.pdf")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "invoices.db"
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

    def test_database_pipeline_initializes_and_saves_approved_invoice(self):
        self.assertFalse(self.db_path.exists())
        result = pipeline.process_invoice_with_database(self.path, self.db_path, layout="classic")

        self.assertEqual(result, {
            "invoice": self.invoice,
            "status": "approved",
            "errors": [],
            "warnings": [],
            "is_duplicate": False,
            "processing_error": None,
            "database_id": 1,
            "review_id": None,
        })
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])
        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.extract_invoice_data.assert_called_once_with("Sample invoice text", layout="classic")
        record, = get_processing_history(self.db_path)
        self.assertIsNone(record["upload_id"])
        self.assertIsNone(record["original_filename"])

    def test_database_pipeline_commits_attempt_before_loading_invoices_and_extracting(self):
        initialize_database(self.db_path)
        save_upload_metadata("upload-1", "Supplier invoice.pdf", self.db_path)
        history_snapshots = []

        def load_invoices(db_path):
            history_snapshots.append(get_processing_history(db_path))
            return get_all_invoices(db_path)

        def extract_pdf_text(_):
            history_snapshots.append(get_processing_history(self.db_path))
            return "Sample invoice text"

        self.extract_pdf_text.side_effect = extract_pdf_text
        with patch.object(pipeline, "get_all_invoices", side_effect=load_invoices):
            result = pipeline.process_invoice_with_database(self.path, self.db_path, upload_id="upload-1")

        self.assertEqual(result["status"], "approved")
        record, = get_processing_history(self.db_path)
        self.assertEqual(history_snapshots, [[record], [record]])
        self.assertEqual(record["status"], "processing")
        self.assertIsNotNone(record["started_at"])
        self.assertIsNone(record["completed_at"])
        self.assertEqual(record["upload_id"], "upload-1")
        self.assertEqual(record["original_filename"], "Supplier invoice.pdf")

    def test_database_pipeline_creates_distinct_attempts_for_the_same_upload(self):
        initialize_database(self.db_path)
        save_upload_metadata("upload-1", "Supplier invoice.pdf", self.db_path)

        first = pipeline.process_invoice_with_database(self.path, self.db_path, upload_id="upload-1")
        second = pipeline.process_invoice_with_database(self.path, self.db_path, upload_id="upload-1")

        self.assertEqual((first["status"], second["status"]), ("approved", "duplicate"))
        newer, older = get_processing_history(self.db_path)
        self.assertNotEqual(newer["processing_id"], older["processing_id"])
        for record in (newer, older):
            self.assertEqual(record["upload_id"], "upload-1")
            self.assertEqual(record["status"], "processing")

    def test_database_pipeline_keeps_explicit_filename_without_an_upload_id(self):
        result = pipeline.process_invoice_with_database(self.path, self.db_path, original_filename="legacy.pdf")

        self.assertEqual(result["status"], "approved")
        record, = get_processing_history(self.db_path)
        self.assertIsNone(record["upload_id"])
        self.assertEqual(record["original_filename"], "legacy.pdf")

    def test_database_pipeline_rejects_unknown_upload_id_before_processing(self):
        with patch.object(pipeline, "get_all_invoices") as load_invoices:
            result = pipeline.process_invoice_with_database(self.path, self.db_path, upload_id="missing")

        self.assertEqual(result, {
            "invoice": None,
            "status": "failed",
            "errors": [],
            "warnings": [],
            "is_duplicate": None,
            "processing_error": "Could not load the invoice database.",
            "database_id": None,
            "review_id": None,
        })
        self.assertEqual(get_processing_history(self.db_path), [])
        load_invoices.assert_not_called()
        self.extract_pdf_text.assert_not_called()
        self.extract_invoice_data.assert_not_called()

    def test_database_pipeline_does_not_save_existing_duplicate(self):
        existing = {**self.invoice, "vendor": " example supplies ", "invoice_number": "inv-0001"}
        initialize_database(self.db_path)
        save_invoice(existing, self.db_path)

        with patch.object(pipeline, "save_invoice") as save:
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        save.assert_not_called()
        self.assertEqual(result["status"], "duplicate")
        self.assertTrue(result["is_duplicate"])
        self.assertIsNone(result["database_id"])
        self.assertIsNone(result["review_id"])
        self.assertEqual(get_all_invoices(self.db_path), [existing])
        self.assertEqual(get_pending_reviews(self.db_path), [])

    def test_database_pipeline_queues_invalid_invoice_with_validation_messages(self):
        self.invoice["total"] = 99
        validation = pipeline.validate_invoice(self.invoice)
        validation["warnings"] = ["Review payment terms."]
        with patch.object(pipeline, "validate_invoice", return_value=validation):
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result, {
            "invoice": self.invoice,
            "status": "pending_review",
            "errors": ["Subtotal plus tax does not match total."],
            "warnings": ["Review payment terms."],
            "is_duplicate": False,
            "processing_error": None,
            "database_id": None,
            "review_id": 1,
        })
        review, = get_pending_reviews(self.db_path)
        self.assertEqual(review["status"], "pending")
        for field in ("review_id", "invoice", "errors", "warnings"):
            self.assertEqual(review[field], result[field])
        self.assertEqual(get_all_invoices(self.db_path), [])

    def test_database_pipeline_does_not_queue_invalid_duplicate(self):
        original = self.invoice.copy()
        initialize_database(self.db_path)
        save_invoice(original, self.db_path)
        self.invoice["total"] = 99

        result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result["status"], "rejected")
        self.assertTrue(result["is_duplicate"])
        self.assertIsNone(result["review_id"])
        self.assertIsNone(result["database_id"])
        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.assertEqual(get_all_invoices(self.db_path), [original])

    def test_database_pipeline_does_not_queue_after_pdf_failure(self):
        self.extract_pdf_text.side_effect = ValueError("Private PDF details")

        result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["review_id"])
        self.assertIsNone(result["database_id"])
        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.assertEqual(get_all_invoices(self.db_path), [])
        self.extract_invoice_data.assert_not_called()

    def test_database_pipeline_does_not_save_after_extraction_failure(self):
        self.extract_invoice_data.side_effect = InvoiceAPIError("Private API details")
        with patch.object(pipeline, "save_invoice") as save:
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        save.assert_not_called()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["processing_error"], "Could not extract structured invoice data.")
        self.assertIsNone(result["database_id"])
        self.assertIsNone(result["review_id"])
        self.assertEqual(get_all_invoices(self.db_path), [])
        self.assertEqual(get_pending_reviews(self.db_path), [])

    def test_database_pipeline_handles_duplicate_found_during_save(self):
        initialize_database(self.db_path)
        save_invoice(self.invoice, self.db_path)
        # Simulate a history snapshot taken before the matching invoice was saved.
        with patch.object(pipeline, "get_all_invoices", return_value=[]):
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result["status"], "duplicate")
        self.assertEqual(result["invoice"], self.invoice)
        self.assertTrue(result["is_duplicate"])
        self.assertIsNone(result["database_id"])
        self.assertEqual(get_all_invoices(self.db_path), [self.invoice])

    def test_database_pipeline_handles_initialization_failure(self):
        blocked_path = self.db_path.parent / "missing" / "invoices.db"
        result = pipeline.process_invoice_with_database(self.path, blocked_path)

        self.assertEqual(result, {
            "invoice": None,
            "status": "failed",
            "errors": [],
            "warnings": [],
            "is_duplicate": None,
            "processing_error": "Could not load the invoice database.",
            "database_id": None,
            "review_id": None,
        })
        self.extract_pdf_text.assert_not_called()

    def test_database_pipeline_handles_read_failure(self):
        with patch.object(pipeline, "get_all_invoices", side_effect=ValueError("Private row details")):
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["database_id"])
        self.assertEqual(result["processing_error"], "Could not load the invoice database.")
        self.extract_pdf_text.assert_not_called()
        record, = get_processing_history(self.db_path)
        self.assertEqual(record["status"], "processing")

    def test_database_pipeline_handles_save_failure(self):
        with patch.object(pipeline, "save_invoice", side_effect=sqlite3.Error("Private write details")):
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["invoice"], self.invoice)
        self.assertIsNone(result["database_id"])
        self.assertEqual(result["processing_error"], "Could not save the invoice to the database.")
        self.assertEqual(get_all_invoices(self.db_path), [])

    def test_database_pipeline_handles_review_write_failure(self):
        self.invoice["total"] = 99
        with patch.object(
            pipeline, "submit_invoice_for_review", side_effect=sqlite3.Error("Private queue details")
        ):
            result = pipeline.process_invoice_with_database(self.path, self.db_path)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["processing_error"], "Could not submit the invoice for review.")
        self.assertEqual(result["invoice"], self.invoice)
        self.assertEqual(result["errors"], ["Subtotal plus tax does not match total."])
        self.assertIsNone(result["review_id"])
        self.assertIsNone(result["database_id"])
        self.assertEqual(get_pending_reviews(self.db_path), [])
        self.assertEqual(get_all_invoices(self.db_path), [])
