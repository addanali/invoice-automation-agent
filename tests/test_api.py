from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient

from app import invoice_pipeline, main
from app.database import (
    DuplicateInvoiceError,
    ReviewNotPendingError,
    create_processing_record,
    get_processing_history,
    initialize_database,
    save_invoice,
    save_upload_metadata,
    submit_invoice_for_review,
    update_processing_record,
)
from app.main import app


class InvoiceApiTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))

    def test_health_endpoint(self):
        response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "status": "healthy",
            "service": "invoice-automation-agent",
        })

    def test_root_endpoint(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "message": "Welcome to the Invoice Automation Agent.",
            "docs": "/docs",
        })

    def test_application_title_and_version(self):
        self.assertEqual(app.title, "Invoice Automation Agent")
        self.assertEqual(app.version, "0.1.0")


class InvoiceUploadTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))
        directory = self.enterContext(TemporaryDirectory())
        self.upload_dir = Path(directory) / "uploads"
        self.database_path = Path(directory) / "invoices.db"
        self.enterContext(patch.object(main, "UPLOAD_DIR", self.upload_dir))
        self.enterContext(patch.object(main, "DATABASE_PATH", self.database_path))
        root = Path(__file__).resolve().parents[1]
        self.pdf = (root / "data" / "synthetic" / "pdfs" / "invoice_0001.pdf").read_bytes()

    def _upload(self, filename="invoice.pdf", content=None, mime_type="application/pdf"):
        return self.client.post("/invoices/upload", files={
            "file": (filename, self.pdf if content is None else content, mime_type),
        })

    def _upload_metadata(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            return connection.execute("SELECT upload_id, original_filename FROM uploads ORDER BY upload_id").fetchall()

    def test_uploads_pdf_and_returns_storage_metadata(self):
        response = self._upload("invoice.PDF", mime_type="application/octet-stream")

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        upload_id = payload["upload_id"]
        self.assertEqual(UUID(upload_id).version, 4)
        self.assertEqual(payload, {
            "upload_id": upload_id,
            "original_filename": "invoice.PDF",
            "stored_filename": f"{upload_id}.pdf",
            "size_bytes": len(self.pdf),
            "status": "uploaded",
        })
        self.assertEqual((self.upload_dir / payload["stored_filename"]).read_bytes(), self.pdf)
        self.assertEqual(self._upload_metadata(), [(upload_id, "invoice.PDF")])

    def test_rejects_invalid_extension(self):
        response = self._upload("invoice.txt")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.upload_dir.exists())
        self.assertFalse(self.database_path.exists())

    def test_rejects_invalid_signature_despite_pdf_mime_type(self):
        response = self._upload(content=b"Not a PDF")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.upload_dir.exists())
        self.assertFalse(self.database_path.exists())

    def test_rejects_oversized_upload_and_removes_partial_file(self):
        limit = 10 * 1024 * 1024
        oversized = self.pdf + b" " * (limit - len(self.pdf) + 1)
        response = self._upload(content=oversized)

        self.assertEqual(response.status_code, 413)
        self.assertEqual(list(self.upload_dir.iterdir()), [])
        self.assertFalse(self.database_path.exists())

    def test_uploads_with_same_original_filename_have_distinct_files_and_metadata(self):
        first = self._upload()
        second = self._upload()

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(first.json()["stored_filename"], second.json()["stored_filename"])
        self.assertEqual(len(list(self.upload_dir.iterdir())), 2)
        self.assertEqual(self._upload_metadata(), sorted([
            (first.json()["upload_id"], "invoice.pdf"),
            (second.json()["upload_id"], "invoice.pdf"),
        ]))

    def test_metadata_write_failure_removes_only_the_new_pdf(self):
        existing = self._upload("existing.pdf")
        self.assertEqual(existing.status_code, 201)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER reject_upload_metadata BEFORE INSERT ON uploads
                BEGIN SELECT RAISE(ABORT, 'Private database details'); END
            """)

        response = self._upload()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Could not save upload metadata."})
        self.assertEqual(list(self.upload_dir.iterdir()), [self.upload_dir / existing.json()["stored_filename"]])
        self.assertEqual(self._upload_metadata(), [(existing.json()["upload_id"], "existing.pdf")])

    def test_database_initialization_failure_removes_the_new_pdf(self):
        with patch.object(main, "DATABASE_PATH", self.upload_dir):
            response = self._upload()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Could not save upload metadata."})
        self.assertEqual(list(self.upload_dir.iterdir()), [])

    def test_original_filename_cannot_choose_storage_path(self):
        response = self._upload("../outside.pdf")

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["original_filename"], "../outside.pdf")
        self.assertFalse((self.upload_dir.parent / "outside.pdf").exists())
        self.assertEqual(list(self.upload_dir.iterdir()), [self.upload_dir / payload["stored_filename"]])

    def test_existing_file_is_preserved_if_generated_filename_collides(self):
        upload_id = UUID("d902d661-1d0a-4a8f-a4cd-86f967d1c884")
        self.upload_dir.mkdir()
        existing = self.upload_dir / f"{upload_id.hex}.pdf"
        existing.write_bytes(b"Existing upload")

        with patch.object(main, "uuid4", return_value=upload_id):
            response = self._upload()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(existing.read_bytes(), b"Existing upload")


class InvoiceProcessingApiTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.upload_dir = directory / "uploads"
        self.database_path = directory / "invoices.db"
        self.enterContext(patch.object(main, "UPLOAD_DIR", self.upload_dir))
        self.enterContext(patch.object(main, "DATABASE_PATH", self.database_path))
        self.pipeline = self.enterContext(patch.object(main, "process_invoice_with_database"))

    def _upload_invoice(self, filename="invoice.pdf"):
        root = Path(__file__).resolve().parents[1]
        pdf = (root / "data" / "synthetic" / "pdfs" / "invoice_0001.pdf").read_bytes()
        response = self.client.post("/invoices/upload", files={
            "file": (filename, pdf, "application/pdf"),
        })
        self.assertEqual(response.status_code, 201)
        return response.json()["upload_id"]

    def test_processes_uploaded_pdf_and_passes_correct_paths(self):
        upload_id = self._upload_invoice()
        result = {"status": "approved", "invoice": {"invoice_number": "INV-0001"}, "database_id": 1}
        self.pipeline.return_value = result

        response = self.client.post(f"/invoices/{upload_id}/process")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), result)
        self.pipeline.assert_called_once_with(
            self.upload_dir / f"{upload_id}.pdf", self.database_path, layout=None, upload_id=upload_id,
        )

    def test_processing_history_links_upload_and_original_filename(self):
        filename = "December Supplies.pdf"
        with patch.object(main, "uuid4", return_value=UUID("d902d661-1d0a-4a8f-a4cd-86f967d1c884")):
            upload_id = self._upload_invoice(filename)
        invoice = {
            "vendor": "Example Supplies", "invoice_number": "INV-0001", "date_iso": "2025-03-05", "currency": "USD",
            "subtotal": 10, "tax": 1, "total": 11, "line_items": [{"quantity": 1, "unit_price": 10, "line_total": 10}],
        }
        self.pipeline.side_effect = invoice_pipeline.process_invoice_with_database

        with patch.object(invoice_pipeline, "extract_invoice_data", return_value=invoice):
            response = self.client.post(f"/invoices/{upload_id.upper()}/process")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "invoice": invoice, "status": "approved", "errors": [], "warnings": [], "is_duplicate": False,
            "processing_error": None, "database_id": 1, "review_id": None,
        })
        record, = get_processing_history(self.database_path)
        self.assertEqual(record["upload_id"], upload_id)
        self.assertEqual(record["original_filename"], filename)
        self.assertEqual(record["database_id"], response.json()["database_id"])

    def test_passes_each_supported_layout_to_pipeline(self):
        upload_id = self._upload_invoice()
        self.pipeline.return_value = {"status": "approved"}

        for layout in ("classic", "ledger", "letterhead"):
            with self.subTest(layout=layout):
                self.pipeline.reset_mock()
                response = self.client.post(f"/invoices/{upload_id}/process", params={"layout": layout})

                self.assertEqual(response.status_code, 200)
                self.pipeline.assert_called_once_with(
                    self.upload_dir / f"{upload_id}.pdf", self.database_path, layout=layout, upload_id=upload_id,
                )

    def test_rejects_invalid_layout_without_calling_pipeline(self):
        upload_id = self._upload_invoice()

        response = self.client.post(f"/invoices/{upload_id}/process", params={"layout": "unknown"})

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"][0]["loc"], ["query", "layout"])
        self.pipeline.assert_not_called()

    def test_rejects_invalid_upload_ids(self):
        for upload_id in ("a" * 31, "a" * 33, "g" * 32, "..%5coutside"):
            with self.subTest(upload_id=upload_id):
                response = self.client.post(f"/invoices/{upload_id}/process")
                self.assertEqual(response.status_code, 400)
        self.pipeline.assert_not_called()

    def test_returns_not_found_for_missing_pdf(self):
        response = self.client.post(f"/invoices/{'a' * 32}/process")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Uploaded PDF not found."})
        self.pipeline.assert_not_called()

    def test_does_not_follow_symlink_outside_upload_directory(self):
        upload_id = "a" * 32
        self.upload_dir.mkdir()
        outside = self.upload_dir.parent / "outside.pdf"
        outside.write_bytes(b"%PDF-1.7")
        try:
            (self.upload_dir / f"{upload_id}.pdf").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("Creating symlinks is unavailable in this environment.")

        response = self.client.post(f"/invoices/{upload_id}/process")

        self.assertEqual(response.status_code, 404)
        self.pipeline.assert_not_called()

    def test_returns_pipeline_failure_result_as_json(self):
        upload_id = self._upload_invoice()
        result = {"status": "failed", "processing_error": "Could not extract structured invoice data."}
        self.pipeline.return_value = result

        response = self.client.post(f"/invoices/{upload_id}/process")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), result)

    def test_returns_safe_error_if_pipeline_raises(self):
        upload_id = self._upload_invoice()
        self.pipeline.side_effect = RuntimeError("Private pipeline details")

        response = self.client.post(f"/invoices/{upload_id}/process")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Could not process the uploaded PDF."})


class InvoiceReviewApiTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))
        self.database_path = Path("test-reviews.db")
        self.enterContext(patch.object(main, "DATABASE_PATH", self.database_path))
        self.initialize = self.enterContext(patch.object(main, "initialize_database"))
        self.list_reviews = self.enterContext(patch.object(main, "get_pending_reviews"))
        self.approve = self.enterContext(patch.object(main, "approve_review"))
        self.reject = self.enterContext(patch.object(main, "reject_review"))

    def test_lists_pending_reviews(self):
        reviews = [{
            "review_id": 7, "invoice": {"vendor": "Example Supplies"}, "errors": ["Missing total"],
            "warnings": [], "status": "pending",
        }]
        self.list_reviews.return_value = reviews

        response = self.client.get("/reviews/pending")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), reviews)
        self.initialize.assert_called_once_with(self.database_path)
        self.list_reviews.assert_called_once_with(self.database_path)

    def test_lists_empty_queue(self):
        self.list_reviews.return_value = []
        response = self.client.get("/reviews/pending")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_approves_pending_review(self):
        self.approve.return_value = 12
        response = self.client.post("/reviews/7/approve")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"message": "Review approved.", "database_id": 12})
        self.approve.assert_called_once_with(7, self.database_path)

    def test_rejects_pending_review(self):
        response = self.client.post("/reviews/7/reject")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"message": "Review rejected."})
        self.reject.assert_called_once_with(7, self.database_path)

    def test_missing_or_decided_review_returns_not_found(self):
        for action, operation in (("approve", self.approve), ("reject", self.reject)):
            with self.subTest(action=action):
                operation.side_effect = ReviewNotPendingError("Private review details")
                response = self.client.post(f"/reviews/7/{action}")
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json(), {"detail": "Pending review not found."})

    def test_duplicate_approval_returns_conflict(self):
        self.approve.side_effect = DuplicateInvoiceError("Private invoice details")
        response = self.client.post("/reviews/7/approve")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "Invoice already exists. The review remains pending."})

    def test_database_errors_return_safe_messages(self):
        for request, path, operation, detail in (
            (self.client.get, "/reviews/pending", self.list_reviews, "Could not load pending reviews."),
            (self.client.post, "/reviews/7/approve", self.approve, "Could not approve the review."),
            (self.client.post, "/reviews/7/reject", self.reject, "Could not reject the review."),
        ):
            with self.subTest(path=path):
                operation.side_effect = sqlite3.OperationalError("Private database details")
                response = request(path)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": detail})

    def test_invalid_review_ids_never_reach_database(self):
        for review_id in ("invalid", "0", str(2**63)):
            with self.subTest(review_id=review_id):
                self.assertEqual(self.client.post(f"/reviews/{review_id}/approve").status_code, 422)
        self.initialize.assert_not_called()
        self.approve.assert_not_called()


class DashboardMetricsApiTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))
        directory = self.enterContext(TemporaryDirectory())
        self.database_path = Path(directory) / "invoices.db"
        self.enterContext(patch.object(main, "DATABASE_PATH", self.database_path))

    def test_returns_dashboard_metrics(self):
        metrics = {
            "total_saved_invoices": 3, "pending_reviews": 2, "approved_reviews": 1,
            "rejected_reviews": 4, "total_reviews": 7,
        }
        with patch.object(main, "get_dashboard_metrics", return_value=metrics) as get_metrics:
            response = self.client.get("/metrics")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), metrics)
        get_metrics.assert_called_once_with(self.database_path)

    def test_initializes_database_before_reading_metrics(self):
        self.assertFalse(self.database_path.exists())

        response = self.client.get("/metrics")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.database_path.is_file())
        self.assertEqual(response.json(), {
            "total_saved_invoices": 0, "pending_reviews": 0, "approved_reviews": 0,
            "rejected_reviews": 0, "total_reviews": 0,
        })

    def test_database_failures_return_safe_http_500(self):
        for operation in ("initialize_database", "get_dashboard_metrics"):
            with self.subTest(operation=operation):
                with patch.object(main, operation, side_effect=sqlite3.OperationalError("Private database details")):
                    response = self.client.get("/metrics")

                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": "Could not load dashboard metrics."})

    def test_processing_analytics_returns_only_counts_and_rates(self):
        initialize_database(self.database_path)
        invoice = {"vendor": "Example Supplies", "invoice_number": "INV-1"}
        save_invoice(invoice, self.database_path, processing_id=create_processing_record(self.database_path))
        submit_invoice_for_review(
            {**invoice, "invoice_number": "INV-2"}, ["Check total"], [], self.database_path,
            processing_id=create_processing_record(self.database_path),
        )
        submit_invoice_for_review(invoice, [], [], self.database_path)

        response = self.client.get("/metrics/processing")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "total_attempts": 2, "completed_attempts": 2, "resolved_attempts": 1, "approved_attempts": 1,
            "automatically_approved": 1, "human_approved": 0, "tracked_pending_reviews": 1,
            "failed_attempts": 0, "duplicate_attempts": 0, "rejected_attempts": 0, "human_review_attempts": 1,
            "human_review_rate": 50.0, "approval_rate": 100.0,
        })
        metrics = self.client.get("/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(metrics.json(), {
            "total_saved_invoices": 1, "pending_reviews": 2, "approved_reviews": 0,
            "rejected_reviews": 0, "total_reviews": 2,
        })

    def test_processing_analytics_initializes_database_and_returns_null_rates(self):
        self.assertFalse(self.database_path.exists())

        response = self.client.get("/metrics/processing")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.database_path.is_file())
        self.assertEqual(response.json(), {
            "total_attempts": 0, "completed_attempts": 0, "resolved_attempts": 0, "approved_attempts": 0,
            "automatically_approved": 0, "human_approved": 0, "tracked_pending_reviews": 0,
            "failed_attempts": 0, "duplicate_attempts": 0, "rejected_attempts": 0, "human_review_attempts": 0,
            "human_review_rate": None, "approval_rate": None,
        })

    def test_processing_analytics_database_errors_are_generic(self):
        for operation in ("initialize_database", "get_processing_analytics"):
            with self.subTest(operation=operation):
                with patch.object(main, operation, side_effect=sqlite3.OperationalError("Private database details")):
                    response = self.client.get("/metrics/processing")

                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": "Could not load processing analytics."})


class ApprovedInvoicesApiTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))
        directory = self.enterContext(TemporaryDirectory())
        self.database_path = Path(directory) / "invoices.db"
        self.enterContext(patch.object(main, "DATABASE_PATH", self.database_path))

    def test_lists_saved_invoices_with_database_ids_and_summary_fields(self):
        initialize_database(self.database_path)
        invoice = {
            "vendor": "Example Supplies",
            "invoice_number": "INV-0001",
            "date": "03/05/2025",
            "date_iso": "2025-03-05",
            "total": 0,
            "currency": "USD",
            "line_items": [],
        }
        record_id = save_invoice(invoice, self.database_path)
        submit_invoice_for_review({**invoice, "invoice_number": "INV-0002"}, [], [], self.database_path)

        response = self.client.get("/invoices")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [{
            "database_id": record_id,
            "vendor": "Example Supplies",
            "invoice_number": "INV-0001",
            "date": "2025-03-05",
            "total": 0,
            "currency": "USD",
        }])

    def test_returns_empty_list_for_new_database(self):
        response = self.client.get("/invoices")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_returns_safe_error_on_database_failure(self):
        with patch.object(
            main, "get_approved_invoice_summaries", side_effect=sqlite3.OperationalError("Private database details")
        ):
            response = self.client.get("/invoices")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "Could not load approved invoices."})


class ProcessingHistoryApiTest(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(app))
        directory = self.enterContext(TemporaryDirectory())
        self.db_path = Path(directory) / "invoices.db"
        self.enterContext(patch.object(main, "DATABASE_PATH", self.db_path))

    def test_returns_only_history_fields_with_decoded_errors_and_nullable_values(self):
        initialize_database(self.db_path)
        save_upload_metadata("upload-1", "invoice.pdf", self.db_path)
        processing_id = create_processing_record(self.db_path, upload_id="upload-1")
        errors = ['Check "total"', "Check tax"]
        update_processing_record(
            processing_id, "failed", self.db_path, vendor="Example Supplies", invoice_number="INV-1",
            validation_errors=errors, processing_error="Could not submit the invoice for review.",
        )
        incomplete = create_processing_record(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute(
                "UPDATE invoice_processing_history SET started_at = ?, completed_at = ? WHERE processing_id = ?",
                ("2025-01-01 01:00:00", "2025-01-01 01:00:01", processing_id),
            )
            connection.execute(
                "UPDATE invoice_processing_history SET started_at = ? WHERE processing_id = ?",
                ("2025-01-02 01:00:00", incomplete),
            )

        response = self.client.get("/invoices/history")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [
            {
                "processing_id": incomplete, "original_filename": None, "vendor": None, "invoice_number": None,
                "status": "processing", "validation_errors": [], "processing_error": None,
                "started_at": "2025-01-02 01:00:00", "completed_at": None,
            },
            {
                "processing_id": processing_id, "original_filename": "invoice.pdf", "vendor": "Example Supplies",
                "invoice_number": "INV-1", "status": "failed", "validation_errors": errors,
                "processing_error": "Could not submit the invoice for review.",
                "started_at": "2025-01-01 01:00:00", "completed_at": "2025-01-01 01:00:01",
            },
        ])

    def test_orders_by_start_time_then_descending_processing_id(self):
        initialize_database(self.db_path)
        first, second, third = (create_processing_record(self.db_path) for _ in range(3))
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.executemany(
                "UPDATE invoice_processing_history SET started_at = ? WHERE processing_id = ?",
                [("2025-01-02 01:00:00", first), ("2025-01-01 01:00:00", second), ("2025-01-02 01:00:00", third)],
            )

        response = self.client.get("/invoices/history")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([record["processing_id"] for record in response.json()], [third, first, second])

    def test_returns_empty_history_for_new_database(self):
        response = self.client.get("/invoices/history")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_database_failures_return_safe_http_500(self):
        for operation in ("initialize_database", "get_processing_history"):
            with self.subTest(operation=operation):
                with patch.object(main, operation, side_effect=sqlite3.OperationalError("Private database details")):
                    response = self.client.get("/invoices/history")

                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json(), {"detail": "Could not load processing history."})
