from io import BytesIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from streamlit.testing.v1 import AppTest


DASHBOARD_PATH = Path(__file__).resolve().parents[1] / "app" / "dashboard.py"
BACKEND_URL = "http://127.0.0.1:8000"
HISTORY_PATH = "/invoices/history"


class ProcessingHistoryDashboardTest(unittest.TestCase):
    def setUp(self):
        self.responses = {
            "/metrics": {"total_saved_invoices": 1, "pending_reviews": 1, "approved_reviews": 0, "rejected_reviews": 0},
            "/reviews/pending": [{
                "review_id": 12, "invoice": {"vendor": "Pending Supplier"},
                "errors": ["Check amount"], "warnings": [], "status": "pending",
            }],
            "/invoices": [{
                "database_id": 8, "vendor": "Approved Supplier", "invoice_number": "INV-8",
                "date": "2025-01-01", "total": 10, "currency": "USD",
            }],
            HISTORY_PATH: [],
        }
        self.urlopen = self.enterContext(patch("urllib.request.urlopen", side_effect=self._mock_urlopen))

    def _mock_urlopen(self, url, timeout):
        self.assertEqual(timeout, 5)
        path = (url.full_url if isinstance(url, Request) else url).removeprefix(BACKEND_URL)
        payload = self.responses[path]
        if isinstance(payload, Exception):
            raise payload
        return BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8"))

    def _record(self, processing_id, **fields):
        return {
            "processing_id": processing_id, "original_filename": None, "vendor": None, "invoice_number": None,
            "status": "processing", "validation_errors": [], "processing_error": None,
            "started_at": "2025-01-01 01:00:00", "completed_at": None, **fields,
        }

    def _run(self):
        dashboard = AppTest.from_file(DASHBOARD_PATH).run()
        self.assertFalse(dashboard.exception)
        return dashboard

    def test_preserves_history_order_and_shows_all_status_labels(self):
        statuses = {
            "failed": "! Failed", "duplicate": "≡ Duplicate", "rejected": "✕ Rejected",
            "pending_review": "◷ Pending review", "approved": "✓ Approved", "processing": "◌ Processing",
        }
        processing_ids = [3, 7, 5, 6, 2, 1]
        self.responses[HISTORY_PATH] = [
            self._record(processing_id, status=status, started_at=f"2025-01-01 01:00:0{6 - index}")
            for index, (processing_id, status) in enumerate(zip(processing_ids, statuses))
        ]

        dashboard = self._run()

        self.assertEqual([header.value for header in dashboard.header], [
            "Pending Reviews", "Approved Invoices", "Processing History",
        ])
        text = [element.value for element in dashboard.text]
        ids = [str(processing_id) for processing_id in processing_ids]
        labels = list(statuses.values())
        self.assertEqual([value for value in text if value in ids], ids)
        self.assertEqual([value for value in text if value in labels], labels)
        self.urlopen.assert_any_call(f"{BACKEND_URL}{HISTORY_PATH}", timeout=5)

    def test_displays_optional_values_and_errors_as_plain_text(self):
        self.responses[HISTORY_PATH] = [
            self._record(2, started_at=None),
            self._record(
                1, status="failed", original_filename="<invoice>.pdf", vendor="**Example**", invoice_number="INV-1",
                completed_at="2025-01-01 01:00:01", validation_errors=["<check total>"],
                processing_error="Could not submit the **invoice** for review.",
            ),
        ]

        dashboard = self._run()

        captions = [element.value for element in dashboard.caption]
        self.assertIn("Started (UTC)", captions)
        self.assertIn("Completed (UTC)", captions)
        expected = [
            "2", "Unavailable", "Unavailable", "Unavailable", "◌ Processing", "Unavailable", "Unavailable",
            "1", "<invoice>.pdf", "**Example**", "INV-1", "! Failed", "2025-01-01 01:00:00", "2025-01-01 01:00:01",
            "<check total>", "Could not submit the **invoice** for review.",
        ]
        self.assertEqual([element.value for element in dashboard.text][-len(expected):], expected)
        details, = [block for block in dashboard.expander if block.label.startswith("Details for processing ID")]
        self.assertEqual(details.label, "Details for processing ID 1")
        self.assertEqual([element.value for element in details.text], [
            "<check total>", "Could not submit the **invoice** for review.",
        ])

    def test_shows_empty_history_message(self):
        dashboard = self._run()

        self.assertEqual([element.value for element in dashboard.info], ["No processing attempts yet"])
        self.assertFalse(dashboard.error)

    def test_history_failures_are_local_to_history_section(self):
        unavailable = "Could not load processing history. Check that the FastAPI backend is running."
        invalid = "The backend returned an invalid processing history response."
        cases = (
            (HTTPError(f"{BACKEND_URL}{HISTORY_PATH}", 500, "Private details", {}, None), unavailable),
            (TimeoutError("Private details"), unavailable),
            (b"invalid json", invalid),
            ({"history": []}, invalid),
            ([self._record(1, status=[])], invalid),
            ([self._record(1, validation_errors="Not a list")], invalid),
        )
        for payload, message in cases:
            with self.subTest(payload=payload):
                self.responses[HISTORY_PATH] = payload
                dashboard = self._run()

                self.assertEqual([element.value for element in dashboard.error], [message])
                self.assertEqual([metric.label for metric in dashboard.metric], [
                    "Saved invoices", "Pending reviews", "Approved reviews", "Rejected reviews",
                ])
                self.assertIsNotNone(dashboard.button(key="approve-12"))
                self.assertIsNotNone(dashboard.button(key="reject-12"))
                self.assertIn("Approved Supplier", [element.value for element in dashboard.text])

    def test_review_decisions_refetch_history(self):
        pending_reviews = self.responses["/reviews/pending"]
        for action, status, label in (("approve", "approved", "✓ Approved"), ("reject", "rejected", "✕ Rejected")):
            with self.subTest(action=action):
                self.responses["/reviews/pending"] = pending_reviews
                self.responses[HISTORY_PATH] = [self._record(1, status="pending_review")]

                def respond(url, timeout):
                    if isinstance(url, Request):
                        self.assertEqual(url.full_url, f"{BACKEND_URL}/reviews/12/{action}")
                        self.assertEqual(url.get_method(), "POST")
                        self.responses["/reviews/pending"] = []
                        self.responses[HISTORY_PATH] = [self._record(1, status=status)]
                        return BytesIO(b'{"message": "Review decided.", "database_id": 8}')
                    return self._mock_urlopen(url, timeout)

                self.urlopen.side_effect = respond
                dashboard = self._run()
                self.assertIn("◷ Pending review", [element.value for element in dashboard.text])

                dashboard.button(key=f"{action}-12").click().run()

                self.assertFalse(dashboard.exception)
                self.assertFalse(dashboard.error)
                self.assertIn(label, [element.value for element in dashboard.text])
                self.assertIn("No pending reviews.", [element.value for element in dashboard.info])
