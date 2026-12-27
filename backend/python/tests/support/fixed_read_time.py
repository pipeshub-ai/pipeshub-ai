"""A fixed read time for runs whose output is compared with a golden or with another run."""

import pytest


@pytest.fixture(autouse=True)
def fixed_read_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # A citation's fetchedAt is the wall clock at the read. The legacy goldens hold every clock as `<timestamp>`, so the
    # durable journals and the run-against-run comparisons read that placeholder too, the same on every run.
    monkeypatch.setattr("app.utils.citation_fields.read_time", lambda: "<timestamp>")
