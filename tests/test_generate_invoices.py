import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class GenerateInvoicesTest(unittest.TestCase):
    def test_creates_100_pdfs_with_labels(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "generate_invoices.py"
        with TemporaryDirectory() as directory:
            output = Path(directory)
            subprocess.run(
                [sys.executable, str(script), "--output-dir", str(output)], check=True
            )

            pdf_names = {path.name for path in (output / "pdfs").glob("*.pdf")}
            labels = json.loads((output / "labels.json").read_text(encoding="utf-8"))
            self.assertEqual(len(pdf_names), 100)
            self.assertEqual(pdf_names, labels.keys())
