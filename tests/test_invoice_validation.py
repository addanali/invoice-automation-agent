from copy import deepcopy
from decimal import Decimal
import unittest

from app.invoice_validation import validate_invoice


class ValidateInvoiceTest(unittest.TestCase):
    def setUp(self):
        self.invoice = {
            "vendor": "Example Supplies",
            "invoice_number": "INV-0001",
            "date_iso": "2025-03-05",
            "currency": "USD",
            "line_items": [
                {"description": "Paper", "quantity": 3, "unit_price": 0.1, "line_total": 0.3},
                {"description": "Ink", "quantity": 0.5, "unit_price": 1, "line_total": 0.5},
            ],
            "subtotal": 0.8,
            "tax": Decimal("0.16"),
            "total": 0.96,
        }

    def test_accepts_valid_invoice_without_modifying_it(self):
        original = deepcopy(self.invoice)

        self.assertEqual(validate_invoice(self.invoice), {
            "is_valid": True, "errors": [], "warnings": [],
        })
        self.assertEqual(self.invoice, original)

    def test_reports_each_missing_required_field(self):
        for field in self.invoice:
            with self.subTest(field=field):
                invoice = self.invoice.copy()
                del invoice[field]
                result = validate_invoice(invoice)
                self.assertFalse(result["is_valid"])
                self.assertTrue(any(error.startswith(field) for error in result["errors"]))

    def test_rejects_blank_or_wrong_type_required_text(self):
        for field, value in (
            ("vendor", " "), ("invoice_number", 123), ("date_iso", None),
            ("date_iso", " "), ("date_iso", 20250305),
        ):
            with self.subTest(field=field):
                result = validate_invoice({**self.invoice, field: value})
                self.assertEqual(result["errors"], [f"{field} must be a non-empty string."])

    def test_accepts_valid_iso_dates(self):
        for value in ("2025-03-05", "2024-02-29"):
            with self.subTest(date_iso=value):
                self.assertTrue(validate_invoice({**self.invoice, "date_iso": value})["is_valid"])

    def test_rejects_invalid_or_noncanonical_iso_dates(self):
        for value in ("2025-02-29", "05/03/2025", "not-a-date", "20250305", "2025-W10-3"):
            with self.subTest(date_iso=value):
                result = validate_invoice({**self.invoice, "date_iso": value})
                self.assertFalse(result["is_valid"])
                self.assertEqual(result["errors"], [
                    "date_iso must be a valid date in YYYY-MM-DD format.",
                ])

    def test_rejects_invalid_numbers_in_invoice_and_line_items(self):
        invalid_values = (True, False, "0.30", float("nan"), float("inf"), Decimal("-Infinity"))
        for value in invalid_values:
            for field in ("subtotal", "tax", "total", "quantity", "unit_price", "line_total"):
                with self.subTest(field=field, value=value):
                    invoice = deepcopy(self.invoice)
                    if field in ("subtotal", "tax", "total"):
                        invoice[field] = value
                        label = field
                    else:
                        invoice["line_items"][0][field] = value
                        label = f"Line item 1 {field}"
                    self.assertEqual(validate_invoice(invoice)["errors"], [
                        f"{label} must be a finite number.",
                    ])

    def test_reports_missing_line_item_amounts(self):
        self.invoice["line_items"][0] = {"description": "Paper"}
        self.assertEqual(validate_invoice(self.invoice)["errors"], [
            "Line item 1 quantity is required.",
            "Line item 1 unit_price is required.",
            "Line item 1 line_total is required.",
        ])

    def test_reports_line_item_mismatch(self):
        self.invoice["line_items"][0]["unit_price"] = Decimal("0.11")
        self.assertEqual(validate_invoice(self.invoice)["errors"], [
            "Line item 1 quantity x unit_price does not match line_total.",
        ])

    def test_reports_subtotal_mismatch(self):
        self.invoice.update(subtotal=0.82, total=0.98)
        self.assertEqual(validate_invoice(self.invoice)["errors"], [
            "Line-item totals do not match subtotal.",
        ])

    def test_reports_total_mismatch_without_correcting_it(self):
        self.invoice["total"] = 0.94
        self.assertEqual(validate_invoice(self.invoice)["errors"], [
            "Subtotal plus tax does not match total.",
        ])
        self.assertEqual(self.invoice["total"], 0.94)

    def test_accepts_exactly_one_cent_difference_for_each_comparison(self):
        self.invoice["line_items"] = [{"quantity": 1, "unit_price": 1, "line_total": 1.01}]
        self.invoice.update(subtotal=1.02, tax=0, total=1.01)
        self.assertTrue(validate_invoice(self.invoice)["is_valid"])

    def test_handles_malformed_inputs(self):
        for invoice in (None, [], "invoice", 42):
            with self.subTest(invoice=invoice):
                self.assertEqual(validate_invoice(invoice), {
                    "is_valid": False, "errors": ["Invoice must be a dictionary."], "warnings": [],
                })

        for items in ({}, "paper", [], [None], ["paper"]):
            with self.subTest(items=items):
                self.assertFalse(validate_invoice({**self.invoice, "line_items": items})["is_valid"])
