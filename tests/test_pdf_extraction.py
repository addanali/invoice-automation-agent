from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from reportlab.pdfgen.canvas import Canvas

from app.pdf_extraction import extract_pdf_text


class ExtractPdfTextTest(unittest.TestCase):
    def test_extracts_text_from_synthetic_invoice(self):
        root = Path(__file__).resolve().parents[1]
        path = root / "data" / "synthetic" / "pdfs" / "invoice_0001.pdf"

        text = extract_pdf_text(path)

        self.assertIn("INV-0001", text)
        self.assertIn("Davis and Sons", text)

    def test_extracts_all_pages_in_order(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "two_pages.pdf"
            pdf = Canvas(str(path))
            pdf.drawString(72, 720, "First page")
            pdf.showPage()
            pdf.drawString(72, 720, "Second page")
            pdf.save()

            text = extract_pdf_text(path)

        self.assertEqual(text.split(), ["First", "page", "Second", "page"])

    def test_rejects_invalid_pdf(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.pdf"
            path.write_bytes(b"%PDF-1.7\n")

            with self.assertRaisesRegex(ValueError, "Could not extract text from PDF"):
                extract_pdf_text(path)

    def test_reports_missing_pdf(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "missing.pdf"

            with self.assertRaises(FileNotFoundError):
                extract_pdf_text(path)

    def test_reports_pdf_with_no_extractable_text(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "no_text.pdf"
            pdf = Canvas(str(path))
            pdf.rect(72, 720, 100, 20)
            pdf.save()

            with self.assertRaisesRegex(ValueError, "contains no extractable text"):
                extract_pdf_text(path)
