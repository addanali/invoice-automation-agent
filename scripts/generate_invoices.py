"""Generate reproducible synthetic invoice PDFs and their extraction labels.

Labels are keyed by PDF filename. The total is the amount printed on the PDF,
and expected_total is the amount calculated from the items and tax. An omitted
field has a null value.
"""

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import random
import shutil

from faker import Faker
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen.canvas import Canvas


SEED = 42
INVOICE_COUNT = 100
DEFAULT_OUTPUT = Path(__file__).resolve().parents[1] / "data" / "synthetic"

LAYOUTS = (
    ("classic", "Helvetica", "USD", "%m/%d/%Y", "#124C72"),
    ("ledger", "Courier", "GBP", "%d.%m.%Y", "#2D593A"),
    ("letterhead", "Times-Roman", "EUR", "%Y-%m-%d", "#702746"),
)


def make_invoice(number, layout, rng, fake, issue):
    name, _, currency, date_format, _ = layout
    invoice_date = date(2024, 1, 1) + timedelta(days=rng.randrange(731))
    items = []
    subtotal = 0
    for _ in range(rng.randint(2, 8)):
        quantity = rng.randint(1, 12)
        unit_price = rng.randint(500, 50_000)
        subtotal += quantity * unit_price
        items.append({
            "description": " ".join(fake.words(nb=3)).capitalize(),
            "quantity": quantity,
            "unit_price": unit_price / 100,
            "line_total": quantity * unit_price / 100,
        })

    tax_rate = {"USD": 8, "GBP": 20, "EUR": 19}[currency]
    tax = (subtotal * tax_rate + 50) // 100
    expected_total = subtotal + tax
    printed_total = expected_total
    invoice = {
        "layout": name,
        "vendor": fake.company(),
        "invoice_number": f"INV-{number:04d}",
        "date": invoice_date.strftime(date_format),
        "date_iso": invoice_date.isoformat(),
        "currency": currency,
        "line_items": items,
        "subtotal": subtotal / 100,
        "tax": tax / 100,
        "issue": issue,
    }
    if issue == "missing_field":
        missing_field = rng.choice(("vendor", "invoice_number", "date"))
        invoice[missing_field] = None
        if missing_field == "date":
            invoice["date_iso"] = None
        invoice["missing_field"] = missing_field
    elif issue == "wrong_total":
        printed_total += rng.randint(100, 10_000)

    invoice["total"] = printed_total / 100
    invoice["expected_total"] = expected_total / 100
    return invoice


def draw_header(pdf, invoice, layout, font, accent):
    metadata = [
        f"{label} {invoice[field]}"
        for label, field in (("Invoice no.", "invoice_number"), ("Date", "date"))
        if invoice[field] is not None
    ]
    vendor = invoice["vendor"] or ""

    if layout == "classic":
        pdf.setFillColor(accent)
        pdf.rect(48, 650, 516, 94, fill=1, stroke=0)
        pdf.setFillColor(white)
        pdf.setFont(font, 22)
        pdf.drawString(64, 708, "INVOICE")
        pdf.setFont(font, 14)
        pdf.drawString(64, 674, vendor)
        pdf.setFont(font, 11)
        for index, line in enumerate(metadata):
            pdf.drawRightString(548, 688 - 17 * index, line)
    elif layout == "ledger":
        pdf.setStrokeColor(accent)
        pdf.rect(48, 650, 516, 94, fill=0, stroke=1)
        pdf.setFillColor(accent)
        pdf.setFont(font, 22)
        pdf.drawRightString(548, 708, "INVOICE")
        pdf.setFont(font, 14)
        pdf.drawString(64, 715, vendor)
        pdf.setFont(font, 11)
        for index, line in enumerate(metadata):
            pdf.drawString(64, 690 - 17 * index, line)
    else:
        pdf.setFillColor(accent)
        pdf.setFont(font, 24)
        pdf.drawCentredString(306, 724, vendor)
        pdf.setFont(font, 17)
        pdf.drawCentredString(306, 693, "INVOICE")
        pdf.setFont(font, 11)
        pdf.drawCentredString(306, 668, "   |   ".join(metadata))
        pdf.setStrokeColor(accent)
        pdf.line(48, 650, 564, 650)


def write_pdf(path, invoice, layout):
    name, font, currency, _, accent_color = layout
    accent = HexColor(accent_color)
    ink = HexColor("#20252A")
    pdf = Canvas(str(path), pagesize=letter, invariant=1)
    pdf.setTitle("Synthetic invoice")
    draw_header(pdf, invoice, name, font, accent)

    pdf.setFillColor(accent)
    pdf.rect(48, 598, 516, 25, fill=1, stroke=0)
    pdf.setFillColor(white)
    pdf.setFont(font, 11)
    pdf.drawString(58, 607, "Description")
    pdf.drawRightString(313, 607, "Qty")
    pdf.drawRightString(428, 607, f"Unit price ({currency})")
    pdf.drawRightString(554, 607, f"Amount ({currency})")
    y = 580
    for item in invoice["line_items"]:
        pdf.setFillColor(ink)
        pdf.drawString(58, y, item["description"])
        pdf.drawRightString(313, y, str(item["quantity"]))
        pdf.drawRightString(428, y, f"{item['unit_price']:,.2f}")
        pdf.drawRightString(554, y, f"{item['line_total']:,.2f}")
        pdf.setStrokeColor(HexColor("#D9DEE2"))
        pdf.line(48, y - 8, 564, y - 8)
        y -= 24

    label_x, value_x = (58, 240) if name == "ledger" else (365, 554)
    y -= 12
    for field in ("subtotal", "tax", "total"):
        pdf.setFillColor(accent if field == "total" else ink)
        pdf.setFont(font, 14 if field == "total" else 11)
        pdf.drawString(label_x, y, field.capitalize())
        pdf.drawRightString(value_x, y, f"{currency} {invoice[field]:,.2f}")
        y -= 22
    pdf.save()


def generate_invoices(output_dir):
    rng = random.Random(SEED)
    fake = Faker("en_US")
    fake.seed_instance(SEED)
    pdf_dir = output_dir / "pdfs"
    pdf_dir.mkdir(parents=True, exist_ok=True)

    issue_numbers = rng.sample(range(2, INVOICE_COUNT + 1), 25)
    issue_types = ["missing_field"] * 10 + ["wrong_total"] * 10 + ["duplicate"] * 5
    issues = dict(zip(issue_numbers, issue_types))
    labels = {}
    clean_files = []
    for number in range(1, INVOICE_COUNT + 1):
        filename = f"invoice_{number:04d}.pdf"
        issue = issues.get(number)
        if issue == "duplicate":
            original = rng.choice(clean_files)
            shutil.copyfile(pdf_dir / original, pdf_dir / filename)
            labels[filename] = {**labels[original], "issue": issue, "duplicate_of": original}
        else:
            layout = LAYOUTS[(number - 1) % len(LAYOUTS)]
            invoice = make_invoice(number, layout, rng, fake, issue)
            write_pdf(pdf_dir / filename, invoice, layout)
            labels[filename] = invoice
            if issue is None:
                clean_files.append(filename)

    (output_dir / "labels.json").write_text(
        json.dumps(labels, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    generate_invoices(args.output_dir)


if __name__ == "__main__":
    main()
