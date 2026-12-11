"""View and decide pending invoice reviews from the command line."""

import argparse
from pathlib import Path
import sqlite3

from app.database import (
    DuplicateInvoiceError,
    ReviewNotPendingError,
    approve_review,
    get_pending_reviews,
    initialize_database,
    reject_review,
)


MENU = """
1. View pending invoices
2. Approve an invoice
3. Reject an invoice
4. Exit
"""


def _display_value(value: object) -> str:
    if value is None or value == "":
        return "Unavailable"
    # Escape control characters from invoice text before printing to a terminal.
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in str(value))


def _show_pending_reviews(db_path: str | Path) -> None:
    try:
        reviews = get_pending_reviews(db_path)
    except (sqlite3.Error, OSError, ValueError):
        print("Could not load pending reviews from the database.")
        return

    if not reviews:
        print("No pending reviews.")
        return

    for review in reviews:
        invoice = review["invoice"]
        date = invoice.get("date_iso") or invoice.get("date")
        print(f"\nReview ID: {review['review_id']}")
        print(f"Vendor: {_display_value(invoice.get('vendor'))}")
        print(f"Invoice number: {_display_value(invoice.get('invoice_number'))}")
        print(f"Date: {_display_value(date)}")
        print(f"Total: {_display_value(invoice.get('total'))}")
        print(f"Currency: {_display_value(invoice.get('currency'))}")
        for label, messages in (("Validation errors", review["errors"]), ("Warnings", review["warnings"])):
            print(f"{label}:")
            for message in messages or ["None"]:
                print(f"  - {_display_value(message)}")


def _decide_review(db_path: str | Path, *, approve: bool) -> None:
    try:
        review_id = int(input("Review ID: ").strip())
        if not 1 <= review_id <= 2**63 - 1:
            raise ValueError
    except ValueError:
        print("Invalid review ID. Enter a positive whole number within the database ID range.")
        return

    try:
        if approve:
            invoice_id = approve_review(review_id, db_path)
            print(f"Review {review_id} approved. Invoice database ID: {invoice_id}.")
        else:
            reject_review(review_id, db_path)
            print(f"Review {review_id} rejected.")
    except ReviewNotPendingError:
        print(f"Review {review_id} was not found or has already been decided.")
    except DuplicateInvoiceError:
        print("This invoice is already saved. The review is still pending.")
    except ValueError:
        print("Could not record the decision. Check the stored invoice data.")
    except (sqlite3.Error, OSError):
        print("Could not record the decision in the database.")


def run_review_cli(db_path: str | Path) -> None:
    """Open the review menu for the supplied SQLite database."""
    try:
        initialize_database(db_path)
    except (sqlite3.Error, OSError, ValueError):
        print("Could not open the review database.")
        return

    try:
        while True:
            print(MENU)
            choice = input("Choose an option: ").strip()
            if choice == "1":
                _show_pending_reviews(db_path)
            elif choice in ("2", "3"):
                _decide_review(db_path, approve=choice == "2")
            elif choice == "4":
                break
            else:
                print("Choose a menu option from 1 to 4.")
    except (EOFError, KeyboardInterrupt):
        print()
    print("Exiting review menu.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Review pending invoices in a SQLite database.")
    parser.add_argument("db_path", type=Path, help="Path to the invoice database")
    run_review_cli(parser.parse_args().db_path)
