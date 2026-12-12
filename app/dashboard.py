import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import streamlit as st


st.set_page_config(
    page_title="Invoice Automation Agent",
    page_icon="📄",
    layout="wide",
)

st.title("Invoice Automation Agent")
st.write("AI-powered invoice processing and human review.")

METRICS_URL = "http://127.0.0.1:8000/metrics"
METRIC_LABELS = {
    "total_saved_invoices": "Saved invoices",
    "pending_reviews": "Pending reviews",
    "approved_reviews": "Approved reviews",
    "rejected_reviews": "Rejected reviews",
}

try:
    with urlopen(METRICS_URL, timeout=5) as response:
        metrics = json.load(response)
except (HTTPError, OSError):
    st.error("Could not load dashboard metrics. Check that the FastAPI backend is running.")
except ValueError:
    st.error("The backend returned an invalid metrics response.")
else:
    if not isinstance(metrics, dict) or any(
        type(metrics.get(key)) is not int or metrics[key] < 0 for key in METRIC_LABELS
    ):
        st.error("The backend returned an invalid metrics response.")
    else:
        columns = st.columns(4)
        for column, (key, label) in zip(columns, METRIC_LABELS.items()):
            with column:
                st.metric(label, metrics[key])


PENDING_REVIEWS_URL = "http://127.0.0.1:8000/reviews/pending"
REVIEW_ACTION_URL = "http://127.0.0.1:8000/reviews/{review_id}/{action}"


def is_pending_review(review):
    if not isinstance(review, dict):
        return False
    if type(review.get("review_id")) is not int or not isinstance(review.get("invoice"), dict):
        return False
    for field in ("errors", "warnings"):
        messages = review.get(field)
        if not isinstance(messages, list) or not all(isinstance(message, str) for message in messages):
            return False
    return review.get("status") == "pending"


def decide_review(review_id, action):
    url = REVIEW_ACTION_URL.format(review_id=review_id, action=action)
    request = Request(url, method="POST")
    try:
        with urlopen(request, timeout=5) as response:
            result = json.load(response)
    except HTTPError as error:
        if error.code == 409 and action == "approve":
            st.error("This invoice cannot be approved because it already exists.")
        elif error.code == 404:
            st.error("This review is no longer pending.")
        else:
            st.error(f"Could not {action} the review (HTTP {error.code}).")
        return
    except OSError:
        st.error("Could not reach the FastAPI backend. Check that it is running.")
        return
    except ValueError:
        st.error("The backend returned an invalid review decision response.")
        return

    if not isinstance(result, dict) or not isinstance(result.get("message"), str):
        st.error("The backend returned an invalid review decision response.")
        return

    if action == "approve":
        database_id = result.get("database_id")
        if type(database_id) is not int or database_id < 1:
            st.error("The backend returned an invalid approved invoice ID.")
            return
        message = f"Review {review_id} approved. Saved invoice ID {database_id}."
    else:
        message = f"Review {review_id} rejected."

    st.session_state["review_success"] = message
    st.rerun()


def display_review(review):
    invoice = review["invoice"]
    date = invoice.get("date_iso") or invoice.get("date")
    with st.expander(f"Review ID {review['review_id']}"):
        st.text(f"Vendor: {invoice.get('vendor') or 'Unavailable'}")
        st.text(f"Invoice number: {invoice.get('invoice_number') or 'Unavailable'}")
        st.text(f"Invoice date: {date or 'Unavailable'}")
        total = invoice.get("total")
        st.text(f"Total: {total if total is not None else 'Unavailable'}")
        st.text(f"Currency: {invoice.get('currency') or 'Unavailable'}")

        st.write("**Validation errors**")
        for message in review["errors"] or ["None"]:
            st.text(message)

        if review["warnings"]:
            st.write("**Warnings**")
            for message in review["warnings"]:
                st.text(message)

        review_id = review["review_id"]
        approve_column, reject_column = st.columns(2)
        if approve_column.button("Approve", key=f"approve-{review_id}"):
            decide_review(review_id, "approve")
        if reject_column.button("Reject", key=f"reject-{review_id}"):
            decide_review(review_id, "reject")


