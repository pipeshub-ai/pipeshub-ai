"""What an extension may add to record rows: filter keys, columns, and the Python filters and columns that serve them.

The rows engine (``engine.py``) validates a request against these, reads the fields they name with every row, and
asks them to narrow the rows and fill their columns. The default adds nothing: a key or column it does not name is
refused as unknown, so a build without an extension never names one.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class RowsFilterOff(Exception):
    """A filter key the request asked for cannot be applied for this organization right now. The answer is one fixed
    text, the same for every reader of the organization; the filter is never dropped silently."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


@dataclass(frozen=True)
class Preflight:
    """What the extension decided before any record is read."""

    #: Asked columns that cannot be filled for this organization right now (shown as ``columnsUnavailable``).
    columns_unavailable: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowsExtras:
    """An extension's own part of one request: its filter values and columns, as the request gave them."""

    filters: Mapping[str, Any] = field(default_factory=dict)
    columns: tuple[str, ...] = ()


class RecordRowsExt(Protocol):
    def filter_keys(self) -> frozenset[str]:
        """Extra keys ``filters`` may carry."""
        ...

    def column_prefixes(self) -> frozenset[str]:
        """Extra columns: a name equal to one of these, or starting with one that ends in ``:``."""
        ...

    def validate(self, extras: RowsExtras) -> str | None:
        """Why the extension's own filter values or columns are malformed, or None."""
        ...

    async def preflight(self, config_service: Any, org_id: str, extras: RowsExtras) -> Preflight:  # noqa: ANN401
        """Settings the extras depend on. Raises ``RowsFilterOff`` when an asked filter cannot run; a settings read that
        fails raises (the request answers unavailable)."""
        ...

    def projection_fields(self, extras: RowsExtras) -> frozenset[str]:
        """The stored record fields ``admit`` and ``columns`` read: the engine keeps them on each row it hands over, and
        nothing else beyond the asked shared columns."""
        ...

    def admit(self, rows: Sequence[Mapping[str, Any]], extras: RowsExtras) -> list[Mapping[str, Any]]:
        """The rows the extension's filters keep. Only narrows."""
        ...

    def columns(self, rows: Sequence[Mapping[str, Any]], extras: RowsExtras) -> dict[str, dict[str, Any]]:
        """The extension's column values (and group keys) per row id, from the row's own fields only."""
        ...


class NoRowsExt:
    """No extra filter keys or columns."""

    def filter_keys(self) -> frozenset[str]:
        return frozenset()

    def column_prefixes(self) -> frozenset[str]:
        return frozenset()

    def validate(self, extras: RowsExtras) -> str | None:
        return None

    async def preflight(self, config_service: Any, org_id: str, extras: RowsExtras) -> Preflight:  # noqa: ANN401
        return Preflight()

    def projection_fields(self, extras: RowsExtras) -> frozenset[str]:
        return frozenset()

    def admit(self, rows: Sequence[Mapping[str, Any]], extras: RowsExtras) -> list[Mapping[str, Any]]:
        return list(rows)

    def columns(self, rows: Sequence[Mapping[str, Any]], extras: RowsExtras) -> dict[str, dict[str, Any]]:
        return {}


NO_ROWS_EXT = NoRowsExt()
