"""Typed refusals of artifact publication. Each carries a stable ``reason_code`` for logs."""

from __future__ import annotations


class ArtifactPublishRefused(Exception):
    reason_code: str = "artifact_publish_refused"


class ArtifactVersionConflict(ArtifactPublishRefused):
    """The artifact moved past the version the writer started from; nothing was overwritten."""

    reason_code = "artifact_version_conflict"

    def __init__(self, artifact_id: str, *, expected: int | None, current: int | None) -> None:
        """``None``: the registry raced past its own bounded retry, versions not known."""
        super().__init__(f"artifact {artifact_id} is at version {current}, expected {expected}")
        self.artifact_id = artifact_id
        self.expected = expected
        self.current = current


class ArtifactTooLarge(ArtifactPublishRefused):
    reason_code = "artifact_too_large"


class ArtifactNotStorable(ArtifactPublishRefused):
    """The blob store refused this content (a file type it does not take, a malformed upload): skip the file."""

    reason_code = "artifact_not_storable"


class ArtifactNotFinished(Exception):
    """The version is stored, but what completes it (its lifecycle, what it was made from) is not: publishing the same
    output again completes it, while the file still holds this content. A version put back by a discard is not completed
    by another discard. Until then only the file's owner is shown the version."""

    reason_code = "artifact_not_finished"


class ArtifactNotReadable(ArtifactNotStorable):
    """What is stored of it could not be read just now: nothing was written, and nothing is known to be gone."""


class ArtifactNotWritable(ArtifactPublishRefused):
    """Missing, of another tenant, or not writable by the run's actor (indistinguishable on purpose)."""

    reason_code = "artifact_not_writable"


class ArtifactOfAnotherTurn(ArtifactNotWritable):
    """Writable, but another turn wrote to it last and this run is kept to its own files."""


__all__ = [
    "ArtifactNotFinished",
    "ArtifactNotReadable",
    "ArtifactNotStorable",
    "ArtifactNotWritable",
    "ArtifactOfAnotherTurn",
    "ArtifactPublishRefused",
    "ArtifactTooLarge",
    "ArtifactVersionConflict",
]