st.header("Pending Reviews")
success_message = st.session_state.pop("review_success", None)
if success_message:
    st.success(success_message)

try:
    with urlopen(PENDING_REVIEWS_URL, timeout=5) as response:
        reviews = json.load(response)
except (HTTPError, OSError):
    st.error("Could not load pending reviews. Check that the FastAPI backend is running.")
except ValueError:
    st.error("The backend returned an invalid pending reviews response.")
else:
    if not isinstance(reviews, list) or not all(is_pending_review(review) for review in reviews):
        st.error("The backend returned an invalid pending reviews response.")
    elif not reviews:
        st.info("No pending reviews.")
    else:
        for review in reviews:
            display_review(review)


APPROVED_INVOICES_URL = "http://127.0.0.1:8000/invoices"
APPROVED_INVOICE_COLUMNS = {
    "database_id": "Database ID",
    "vendor": "Vendor",
    "invoice_number": "Invoice Number",
    "date": "Invoice Date",
    "total": "Total",
    "currency": "Currency",
}

st.header("Approved Invoices")

try:
    with urlopen(APPROVED_INVOICES_URL, timeout=5) as response:
        approved_invoices = json.load(response)
except (HTTPError, OSError):
    st.error("Could not load approved invoices. Check that the FastAPI backend is running.")
except ValueError:
    st.error("The backend returned an invalid approved invoices response.")
else:
    if not isinstance(approved_invoices, list) or not all(
        isinstance(invoice, dict) and APPROVED_INVOICE_COLUMNS.keys() <= invoice.keys()
        for invoice in approved_invoices
    ):
        st.error("The backend returned an invalid approved invoices response.")
    elif not approved_invoices:
        st.info("No approved invoices yet.")
    else:
        headers = st.columns(len(APPROVED_INVOICE_COLUMNS))
        for column, label in zip(headers, APPROVED_INVOICE_COLUMNS.values()):
            column.caption(label)

        for invoice in approved_invoices:
            cells = st.columns(len(APPROVED_INVOICE_COLUMNS))
            for column, key in zip(cells, APPROVED_INVOICE_COLUMNS):
                value = invoice[key]
                column.text(str(value) if value is not None else "Unavailable")


PROCESSING_ANALYTICS_URL = "http://127.0.0.1:8000/metrics/processing"
ANALYTICS_COUNT_ROWS = (
    {
        "total_attempts": "Total Processing Attempts",
        "automatically_approved": "Automatic Approvals",
        "human_approved": "Human Approvals",
        "tracked_pending_reviews": "Tracked Pending Reviews",
    },
    {
        "failed_attempts": "Failed Attempts",
        "duplicate_attempts": "Duplicate Attempts",
        "rejected_attempts": "Rejected Attempts",
    },
)


def is_processing_analytics(analytics):
    if not isinstance(analytics, dict):
        return False
    count_fields = (
        *ANALYTICS_COUNT_ROWS[0], *ANALYTICS_COUNT_ROWS[1],
        "human_review_attempts", "completed_attempts", "approved_attempts", "resolved_attempts",
    )
    if any(type(analytics.get(key)) is not int or analytics[key] < 0 for key in count_fields):
        return False
    for rate_field, denominator in (("human_review_rate", "completed_attempts"), ("approval_rate", "resolved_attempts")):
        if rate_field not in analytics:
            return False
        rate = analytics[rate_field]
        if analytics[denominator] == 0:
            if rate is not None:
                return False
        elif type(rate) not in (int, float) or not 0 <= rate <= 100:
            return False
    return True


def display_processing_rate(column, label, rate, counts):
    column.metric(label, "Unavailable" if rate is None else f"{rate:.1f}%")
    column.caption(counts)


