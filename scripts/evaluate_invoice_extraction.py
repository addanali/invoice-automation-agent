"""Evaluate Gemini extraction against the project's synthetic invoice fixtures."""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from app.invoice_extraction import (
    LAYOUT_DATE_FORMATS,
    MODEL_NAME,
    InvoiceAPIError,
    InvoiceConfigurationError,
    InvoiceResponseError,
    extract_invoice_data,
)
from app.pdf_extraction import extract_pdf_text


DATASET_DIR = Path(__file__).resolve().parents[1] / "data" / "synthetic"
INVOICE_COUNT = 100
FIELDS = ("vendor", "invoice_number", "date_iso", "currency", "subtotal", "tax", "total", "line_items")
ITEM_FIELDS = ("description", "quantity", "unit_price", "line_total")
MONEY_FIELDS = ("subtotal", "tax", "total", "unit_price", "line_total")
MONEY_TOLERANCE = Decimal("0.005")
MISSING = object()
SCORING_RULES = {
    "vendor_and_description": "Collapse whitespace and case-fold. Preserve accents and punctuation.",
    "invoice_number": "Trim whitespace, then compare exactly.",
    "date_iso": "Compare the normalized ISO date using the fixture's layout. A nonblank unparseable date is incorrect.",
    "currency": "Trim whitespace and uppercase before comparing the three-letter code.",
    "money": f"Finite numbers only. Absolute Decimal difference must be less than {MONEY_TOLERANCE}.",
    "total": "Compare against the printed total in the label.",
    "quantity": "Finite numbers only. Compare by exact numeric equality.",
    "line_items": "Order-independent maximum one-to-one matching. Every expected and extracted row must match.",
    "nulls": "Only explicit null matches an expected null. Absent values and blank strings count as missing.",
    "accuracy": "Correct divided by scored fields. Extraction failures leave those fields unscored.",
    "coverage": "Successful extractions divided by the number of fixtures in the dataset.",
    "end_to_end": "Correct divided by all expected field slots. Unavailable if the run stops early.",
}


class EvaluationInputError(ValueError):
    """An invalid dataset or output path, with a message safe to print."""


def _number(value):
    if type(value) not in (int, float):
        return None
    number = Decimal(str(value))
    return number if number.is_finite() else None


def _nonblank_text(value):
    return isinstance(value, str) and bool(value.strip())


def _currency_code(value):
    return isinstance(value, str) and len(value) == 3 and value.isascii() and value.isalpha()


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise EvaluationInputError("Ground-truth JSON contains duplicate keys.")
    return result


def _validate_label(label):
    if not isinstance(label, dict) or not set(FIELDS).union({"layout", "date"}) <= label.keys():
        raise EvaluationInputError("A ground-truth label is missing required fields.")

    layout = label["layout"]
    if not isinstance(layout, str) or layout not in LAYOUT_DATE_FORMATS:
        raise EvaluationInputError("A ground-truth label has an unsupported layout.")
    for field in ("vendor", "invoice_number"):
        if label[field] is not None and not _nonblank_text(label[field]):
            raise EvaluationInputError("A ground-truth label has an invalid text field.")
    if label["currency"] is not None and not _currency_code(label["currency"]):
        raise EvaluationInputError("A ground-truth label has an invalid currency.")
    for field in ("subtotal", "tax", "total"):
        if label[field] is not None and _number(label[field]) is None:
            raise EvaluationInputError("A ground-truth label has an invalid money value.")

    printed = label["date"]
    normalized = label["date_iso"]
    if printed is not None or normalized is not None:
        date_format = LAYOUT_DATE_FORMATS[layout]
        try:
            parsed = datetime.strptime(printed, date_format).date()
        except (ValueError, TypeError):
            raise EvaluationInputError("A ground-truth label has an invalid date.") from None
        if printed != parsed.strftime(date_format) or normalized != parsed.isoformat():
            raise EvaluationInputError("A ground-truth date does not match its layout or ISO value.")

    items = label["line_items"]
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or not set(ITEM_FIELDS) <= item.keys()
        or not _nonblank_text(item["description"])
        or any(_number(item[field]) is None for field in ITEM_FIELDS[1:])
        for item in items
    ):
        raise EvaluationInputError("A ground-truth label has invalid line items.")


