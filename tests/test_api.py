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
