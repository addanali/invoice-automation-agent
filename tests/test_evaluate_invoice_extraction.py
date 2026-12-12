from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from scripts import evaluate_invoice_extraction as evaluation


def make_label(layout="classic"):
    dates = {"classic": "03/05/2025", "ledger": "05.03.2025", "letterhead": "2025-03-05"}
    return {
        "layout": layout, "vendor": "Example Supplies", "invoice_number": "INV-0001",
        "date": dates[layout], "date_iso": "2025-03-05", "currency": "USD", "subtotal": 20.0, "tax": 2.0,
        "total": 23.0, "expected_total": 22.0,
        "line_items": [{"description": "Copy paper", "quantity": 2, "unit_price": 10.0, "line_total": 20.0}],
    }


class EvaluationScoringTest(unittest.TestCase):
    def test_matches_vendor_currency_identifier_and_printed_total(self):
        label = make_label()
        extracted = {**label, "vendor": "  example\n SUPPLIES  ", "currency": " usd ", "invoice_number": " INV-0001 "}
        fields, _ = evaluation.score_invoice(label, extracted)
        self.assertEqual(fields, dict.fromkeys(evaluation.FIELDS, "correct"))

        extracted.update(vendor="Example Supplies,", invoice_number="INV-1", total=label["expected_total"])
        fields, _ = evaluation.score_invoice(label, extracted)
        for field in ("vendor", "invoice_number", "total"):
            self.assertEqual(fields[field], "incorrect")

    def test_distinguishes_missing_values_explicit_nulls_and_invented_values(self):
        label = {**make_label(), "vendor": None, "date": None, "date_iso": None}
        for actual, status in ((None, "correct"), (" \t", "missing"), ("Invented vendor", "incorrect")):
            with self.subTest(actual=actual):
                fields, _ = evaluation.score_invoice(label, {**label, "vendor": actual})
                self.assertEqual(fields["vendor"], status)

        fields, _ = evaluation.score_invoice(label, {"vendor": None, "currency": None, "date_iso": None})
        self.assertEqual(fields["invoice_number"], "missing")
        self.assertEqual(fields["currency"], "missing")
        self.assertEqual(fields["date_iso"], "missing")

    def test_scores_normalized_dates_and_distinguishes_unparseable_printed_dates(self):
        for layout in ("classic", "ledger", "letterhead"):
            with self.subTest(layout=layout):
                label = make_label(layout)
                fields, _ = evaluation.score_invoice(label, label)
                self.assertEqual(fields["date_iso"], "correct")
                fields, _ = evaluation.score_invoice(label, {**label, "date_iso": "2025-05-03"})
                self.assertEqual(fields["date_iso"], "incorrect")
                fields, _ = evaluation.score_invoice(label, {**label, "date": "bad date", "date_iso": None})
                self.assertEqual(fields["date_iso"], "incorrect")
        label = {**make_label(), "date": None, "date_iso": None}
        for actual, status in ((None, "correct"), ("", "missing"), ("bad date", "incorrect")):
            with self.subTest(actual=actual):
                fields, _ = evaluation.score_invoice(label, {**label, "date": actual})
                self.assertEqual(fields["date_iso"], status)

    def test_money_uses_strict_decimal_tolerance_and_requires_numbers(self):
        label = make_label()
        for actual, status in (
            (23, "correct"), (22.9951, "correct"), (23.0049, "correct"), (22.995, "incorrect"),
            (23.005, "incorrect"), (23.01, "incorrect"), ("23", "incorrect"), (True, "incorrect"),
            (float("inf"), "incorrect"), (float("nan"), "incorrect"),
        ):
            with self.subTest(actual=actual):
                fields, _ = evaluation.score_invoice(label, {**label, "total": actual})
                self.assertEqual(fields["total"], status)

    def test_line_item_matching_is_order_independent_and_checks_each_value(self):
        label = make_label()
        paper, = label["line_items"]
        pens = {**paper, "description": "Pens"}
        label["line_items"] = [paper, pens]
        fields, counts = evaluation.score_invoice(label, {**label, "line_items": [pens, paper]})
        self.assertEqual(fields["line_items"], "correct")
        self.assertEqual(counts, {"unmatched_expected": 0, "extra_extracted": 0})

        for field, value in (("description", "Copy-paper"), ("quantity", 2.001), ("quantity", True),
                             ("unit_price", "10"), ("line_total", 20.005)):
            with self.subTest(field=field, value=value):
                fields, counts = evaluation.score_invoice(label, {**label, "line_items": [{**paper, field: value}, pens]})
                self.assertEqual(fields["line_items"], "incorrect")
                self.assertEqual(counts, {"unmatched_expected": 1, "extra_extracted": 1})

    def test_line_item_matching_reassigns_competing_candidates(self):
        label = make_label()
        row, = label["line_items"]
        label["line_items"] = [{**row, "unit_price": 10.004}, row]
        extracted = {**label, "line_items": [{**row, "unit_price": 10.003}, {**row, "unit_price": 10.008}]}

        fields, counts = evaluation.score_invoice(label, extracted)

        self.assertEqual(fields["line_items"], "correct")
        self.assertEqual(counts, {"unmatched_expected": 0, "extra_extracted": 0})

    def test_duplicate_line_items_are_matched_once_each(self):
        label = make_label()
        row, = label["line_items"]
        label["line_items"] = [row, row]
        for quantity, status, missing, extra in (
            (0, "missing", 2, 0), (1, "incorrect", 1, 0), (2, "correct", 0, 0), (3, "incorrect", 0, 1),
        ):
            with self.subTest(quantity=quantity):
                fields, counts = evaluation.score_invoice(label, {**label, "line_items": [row] * quantity})
                self.assertEqual(fields["line_items"], status)
                self.assertEqual(counts, {"unmatched_expected": missing, "extra_extracted": extra})


class EvaluationCliTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.dataset_dir = self.directory / "synthetic"
        self.pdf_dir = self.dataset_dir / "pdfs"
        self.pdf_dir.mkdir(parents=True)
        self.labels_path = self.dataset_dir / "labels.json"
        self.output = self.directory / "evaluation_report.json"
        layouts = ("classic", "ledger", "letterhead")
        self.names = [f"invoice_{index:04}.pdf" for index in range(1, 101)]
        self.labels = {name: make_label(layouts[index % len(layouts)]) for index, name in reversed(list(enumerate(self.names)))}
        for name in self.names:
            (self.pdf_dir / name).write_bytes(name.encode("utf-8"))
        self._write_labels()
        self.enterContext(patch.object(evaluation, "DATASET_DIR", self.dataset_dir))
        self.pdf = self.enterContext(patch.object(evaluation, "extract_pdf_text", side_effect=lambda path: path.name))
        self.gemini = self.enterContext(patch.object(
            evaluation, "extract_invoice_data", side_effect=lambda name, layout: self.labels[name],
        ))

    def _write_labels(self):
        self.labels_path.write_text(json.dumps(self.labels), encoding="utf-8")

    def _run(self, output=None):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = evaluation.main(["--output", str(self.output if output is None else output)])
        return status, stdout.getvalue() + stderr.getvalue()

    def test_validates_the_actual_dataset_without_extraction(self):
        path = Path(__file__).resolve().parents[1] / "data" / "synthetic"
        labels, pdfs, dataset = evaluation.load_dataset(path)

        self.assertEqual(sorted(labels), self.names)
        self.assertEqual(sorted(pdfs), self.names)
        self.assertEqual(dataset["invoices"], 100)
        self.assertEqual(dataset["labels_sha256"], sha256((path / "labels.json").read_bytes()).hexdigest())
        self.pdf.assert_not_called()
        self.gemini.assert_not_called()

    def test_requires_all_100_matching_pdfs_and_labels_before_any_extraction(self):
        last = self.pdf_dir / self.names[-1]
        for should_exist in (False, True):
            with self.subTest(should_exist=should_exist):
                last.unlink(missing_ok=True)
                if should_exist:
                    last.write_bytes(b"fixture")
                    (self.pdf_dir / "extra.pdf").write_bytes(b"unexpected")
                status, message = self._run()
                self.assertEqual(status, 1)
                self.assertIn("100 matching PDF filenames", message)
        self.pdf.assert_not_called()
        self.gemini.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_validates_required_fields_layout_and_normalized_dates_before_extraction(self):
        name = self.names[-1]
        original = self.labels[name]
        invalid = (
            {key: value for key, value in original.items() if key != "total"},
            {**original, "layout": "unknown"},
            {**original, "date_iso": "2025-02-30"},
            {**original, "date_iso": "2025-05-03"},
            {**original, "date_iso": "2025-3-5"},
            {**original, "subtotal": True},
            {**original, "line_items": [{"description": "Incomplete"}]},
        )
        for label in invalid:
            with self.subTest(label=label):
                self.labels[name] = label
                self._write_labels()
                status, _ = self._run()
                self.assertEqual(status, 1)
        self.pdf.assert_not_called()
        self.gemini.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_rejects_duplicate_label_keys_even_when_unique_filename_count_matches(self):
        labels = self.labels_path.read_text(encoding="utf-8")
        repeated_label = json.dumps({self.names[0]: self.labels[self.names[0]]})
        self.labels_path.write_text(labels[:-1] + "," + repeated_label[1:], encoding="utf-8")

        status, message = self._run()

        self.assertEqual(status, 1)
        self.assertIn("duplicate keys", message)
        self.pdf.assert_not_called()
        self.gemini.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_rejects_outputs_inside_the_fixture_tree(self):
        labels = self.labels_path.read_bytes()
        pdf = self.pdf_dir / self.names[0]
        pdf_bytes = pdf.read_bytes()
        extra = self.dataset_dir / "new-report.json"

        for path in (self.labels_path, pdf, extra):
            with self.subTest(path=path):
                status, message = self._run(path)
                self.assertEqual(status, 1)
                self.assertIn("outside the fixture directory", message)

        self.assertEqual(self.labels_path.read_bytes(), labels)
        self.assertEqual(pdf.read_bytes(), pdf_bytes)
        self.assertFalse(extra.exists())
        self.pdf.assert_not_called()
        self.gemini.assert_not_called()

    def test_rejects_output_hard_link_to_a_source_file(self):
        try:
            self.output.hardlink_to(self.labels_path)
        except OSError:
            self.skipTest("Hard links unavailable in the test directory.")

        status, message = self._run()

        self.assertEqual(status, 1)
        self.assertIn("outside the fixture directory", message)
        self.assertTrue(self.output.samefile(self.labels_path))
        self.gemini.assert_not_called()

    def test_writes_report_with_separate_failures_and_scores_in_filename_order(self):
        def read_pdf(path):
            if path.name == self.names[0]:
                raise ValueError("SECRET PDF details")
            return path.name

        def extract(name, *, layout):
            if name == self.names[1]:
                raise evaluation.InvoiceAPIError("SECRET credentials")
            if name == self.names[2]:
                raise evaluation.InvoiceResponseError("SECRET raw response")
            label = self.labels[name]
            if name == self.names[3]:
                return {**label, "vendor": None, "total": label["expected_total"]}
            return label

        self.pdf.side_effect = read_pdf
        self.gemini.side_effect = extract
        status, message = self._run()

        self.assertEqual(status, 0)
        self.assertNotIn("SECRET", message)
        self.assertEqual(self.pdf.call_args_list, [call(self.pdf_dir / name) for name in self.names])
        self.assertEqual(self.gemini.call_args_list, [call(name, layout=self.labels[name]["layout"]) for name in self.names[1:]])
        raw_report = self.output.read_text(encoding="utf-8")
        self.assertNotIn("SECRET", raw_report)
        report = json.loads(raw_report)
        self.assertTrue(report["complete"])
        self.assertEqual(report["model"], evaluation.MODEL_NAME)
        self.assertEqual(datetime.fromisoformat(report["started_at"]).tzinfo, timezone.utc)
        self.assertEqual(report["scoring_rules"], evaluation.SCORING_RULES)
        manifest = {name: sha256((self.pdf_dir / name).read_bytes()).hexdigest() for name in self.names}
        self.assertEqual(report["dataset"], {
            "invoices": 100,
            "labels_sha256": sha256(self.labels_path.read_bytes()).hexdigest(),
            "pdf_manifest_sha256": sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest(),
        })
        self.assertEqual(report["summary"], {
            "attempted": 100, "extracted": 97, "failed": 3, "unattempted": 0,
            "failures_by_category": {"pdf_text": 1, "gemini_api": 1, "gemini_response": 1},
            "scored_fields": 776, "correct_fields": 774, "expected_fields": 800,
            "extraction_coverage": 97 / 100, "overall_field_accuracy": 774 / 776, "end_to_end_field_score": 774 / 800,
        })
        self.assertEqual(report["per_field"]["vendor"], {"correct": 96, "missing": 1, "incorrect": 0, "accuracy": 96 / 97})
        self.assertEqual(report["per_field"]["total"], {"correct": 96, "missing": 0, "incorrect": 1, "accuracy": 96 / 97})
        self.assertEqual([row["filename"] for row in report["invoices"]], self.names)
        for row, failure in zip(report["invoices"][:3], ("pdf_text", "gemini_api", "gemini_response")):
            self.assertEqual(row["failure"], failure)
            self.assertNotIn("fields", row)

    def test_stops_on_configuration_error_and_saves_partial_report(self):
        self.gemini.side_effect = [self.labels[self.names[0]], evaluation.InvoiceConfigurationError("SECRET key")]

        status, message = self._run()

        self.assertEqual(status, 1)
        self.assertIn("incomplete report", message)
        self.assertNotIn("SECRET", message)
        self.assertEqual(self.gemini.call_count, 2)
        self.assertEqual(self.pdf.call_count, 2)
        raw_report = self.output.read_text(encoding="utf-8")
        self.assertNotIn("SECRET", raw_report)
        report = json.loads(raw_report)
        self.assertFalse(report["complete"])
        self.assertEqual(report["invoices"][1]["failure"], "configuration")
        self.assertEqual(report["summary"]["unattempted"], 98)
        self.assertEqual(report["summary"]["extraction_coverage"], 0.01)
        self.assertEqual(report["summary"]["overall_field_accuracy"], 1.0)
        self.assertIsNone(report["summary"]["end_to_end_field_score"])

    def test_report_uses_null_for_accuracy_with_no_scored_fields(self):
        self.pdf.side_effect = ValueError("No extractable text")

        status, _ = self._run()

        self.assertEqual(status, 0)
        self.gemini.assert_not_called()
        report = json.loads(self.output.read_text(encoding="utf-8"))
        self.assertTrue(report["complete"])
        self.assertEqual(report["summary"]["failed"], 100)
        self.assertEqual(report["summary"]["extraction_coverage"], 0.0)
        self.assertEqual(report["summary"]["end_to_end_field_score"], 0.0)
        self.assertIsNone(report["summary"]["overall_field_accuracy"])
        for result in report["per_field"].values():
            self.assertEqual(result, {"correct": 0, "missing": 0, "incorrect": 0, "accuracy": None})
