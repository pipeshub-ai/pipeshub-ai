"""The lanes read Node's log lines (run: python3 -m unittest discover -s scripts -p 'test_e2e_node_log.py').

Node's logger moves a known field of the right type (``reason``, ``org_id``) out of ``metadata`` into the line's
``| k=v`` suffix, so a reader of the metadata alone found no ``reason`` on ``admission.legacy`` and every legacy row
of the options matrix (integration-tests/harness/e2e) failed with "Node logged None".
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "integration-tests" / "harness" / "e2e"))

from node_log import fields_of, message_of, record_at

LEGACY = [
    (
        "2026-11-29 10:21:18,487 - Enterprise Search Service - INFO - [req:qa6-pw-079-send-09e0a62c thr:0] "
        "[admission-log.js:38] - admission.legacy | org_id=6b0bfb41a4be8c72f8fd1de4 user_id=6b0bfb41a4be8c72f8fd1de5 "
        "reason=infrastructure_unavailable"
    ),
    "metadata: {",
    '  "event": "admission.legacy",',
    '  "via": "session",',
    '  "assistant": true,',
    '  "requestId": "qa6-pw-079-send-09e0a62c"',
    "}",
    "2026-11-29 10:21:18,519 - HttpAccess - INFO - [req:anon-1 thr:0] [access-log.middleware.js:117] - http.request.end",
]


class NodeLog(unittest.TestCase):
    def test_a_field_moved_to_the_suffix_is_read(self) -> None:
        record = record_at(LEGACY, 0)
        self.assertEqual(record["message"], "admission.legacy")
        self.assertEqual(record["reason"], "infrastructure_unavailable")
        self.assertEqual(record["event"], "admission.legacy")
        self.assertIs(record["assistant"], True)
        self.assertEqual(record["org_id"], "6b0bfb41a4be8c72f8fd1de4")

    def test_the_message_is_the_event_without_its_fields(self) -> None:
        self.assertEqual(message_of(LEGACY[0]), "admission.legacy")
        self.assertEqual(message_of(LEGACY[-1]), "http.request.end")
        self.assertEqual(record_at(LEGACY, len(LEGACY) - 1), {"message": "http.request.end"})

    def test_a_quoted_value_keeps_its_spaces_and_a_dash(self) -> None:
        line = '2026 - Svc - INFO - [req:r thr:0] [x.js:1] - upstream.call.end | route="a - b c" status=503'
        self.assertEqual(message_of(line), "upstream.call.end")
        self.assertEqual(fields_of(line), {"route": "a - b c", "status": "503"})

    def test_metadata_wins_over_the_suffix(self) -> None:
        lines = ["t - S - INFO - [req:r thr:0] [x.js:1] - e | reason=a", "metadata: {", '  "reason": "b"', "}"]
        self.assertEqual(record_at(lines, 0)["reason"], "b")


if __name__ == "__main__":
    unittest.main()
