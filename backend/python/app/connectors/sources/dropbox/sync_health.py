"""What one Dropbox sync run could not read or store.

A run goes on past a part of Dropbox it cannot read (a member's folder, a shared folder's members, a group), so the
rest still syncs. Two things must then not happen: the run reporting success, and a full sync removing what it did
not reach. This collects those parts so the connector can say both, and tell someone once.

A file whose changed members could not be read or saved again is kept apart: it was listed, its stored access stays,
and it is read again on the next run. It fails the run, but says nothing about what else Dropbox holds, so it stops
no clean-up of other records or people. So is a listed file that is in the trash here, while Dropbox gives no clear
answer about it: it stays hidden, and the cursor waits so the next run lists it again.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.dropbox.errors import error_kind


class DropboxSyncIncomplete(Exception):
    """Raised at the end of a run that skipped part of Dropbox, so the run is recorded as failed."""


class DropboxFilesOwed(DropboxSyncIncomplete, IncompleteSyncError):
    """Raised at the end of a run that read all of Dropbox, but has some files still to read again: it is
    recorded as failed, and a full sync still removes what is gone from Dropbox."""


class DropboxAuthFailed(Exception):
    """Dropbox refused the connector's credentials: nothing can be read until someone reconnects it."""

    log_error_class = "auth_expired"


@dataclass
class SyncHealth:
    problems: list[str] = field(default_factory=list)
    # File id -> why it is still to be read again after a sharing change: people removed from it may keep their access
    # until then.
    owed_files: dict[str, str] = field(default_factory=dict)
    # File id -> the kind of error, for listed files that stay in the trash until Dropbox answers clearly about them.
    unchecked: dict[str, str] = field(default_factory=dict)
    # Counts every unclear answer, also a second one about the same file: each holds the cursor of the page it was for.
    unclear_answers: int = 0
    auth_error: str | None = None
    # Folders listed again from the start because Dropbox reset their cursor.
    relisted: list[str] = field(default_factory=list)

    def skipped(self, what: str, error: object) -> None:
        # Both end up on DropboxSyncIncomplete, whose text is logged, and in the owner's notice: an error's own text can
        # quote a member's email, so an exception is named by its type (callers pass error_kind for a response's error).
        self.problems.append(f"{what}: {type(error).__name__ if isinstance(error, BaseException) else error}")

    def owe_file_since(self, problems_before: int, file_id: str) -> None:
        """The problems noted since came from reading this one file again, so they are the file's, not the run's."""
        self.owed_files[file_id] = "; ".join(self.problems[problems_before:])
        del self.problems[problems_before:]

    def not_checked(self, file_id: str, error: object) -> None:
        """Dropbox gave no clear answer about a file in the trash that it lists."""
        self.unchecked[file_id] = error_kind(error)
        self.unclear_answers += 1

    def auth_failed(self, error: object) -> None:
        if self.auth_error is None:
            self.auth_error = str(error)

    @property
    def source_read(self) -> bool:
        """Whether every part of Dropbox was read, so what was not found is gone."""
        return not self.problems and self.auth_error is None

    @property
    def complete(self) -> bool:
        """Whether nothing is left to do."""
        return self.source_read and not self.owed_files and not self.unchecked

    def summary(self, limit: int = 5) -> str:
        parts = self.problems + [f"sharing change of file {file_id}: {why}" for file_id, why in self.owed_files.items()]
        parts += [f"file {file_id} in the trash: {why}" for file_id, why in self.unchecked.items()]
        shown = "; ".join(parts[:limit])
        more = len(parts) - limit
        return shown + (f"; and {more} more" if more > 0 else "")

    def raise_if_incomplete(self) -> None:
        if self.auth_error is not None:
            # The kind only: the stored text (read by the owner's notice for a missing scope) can quote an email.
            raise DropboxAuthFailed(f"Dropbox refused the connector's credentials: {error_kind(self.auth_error)}")
        if self.problems:
            raise DropboxSyncIncomplete(
                f"Dropbox sync skipped {len(self.problems) + len(self.owed_files) + len(self.unchecked)} part(s) of the source: {self.summary()}"
            )
        if self.owed_files or self.unchecked:
            raise DropboxFilesOwed(
                f"Dropbox sync has {len(self.owed_files) + len(self.unchecked)} file(s) to read again: {self.summary()}"
            )
