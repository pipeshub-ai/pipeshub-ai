"""What one SharePoint sync run could not read or store.

A run goes on past a part of the source it cannot read (a site, a library, a permission list), so the rest
still syncs. Two things must then not happen: the run reporting success, and a full sync removing the
records it did not reach. This collects those parts so the connector can say both.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.utils.error_class import classify_error, mark_error


class SharePointSyncIncomplete(Exception):
    """Raised at the end of a run that skipped part of the source, so the run is recorded as failed."""


@dataclass
class SyncHealth:
    problems: list[str] = field(default_factory=list)
    # The class of the first part the source refused or failed, or "internal" once one failed in our own code.
    error_class: str | None = None

    def skipped(self, what: str, error: object, *, source: bool = False, cause: BaseException | None = None) -> None:
        """``error``: the exception, or a reason as text. A text reason counts as our own failure unless ``cause`` is
        the exception behind it (its class is taken) or ``source`` says the source's answer was the problem (a read
        that failed and was logged where it did, or a listing that came back cut or empty)."""
        self.problems.append(f"{what}: {error}")
        if cause is None and isinstance(error, BaseException):
            cause = error
        self._take(classify_error(cause) if cause is not None else ("unavailable" if source else "internal"))

    def note(self, error: BaseException) -> None:
        """A failure a reader turned into "unreadable" (None) before the part was skipped: the run takes its class, so
        a store failure behind a SharePoint read stays ours. Records no part on its own."""
        self._take(classify_error(error))

    def _take(self, cls: str) -> None:
        if self.error_class != "internal" and (self.error_class is None or cls == "internal"):
            self.error_class = cls

    @property
    def complete(self) -> bool:
        return not self.problems

    def summary(self, limit: int = 5) -> str:
        shown = "; ".join(self.problems[:limit])
        more = len(self.problems) - limit
        return shown + (f"; and {more} more" if more > 0 else "")

    def raise_if_incomplete(self) -> None:
        if self.problems:
            exc = SharePointSyncIncomplete(
                f"SharePoint sync skipped {len(self.problems)} part(s) of the source: {self.summary()}"
            )
            # sync_run.end is then an ERROR only when a skipped part failed in our own code.
            mark_error(exc, self.error_class or "unavailable")
            raise exc
