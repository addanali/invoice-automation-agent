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
ANALYTICS_PATH = "/metrics/processing"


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
            ANALYTICS_PATH: self._analytics(),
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

    def _analytics(self, **fields):
        return {
            "total_attempts": 0, "completed_attempts": 0, "resolved_attempts": 0, "approved_attempts": 0,
            "automatically_approved": 0, "human_approved": 0, "tracked_pending_reviews": 0, "failed_attempts": 0,
            "duplicate_attempts": 0, "rejected_attempts": 0, "human_review_attempts": 0,
            "human_review_rate": None, "approval_rate": None, **fields,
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
            "Pending Reviews", "Approved Invoices", "Processing Analytics", "Processing History",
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
                self.assertEqual([metric.label for metric in dashboard.metric[:4]], [
                    "Saved invoices", "Pending reviews", "Approved reviews", "Rejected reviews",
                ])
                self.assertIn("Total Processing Attempts", [metric.label for metric in dashboard.metric])
                self.assertIsNotNone(dashboard.button(key="approve-12"))
                self.assertIsNotNone(dashboard.button(key="reject-12"))
                self.assertIn("Approved Supplier", [element.value for element in dashboard.text])

    def test_analytics_format_rates_and_show_counts(self):
        self.responses[ANALYTICS_PATH] = self._analytics(
            total_attempts=8, completed_attempts=7, resolved_attempts=6, approved_attempts=2,
            automatically_approved=1, human_approved=1, tracked_pending_reviews=1, failed_attempts=1,
            duplicate_attempts=1, rejected_attempts=2, human_review_attempts=3,
            human_review_rate=300 / 7, approval_rate=200 / 6,
        )

        dashboard = self._run()

        self.assertEqual({metric.label: metric.value for metric in dashboard.metric[4:]}, {
            "Total Processing Attempts": "8", "Automatic Approvals": "1", "Human Approvals": "1",
            "Tracked Pending Reviews": "1", "Failed Attempts": "1", "Duplicate Attempts": "1", "Rejected Attempts": "2",
            "Human-Review Rate": "42.9%", "Approval Rate Among Resolved Attempts": "33.3%",
        })
        captions = [caption.value for caption in dashboard.caption]
        self.assertIn("3 sent to review / 7 completed attempts", captions)
        self.assertIn("2 approved / 6 resolved attempts", captions)
        self.urlopen.assert_any_call(f"{BACKEND_URL}{ANALYTICS_PATH}", timeout=5)

    def test_analytics_distinguish_unavailable_and_zero_percent(self):
        dashboard = self._run()
        self.assertEqual([metric.value for metric in dashboard.metric[-2:]], ["Unavailable", "Unavailable"])
        self.assertIn("0 approved / 0 resolved attempts", [caption.value for caption in dashboard.caption])

        self.responses[ANALYTICS_PATH] = self._analytics(
            total_attempts=1, completed_attempts=1, resolved_attempts=1, failed_attempts=1,
            human_review_rate=0.0, approval_rate=0.0,
        )
        dashboard.run()

        self.assertFalse(dashboard.exception)
        self.assertEqual([metric.value for metric in dashboard.metric[-2:]], ["0.0%", "0.0%"])
        self.assertIn("0 sent to review / 1 completed attempts", [caption.value for caption in dashboard.caption])

    def test_analytics_failures_are_local_to_analytics_section(self):
        unavailable = "Could not load processing analytics. Check that the FastAPI backend is running."
        invalid = "The backend returned an invalid processing analytics response."
        self.responses[HISTORY_PATH] = [self._record(13, original_filename="still visible.pdf")]
        for payload, message in (
            (HTTPError(f"{BACKEND_URL}{ANALYTICS_PATH}", 500, "Private details", {}, None), unavailable),
            (TimeoutError("Private details"), unavailable),
            (b"invalid json", invalid),
            (self._analytics(human_review_rate=False), invalid),
        ):
            with self.subTest(payload=payload):
                self.responses[ANALYTICS_PATH] = payload
                dashboard = self._run()

                self.assertEqual([element.value for element in dashboard.error], [message])
                self.assertEqual([metric.label for metric in dashboard.metric], [
                    "Saved invoices", "Pending reviews", "Approved reviews", "Rejected reviews",
                ])
                self.assertIsNotNone(dashboard.button(key="approve-12"))
                self.assertIsNotNone(dashboard.button(key="reject-12"))
                text = [element.value for element in dashboard.text]
                self.assertIn("Approved Supplier", text)
                self.assertIn("still visible.pdf", text)

    def test_review_decisions_refetch_history_and_analytics(self):
        pending_reviews = self.responses["/reviews/pending"]
        for action, status, label in (("approve", "approved", "✓ Approved"), ("reject", "rejected", "✕ Rejected")):
            with self.subTest(action=action):
                self.responses["/reviews/pending"] = pending_reviews
                self.responses[HISTORY_PATH] = [self._record(1, status="pending_review")]
                self.responses[ANALYTICS_PATH] = self._analytics(
                    total_attempts=1, completed_attempts=1, tracked_pending_reviews=1,
                    human_review_attempts=1, human_review_rate=100.0,
                )

                def respond(url, timeout):
                    if isinstance(url, Request):
                        self.assertEqual(url.full_url, f"{BACKEND_URL}/reviews/12/{action}")
                        self.assertEqual(url.get_method(), "POST")
                        self.responses["/reviews/pending"] = []
                        self.responses[HISTORY_PATH] = [self._record(1, status=status)]
                        approved = int(action == "approve")
                        self.responses[ANALYTICS_PATH] = self._analytics(
                            total_attempts=1, completed_attempts=1, resolved_attempts=1,
                            approved_attempts=approved, human_approved=approved, rejected_attempts=1 - approved,
                            human_review_attempts=1, human_review_rate=100.0, approval_rate=100.0 * approved,
                        )
                        return BytesIO(b'{"message": "Review decided.", "database_id": 8}')
                    return self._mock_urlopen(url, timeout)

                self.urlopen.side_effect = respond
                dashboard = self._run()
                self.assertIn("◷ Pending review", [element.value for element in dashboard.text])
                self.assertEqual(dashboard.metric[-1].value, "Unavailable")

                dashboard.button(key=f"{action}-12").click().run()

                self.assertFalse(dashboard.exception)
                self.assertFalse(dashboard.error)
                self.assertIn(label, [element.value for element in dashboard.text])
                self.assertIn("No pending reviews.", [element.value for element in dashboard.info])
                analytics = {metric.label: metric.value for metric in dashboard.metric}
                self.assertEqual(analytics["Tracked Pending Reviews"], "0")
                self.assertEqual(analytics["Human-Review Rate"], "100.0%")
                self.assertEqual(analytics["Approval Rate Among Resolved Attempts"], "100.0%" if action == "approve" else "0.0%")