def display_processing_analytics(analytics):
    for labels in ANALYTICS_COUNT_ROWS:
        columns = st.columns(len(labels))
        for column, (key, label) in zip(columns, labels.items()):
            column.metric(label, analytics[key])

    human_review, approval = st.columns(2)
    display_processing_rate(
        human_review, "Human-Review Rate", analytics["human_review_rate"],
        f"{analytics['human_review_attempts']} sent to review / {analytics['completed_attempts']} completed attempts",
    )
    display_processing_rate(
        approval, "Approval Rate Among Resolved Attempts", analytics["approval_rate"],
        f"{analytics['approved_attempts']} approved / {analytics['resolved_attempts']} resolved attempts",
    )


st.header("Processing Analytics")

try:
    with urlopen(PROCESSING_ANALYTICS_URL, timeout=5) as response:
        analytics = json.load(response)
except (HTTPError, OSError):
    st.error("Could not load processing analytics. Check that the FastAPI backend is running.")
except ValueError:
    st.error("The backend returned an invalid processing analytics response.")
else:
    if is_processing_analytics(analytics):
        display_processing_analytics(analytics)
    else:
        st.error("The backend returned an invalid processing analytics response.")


PROCESSING_HISTORY_URL = "http://127.0.0.1:8000/invoices/history"
HISTORY_COLUMNS = {
    "processing_id": "Processing ID",
    "original_filename": "Original Filename",
    "vendor": "Vendor",
    "invoice_number": "Invoice Number",
    "status": "Status",
    "started_at": "Started (UTC)",
    "completed_at": "Completed (UTC)",
}
HISTORY_STATUS_LABELS = {
    "processing": "◌ Processing",
    "approved": "✓ Approved",
    "pending_review": "◷ Pending review",
    "rejected": "✕ Rejected",
    "duplicate": "≡ Duplicate",
    "failed": "! Failed",
}
HISTORY_OPTIONAL_TEXT_FIELDS = (
    "original_filename", "vendor", "invoice_number", "started_at", "completed_at", "processing_error",
)


def is_processing_record(record):
    required_fields = HISTORY_COLUMNS.keys() | {"validation_errors", "processing_error"}
    if not isinstance(record, dict) or not required_fields <= record.keys():
        return False
    if type(record["processing_id"]) is not int or record["processing_id"] < 1:
        return False
    status = record["status"]
    if not isinstance(status, str) or status not in HISTORY_STATUS_LABELS:
        return False
    errors = record["validation_errors"]
    return (
        isinstance(errors, list)
        and all(isinstance(error, str) for error in errors)
        and all(record[key] is None or isinstance(record[key], str) for key in HISTORY_OPTIONAL_TEXT_FIELDS)
    )


def display_processing_history(history):
    headers = st.columns(len(HISTORY_COLUMNS))
    for column, label in zip(headers, HISTORY_COLUMNS.values()):
        column.caption(label)

    for record in history:
        columns = st.columns(len(HISTORY_COLUMNS))
        for column, field in zip(columns, HISTORY_COLUMNS):
            value = record[field]
            if field == "status":
                value = HISTORY_STATUS_LABELS[value]
            column.text(str(value) if value else "Unavailable")

        errors = record["validation_errors"]
        processing_error = record["processing_error"]
        if errors or processing_error:
            with st.expander(f"Details for processing ID {record['processing_id']}"):
                if errors:
                    st.caption("Validation errors")
                    for error in errors:
                        st.text(error)
                if processing_error:
                    st.caption("Processing error")
                    st.text(processing_error)


st.header("Processing History")

try:
    with urlopen(PROCESSING_HISTORY_URL, timeout=5) as response:
        history = json.load(response)
except (HTTPError, OSError):
    st.error("Could not load processing history. Check that the FastAPI backend is running.")
except ValueError:
    st.error("The backend returned an invalid processing history response.")
else:
    if not isinstance(history, list) or not all(is_processing_record(record) for record in history):
        st.error("The backend returned an invalid processing history response.")
    elif not history:
        st.info("No processing attempts yet")
    else:
        display_processing_history(history)
