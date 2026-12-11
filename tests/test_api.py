from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient

from app import main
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
        self.enterContext(patch.object(main, "UPLOAD_DIR", self.upload_dir))
        root = Path(__file__).resolve().parents[1]
        self.pdf = (root / "data" / "synthetic" / "pdfs" / "invoice_0001.pdf").read_bytes()

    def _upload(self, filename="invoice.pdf", content=None, mime_type="application/pdf"):
        return self.client.post("/invoices/upload", files={
            "file": (filename, self.pdf if content is None else content, mime_type),
        })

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

    def test_rejects_invalid_extension(self):
        response = self._upload("invoice.txt")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.upload_dir.exists())

    def test_rejects_invalid_signature_despite_pdf_mime_type(self):
        response = self._upload(content=b"Not a PDF")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.upload_dir.exists())

    def test_rejects_oversized_upload_and_removes_partial_file(self):
        limit = 10 * 1024 * 1024
        oversized = self.pdf + b" " * (limit - len(self.pdf) + 1)
        response = self._upload(content=oversized)

        self.assertEqual(response.status_code, 413)
        self.assertEqual(list(self.upload_dir.iterdir()), [])

    def test_generated_filenames_are_unique(self):
        first = self._upload()
        second = self._upload()

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(first.json()["stored_filename"], second.json()["stored_filename"])
        self.assertEqual(len(list(self.upload_dir.iterdir())), 2)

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

    def _upload_invoice(self):
        root = Path(__file__).resolve().parents[1]
        pdf = (root / "data" / "synthetic" / "pdfs" / "invoice_0001.pdf").read_bytes()
        response = self.client.post("/invoices/upload", files={
            "file": ("invoice.pdf", pdf, "application/pdf"),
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
            self.upload_dir / f"{upload_id}.pdf", self.database_path, layout=None
        )

    def test_passes_each_supported_layout_to_pipeline(self):
        upload_id = self._upload_invoice()
        self.pipeline.return_value = {"status": "approved"}

        for layout in ("classic", "ledger", "letterhead"):
            with self.subTest(layout=layout):
                self.pipeline.reset_mock()
                response = self.client.post(f"/invoices/{upload_id}/process", params={"layout": layout})

                self.assertEqual(response.status_code, 200)
                self.pipeline.assert_called_once_with(
                    self.upload_dir / f"{upload_id}.pdf", self.database_path, layout=layout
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
