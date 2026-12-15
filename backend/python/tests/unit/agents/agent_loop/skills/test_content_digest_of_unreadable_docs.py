"""A stored skill with no content a run could pin is left out of the run, never a failed run definition.

`GraphSkillSource.content_digest` reads metadata only. A document whose SKILL.md is not text, or whose file columns
cannot be paired up, has nothing to pin: the digest is None, as for a skill with no valid content.
"""

from __future__ import annotations

from typing import Any

from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
from harness_core.skills import SkillRef

_KEY = "org-1_deck"
_MD = "---\nname: deck\ndescription: Builds decks from our template\n---\nUse the template.\n"


class _OneDocGraph:
    """Serves one skill document under its key; no version history."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = {"_key": _KEY, "orgId": "org-1", "name": "deck", "version": "1.0.0", **doc}

    async def get_document(
        self, key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False,
    ) -> dict | None:
        return dict(self._doc) if key == _KEY else None

    async def get_nodes_by_filters(self, *_args: object, **_kwargs: object) -> list[dict]:
        return []


async def _digest(doc: dict[str, Any]) -> str | None:
    return await GraphSkillSource(_OneDocGraph(doc)).content_digest("org-1", SkillRef("deck", "1.0.0"))  # type: ignore[arg-type]


async def test_a_readable_skill_has_a_digest() -> None:
    assert await _digest({"content": _MD, "resourcePaths": [], "resourceContents": []})


async def test_a_skill_md_that_is_not_text_has_none() -> None:
    assert await _digest({"content": {"not": "text"}}) is None


async def test_file_columns_that_cannot_be_paired_up_have_none() -> None:
    misaligned = {
        "content": _MD,
        "resourcePaths": ["a.md", "b.md"],
        "resourceDocIds": ["d1"],
        "resourceSizes": [1],
        "resourceSha256": ["0" * 64],
        "resourceContentTypes": ["text/plain; charset=utf-8"],
        "resourceContents": [],
    }
    assert await _digest(misaligned) is None