def load_dataset(dataset_dir):
    labels_path = dataset_dir / "labels.json"
    label_bytes = labels_path.read_bytes()
    labels = json.loads(label_bytes.decode("utf-8"), object_pairs_hook=_unique_json_object)
    pdfs = {path.name: path for path in (dataset_dir / "pdfs").iterdir() if path.suffix.lower() == ".pdf"}
    if not isinstance(labels, dict) or len(labels) != INVOICE_COUNT or labels.keys() != pdfs.keys():
        raise EvaluationInputError("Expected exactly 100 labels and 100 matching PDF filenames.")
    for name in sorted(labels):
        if not pdfs[name].is_file():
            raise EvaluationInputError("A fixture PDF is not a file.")
        _validate_label(labels[name])

    manifest = {name: sha256(pdfs[name].read_bytes()).hexdigest() for name in sorted(pdfs)}
    dataset = {
        "invoices": len(labels),
        "labels_sha256": sha256(label_bytes).hexdigest(),
        "pdf_manifest_sha256": sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest(),
    }
    return labels, pdfs, dataset


def _checked_output_path(output, dataset_dir, pdfs):
    output = output.resolve()
    sources = (dataset_dir / "labels.json", *pdfs.values())
    if output.is_relative_to(dataset_dir.resolve()) or any(
        output == source.resolve() or (output.exists() and output.samefile(source)) for source in sources
    ):
        raise EvaluationInputError("The report must be saved outside the fixture directory and source files.")
    if not output.parent.is_dir() or (output.exists() and not output.is_file()):
        raise EvaluationInputError("The report path must be a file in an existing directory.")
    return output


def _score_value(field, expected, actual):
    if actual is MISSING or (isinstance(actual, str) and not actual.strip()):
        return "missing"
    if actual is None:
        return "correct" if expected is None else "missing"
    if expected is None:
        return "incorrect"

    if field in MONEY_FIELDS or field == "quantity":
        number = _number(actual)
        if number is None:
            return "incorrect"
        target = _number(expected)
        matches = number == target if field == "quantity" else abs(number - target) < MONEY_TOLERANCE
    elif not isinstance(actual, str):
        return "incorrect"
    elif field in ("vendor", "description"):
        matches = " ".join(actual.split()).casefold() == " ".join(expected.split()).casefold()
    elif field == "currency":
        code = actual.strip()
        matches = _currency_code(code) and code.upper() == expected.upper()
    elif field == "invoice_number":
        matches = actual.strip() == expected.strip()
    else:
        matches = actual == expected
    return "correct" if matches else "incorrect"


def _score_line_items(expected, actual):
    if not isinstance(actual, list):
        status = _score_value("line_items", expected, actual)
        return status, {"unmatched_expected": len(expected), "extra_extracted": None}
    if not actual and expected:
        return "missing", {"unmatched_expected": len(expected), "extra_extracted": 0}

    candidates = [
        [index for index, row in enumerate(actual) if isinstance(row, dict) and all(
            _score_value(field, item[field], row.get(field, MISSING)) == "correct" for field in ITEM_FIELDS
        )]
        for item in expected
    ]
    matched_expected = {}

    def match(expected_index, visited):
        for actual_index in candidates[expected_index]:
            if actual_index in visited:
                continue
            visited.add(actual_index)
            if actual_index not in matched_expected or match(matched_expected[actual_index], visited):
                matched_expected[actual_index] = expected_index
                return True
        return False

    for index in range(len(expected)):
        match(index, set())
    unmatched = len(expected) - len(matched_expected)
    extra = len(actual) - len(matched_expected)
    return ("incorrect" if unmatched or extra else "correct"), {
        "unmatched_expected": unmatched, "extra_extracted": extra,
    }


