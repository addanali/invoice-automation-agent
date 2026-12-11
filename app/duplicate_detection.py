"""Identify invoices with the same vendor and invoice number."""


def _invoice_key(invoice: object) -> tuple[str, str] | None:
    if not isinstance(invoice, dict):
        return None

    vendor = invoice.get("vendor")
    invoice_number = invoice.get("invoice_number")
    if not isinstance(vendor, str) or not isinstance(invoice_number, str):
        return None

    vendor = vendor.strip().casefold()
    invoice_number = invoice_number.strip().casefold()
    if not vendor or not invoice_number:
        return None

    return vendor, invoice_number


def is_duplicate_invoice(invoice: dict, existing_invoices: list[dict]) -> bool:
    """Return whether an existing invoice matches both identifying fields."""
    if not isinstance(existing_invoices, list):
        return False

    key = _invoice_key(invoice)
    if key is None:
        return False

    return any(_invoice_key(existing) == key for existing in existing_invoices)
