"""Which users can still act: an owner who was removed (``isActive`` false) or deactivated (``isDisabled`` true) manages nothing.

A missing field reads as active: nodes written before these fields carry neither. Neither rule is ever null.
PostgreSQL writes the same rule into its statements, which are literals.
"""

from __future__ import annotations


def cypher_active_user(var: str) -> str:
    return f"(coalesce({var}.isActive, true) <> false AND coalesce({var}.isDisabled, false) <> true)"


def aql_active_user(var: str) -> str:
    """False for a user that is gone (``DOCUMENT`` answered null)."""
    return f"({var} != null AND {var}.isActive != false AND {var}.isDisabled != true)"