def score_invoice(label, extracted):
    fields = {field: _score_value(field, label[field], extracted.get(field, MISSING)) for field in FIELDS[:-1]}
    if extracted.get("date_iso", MISSING) is None:
        printed_date = extracted.get("date", MISSING)
        if printed_date is not None:
            fields["date_iso"] = _score_value("date", None, printed_date)
    fields["line_items"], item_counts = _score_line_items(label["line_items"], extracted.get("line_items", MISSING))
    return fields, item_counts


def _extract_fixture(pdf_path, layout):
    try:
        text = extract_pdf_text(pdf_path)
    except Exception:
        return None, "pdf_text"
    try:
        invoice = extract_invoice_data(text, layout=layout)
    except InvoiceConfigurationError:
        return None, "configuration"
    except InvoiceAPIError:
        return None, "gemini_api"
    except InvoiceResponseError:
        return None, "gemini_response"
    except Exception:
        return None, "extraction"
    return (invoice, None) if isinstance(invoice, dict) else (None, "gemini_response")


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def evaluate(labels, pdfs, dataset):
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    invoices = []
    per_field = {field: {"correct": 0, "missing": 0, "incorrect": 0} for field in FIELDS}
    failures = {}
    complete = True
    for filename in sorted(labels):
        label = labels[filename]
        entry = {"filename": filename, "layout": label["layout"]}
        invoices.append(entry)
        extracted, failure = _extract_fixture(pdfs[filename], label["layout"])
        if failure is not None:
            entry["failure"] = failure
            failures[failure] = failures.get(failure, 0) + 1
            if failure == "configuration":
                complete = False
                break
        else:
            fields, item_counts = score_invoice(label, extracted)
            entry.update(fields=fields, line_item_counts=item_counts)
            for field, outcome in fields.items():
                per_field[field][outcome] += 1

    failed = sum(failures.values())
    extracted_count = len(invoices) - failed
    correct = sum(counts["correct"] for counts in per_field.values())
    scored = extracted_count * len(FIELDS)
    expected = len(labels) * len(FIELDS)
    for counts in per_field.values():
        counts["accuracy"] = _ratio(counts["correct"], sum(counts.values()))
    return {
        "dataset": dataset,
        "model": MODEL_NAME,
        "started_at": started_at,
        "scoring_rules": SCORING_RULES,
        "complete": complete,
        "summary": {
            "attempted": len(invoices), "extracted": extracted_count, "failed": failed,
            "unattempted": len(labels) - len(invoices), "failures_by_category": failures,
            "scored_fields": scored, "correct_fields": correct, "expected_fields": expected,
            "extraction_coverage": _ratio(extracted_count, len(labels)),
            "overall_field_accuracy": _ratio(correct, scored),
            "end_to_end_field_score": _ratio(correct, expected) if complete else None,
        },
        "per_field": per_field,
        "invoices": invoices,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("evaluation_report.json"), help="Path for the JSON report")
    args = parser.parse_args(argv)
    try:
        labels, pdfs, dataset = load_dataset(DATASET_DIR)
        output = _checked_output_path(args.output, DATASET_DIR, pdfs)
    except EvaluationInputError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError):
        print("Could not read or verify the evaluation inputs.", file=sys.stderr)
        return 1

    try:
        with TemporaryDirectory(dir=output.parent) as directory:
            temporary_report = Path(directory) / "report.json"
            with temporary_report.open("w", encoding="utf-8") as destination:
                report = evaluate(labels, pdfs, dataset)
                json.dump(report, destination, indent=2, ensure_ascii=False, allow_nan=False)
                destination.write("\n")
            temporary_report.replace(output)
    except OSError:
        print("Could not save the evaluation report.", file=sys.stderr)
        return 1

    if not report["complete"]:
        print("Saved an incomplete report. Check the Gemini configuration in the root .env file.", file=sys.stderr)
        return 1
    print("Evaluation report saved.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
