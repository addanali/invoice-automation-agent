from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.database import DuplicateInvoiceError, get_all_invoices, initialize_database, save_invoice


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
