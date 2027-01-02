"""The kinds of artifacts are written out in four places; a kind left out of one is refused or shown without a name there."""

from __future__ import annotations

import re
from pathlib import Path

from app.models.entities import ArtifactType
from app.services.artifact_registry.gallery import ALLOWED_GALLERY_ARTIFACT_TYPES

REPO = Path(__file__).resolve().parents[6]
NODE = REPO / "backend/nodejs/apps/src/modules"
# Kinds the page offers no filter for yet.
NOT_ON_THE_PAGE = {ArtifactType.DASHBOARD_SNAPSHOT.value}


def _listed_in(path: Path) -> set[str]:
    found = re.search(r"GALLERY_ARTIFACT_TYPES = \[(.*?)\]", path.read_text(encoding="utf-8"), re.DOTALL)
    assert found is not None, path
    return set(re.findall(r"'([A-Z_]+)'", found[1]))


def test_every_place_knows_every_kind() -> None:
    kinds = {t.value for t in ArtifactType} - {ArtifactType.TOOL_RESULT.value}
    spec = (NODE / "api-docs/pipeshub-openapi.yaml").read_text(encoding="utf-8")
    patterns = re.findall(r"\(\?:(CODE_OUTPUT\|[A-Z_|]+)\)", spec)
    assert set(ALLOWED_GALLERY_ARTIFACT_TYPES) == kinds
    assert _listed_in(NODE / "artifacts/validators/artifacts.validators.ts") == kinds
    assert len(patterns) == 2
    assert all(set(p.split("|")) == kinds for p in patterns)
    assert _listed_in(REPO / "frontend/app/(main)/artifacts/types.ts") == kinds - NOT_ON_THE_PAGE
