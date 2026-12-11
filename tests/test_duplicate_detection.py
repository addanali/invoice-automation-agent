from copy import deepcopy
import unittest

from app.duplicate_detection import is_duplicate_invoice


class DuplicateDetectionTest(unittest.TestCase):
    def setUp(self):
        self.invoice = {"vendor": "Example Supplies", "invoice_number": "INV-0001"}

    def test_exact_duplicate(self):
        self.assertTrue(is_duplicate_invoice(self.invoice, [self.invoice.copy()]))

    def test_different_invoice_number(self):
        other = {**self.invoice, "invoice_number": "INV-0002"}
        self.assertFalse(is_duplicate_invoice(self.invoice, [other]))

    def test_different_vendor(self):
        other = {**self.invoice, "vendor": "Other Supplies"}
        self.assertFalse(is_duplicate_invoice(self.invoice, [other]))

    def test_case_insensitive_matching(self):
        other = {"vendor": "EXAMPLE supplies", "invoice_number": "inv-0001"}
        self.assertTrue(is_duplicate_invoice(self.invoice, [other]))

    def test_trims_leading_and_trailing_whitespace(self):
        invoice = {**self.invoice, "vendor": "  Example Supplies\t"}
        other = {**self.invoice, "invoice_number": "\tINV-0001  "}
        self.assertTrue(is_duplicate_invoice(invoice, [other]))

    def test_empty_existing_list(self):
        self.assertFalse(is_duplicate_invoice(self.invoice, []))

    def test_missing_or_empty_identifiers(self):
        for field in self.invoice:
            missing = self.invoice.copy()
            del missing[field]
            for invoice in (missing, {**self.invoice, field: ""}, {**self.invoice, field: " \t"}):
                with self.subTest(field=field, invoice=invoice):
                    self.assertFalse(is_duplicate_invoice(invoice, [invoice.copy()]))
                    self.assertFalse(is_duplicate_invoice(self.invoice, [invoice]))

    def test_invalid_input_types(self):
        for value in (None, "invoice", 42, ()):
            with self.subTest(value=value):
                self.assertFalse(is_duplicate_invoice(value, [self.invoice]))
                self.assertFalse(is_duplicate_invoice(self.invoice, value))
                self.assertFalse(is_duplicate_invoice(self.invoice, [value]))

        for field in self.invoice:
            with self.subTest(field=field):
                invalid = {**self.invoice, field: 123}
                self.assertFalse(is_duplicate_invoice(invalid, [invalid.copy()]))
                self.assertFalse(is_duplicate_invoice(self.invoice, [invalid]))

    def test_multiple_existing_invoices(self):
        existing = [
            None,
            {**self.invoice, "invoice_number": "INV-0002"},
            {**self.invoice, "vendor": "Other Supplies"},
        ]
        self.assertFalse(is_duplicate_invoice(self.invoice, existing))
        self.assertTrue(is_duplicate_invoice(self.invoice, [*existing, self.invoice.copy()]))

    def test_inputs_are_not_modified(self):
        invoice = {**self.invoice, "vendor": "  Example Supplies "}
        existing = [{**self.invoice, "invoice_number": " inv-0001 "}]
        original_invoice = deepcopy(invoice)
        original_existing = deepcopy(existing)

        self.assertTrue(is_duplicate_invoice(invoice, existing))
        self.assertEqual(invoice, original_invoice)
        self.assertEqual(existing, original_existing)
