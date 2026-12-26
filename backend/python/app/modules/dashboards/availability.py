"""Whether this build serves dashboards: a constant in code, so nothing an install sets can turn on a half-built feature."""

from __future__ import annotations

from typing import Final

DASHBOARDS_AVAILABLE: Final[bool] = False

__all__ = ["DASHBOARDS_AVAILABLE"]
