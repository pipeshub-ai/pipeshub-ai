"""Run: python3 -m unittest discover -s scripts -p 'test_notify_github_activity.py'

What .github/scripts/notify_github_activity.py puts into Slack and into the job log.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "notify_github_activity.py"
WEBHOOK_PATH = "/services/T000/B000/dummy-webhook-path"


class RequestException(Exception):
    response = None


def load() -> tuple[types.ModuleType, mock.Mock]:
    """The script, with a stand-in for `requests`: nothing is sent, and the test needs no package."""
    requests = mock.Mock(exceptions=types.SimpleNamespace(RequestException=RequestException))
    spec = importlib.util.spec_from_file_location("notify_github_activity", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"requests": requests}):
        spec.loader.exec_module(module)
    return module, requests


class Notice(unittest.TestCase):
    def setUp(self) -> None:
        module, self.requests = load()
        self.notifier = module.GitHubActivityNotifier("token", f"https://hooks.slack.example{WEBHOOK_PATH}", "owner", "repo")

    def test_profile_text_is_shown_as_written(self) -> None:
        text = "<https://other.example|Sign in> <!channel> R&D"
        user = {"login": "someone", "name": text, "bio": text, "company": text, "location": text, "email": text}
        links = {"website": "https://other.example|Slack>", "linkedin_url": "https://www.linkedin.com/in/someone",
                 "other_social": [{"platform": text, "url": "javascript:x"}]}
        message = self.notifier.format_slack_message(user, "starred", "2026-01-01T00:00:00Z", links)
        # The header is plain text, which Slack does not read as markup.
        shown = json.dumps([b for b in message["blocks"] if b["type"] != "header"], ensure_ascii=False)
        self.assertNotIn("<!channel", shown)
        self.assertNotIn("<https://other.example", shown)
        self.assertNotIn("<javascript:", shown)
        self.assertIn("R&amp;D", shown)
        self.assertIn("<https://github.com/someone|@someone>", shown)
        self.assertIn("<https://www.linkedin.com/in/someone|View Profile>", shown)

    def failed_send(self, error: RequestException) -> str:
        self.requests.post.side_effect = error
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.notifier.send_slack_message({})
        return out.getvalue()

    def test_a_failed_send_prints_the_kind_of_error_only(self) -> None:
        error = RequestException(f"Max retries exceeded with url: {WEBHOOK_PATH}")
        out = self.failed_send(error)
        self.assertIn("RequestException", out)
        self.assertNotIn("dummy-webhook-path", out)
        error.response = types.SimpleNamespace(status_code=404)
        out = self.failed_send(error)
        self.assertIn("HTTP 404", out)
        self.assertNotIn("dummy-webhook-path", out)


if __name__ == "__main__":
    unittest.main()
