"""The exact n-gram field of a canonical line: the seam where its schema goes once V0.4-e has measured its size.

Design 3.4 (the grep contract): each entry holds its canonical line in an exact field memory owns, trigrams for spaced
scripts and bigrams for scripts without word spacing, and grep finds candidates from a pattern's required literals. Its
size (about one posting per character per entry) is measured on the four stores in V0.4-e before the schema is fixed;
the fallback keeps the field on claims and ``user`` parts only.

``ExactField`` is what the projector asks for that field. ``CanonicalLineOnly`` (the binding today) adds no field: the
canonical line is stored as the point's text (``page_content``) and nothing else. Binding a measured schema is one class
that returns its postings from ``fields``, plus its payload index in ``memory_fields.MEMORY_PAYLOAD_INDEXES`` (Redis
refuses a filter on a field its index lacks; pgvector would promote it like ``ownerId``).
"""

from __future__ import annotations

from typing import Protocol


class ExactField(Protocol):
    def fields(self, canonical_line: str) -> dict[str, object]:
        """Extra ``metadata`` keys carrying the line's exact field."""
        ...


class CanonicalLineOnly:
    """No exact field yet: the canonical line is the point's text, searchable only by its vector."""

    def fields(self, canonical_line: str) -> dict[str, object]:
        return {}
