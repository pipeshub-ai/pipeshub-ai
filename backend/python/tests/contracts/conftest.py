"""Fixtures shared by the contract tests."""

from tests.support.fixed_read_time import fixed_read_time  # noqa: F401  (autouse)
from tests.support.journal_history import (
    journal_history_check,  # noqa: F401  (autouse: JRN-22)
)
