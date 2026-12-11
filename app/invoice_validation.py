"""Check required invoice fields and reconcile the printed amounts."""

from datetime import date
from decimal import Decimal, DecimalException


MONEY_TOLERANCE = Decimal("0.01")


def _is_iso_date(value: str) -> bool:
    try:
        # Round-trip to reject other ISO forms that fromisoformat accepts.
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _read_number(value: object, field: str, errors: list[str]) -> Decimal | None:
    if value is None:
        errors.append(f"{field} is required.")
        return None

    # bool is a subclass of int, so accept only these exact numeric types.
    if type(value) in (int, float, Decimal):
        number = Decimal(str(value)) if type(value) is float else Decimal(value)
        if number.is_finite():
            return number

    errors.append(f"{field} must be a finite number.")
    return None


def validate_invoice(invoice: dict) -> dict:
    """Return validation results without changing the supplied invoice."""
    if not isinstance(invoice, dict):
        return {"is_valid": False, "errors": ["Invoice must be a dictionary."], "warnings": []}

    errors = []
    for field in ("vendor", "invoice_number", "date_iso", "currency"):
        value = invoice.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} must be a non-empty string.")
        elif field == "date_iso" and not _is_iso_date(value):
            errors.append("date_iso must be a valid date in YYYY-MM-DD format.")

    subtotal = _read_number(invoice.get("subtotal"), "subtotal", errors)
    tax = _read_number(invoice.get("tax"), "tax", errors)
    total = _read_number(invoice.get("total"), "total", errors)

    items = invoice.get("line_items")
    if not isinstance(items, list) or not items:
        errors.append("line_items must be a non-empty list.")
        items = []

    line_totals = []
    try:
        for index, item in enumerate(items, start=1):
            label = f"Line item {index}"
            if not isinstance(item, dict):
                errors.append(f"{label} must be a dictionary.")
                continue

            quantity = _read_number(item.get("quantity"), f"{label} quantity", errors)
            unit_price = _read_number(item.get("unit_price"), f"{label} unit_price", errors)
            line_total = _read_number(item.get("line_total"), f"{label} line_total", errors)
            if line_total is not None:
                line_totals.append(line_total)
                if quantity is not None and unit_price is not None:
                    if abs(quantity * unit_price - line_total) > MONEY_TOLERANCE:
                        errors.append(f"{label} quantity x unit_price does not match line_total.")

        # Compare the printed subtotal only when every printed line total is usable.
        if subtotal is not None and items and len(line_totals) == len(items):
            if abs(sum(line_totals, Decimal("0")) - subtotal) > MONEY_TOLERANCE:
                errors.append("Line-item totals do not match subtotal.")

        if subtotal is not None and tax is not None and total is not None:
            if abs(subtotal + tax - total) > MONEY_TOLERANCE:
                errors.append("Subtotal plus tax does not match total.")
    except DecimalException:
        errors.append("Invoice amounts exceed the supported Decimal calculation range.")

    return {"is_valid": not errors, "errors": errors, "warnings": []}
