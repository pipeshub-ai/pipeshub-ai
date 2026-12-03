"""Neo4j and ArangoDB (graph_permissions ``backend`` fixture): re-filing through the REAL Folder connector and the
REAL processor. A .mm and a BUILD.gn an older build filed as FILE (OS mime guess) become CODE_FILE
records on the next sync of unchanged bytes; the store's typed listing then returns them under their new type, and a
third sync re-files nothing. Run with KH_PERM_* pointing at your own stores.
"""
# ruff: noqa: ANN202
from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors, MimeTypes
from app.connectors.sources.local_folder import connector as folder_mod
from app.models.entities import RecordType
from app.modules.parsers.code_parser.lang_config import config_for_extension

from ..processor_harness import build_processor
from ..write_path_support import ORG, _seed_app, _seed_user, _suffix

pytestmark = pytest.mark.integration

FILES = {"a.mm": "@implementation A\n@end\n", "BUILD.gn": "group(\"x\") {}\n", "b.py": "x = 1\n", "d.xml": "<a/>\n"}


def _old_mime(name: str, ext: str | None) -> str:
    if ext is None:
        return MimeTypes.PLAIN_TEXT.value
    named = MimeTypes.__members__.get(ext.upper())
    if named is not None:
        return named.value
    guessed, _ = mimetypes.guess_type(name)
    return guessed or MimeTypes.PLAIN_TEXT.value


def _old_detect(file_name: str) -> str | None:
    _, dot, ext = (file_name or "").rpartition(".")
    cfg = config_for_extension(ext) if dot else None
    return cfg.name if cfg else None


class _Point:
    def __init__(self) -> None:
        self.doc: dict = {}

    async def read_sync_point(self, key) -> dict:
        return dict(self.doc)

    async def update_sync_point(self, key, data, encrypt_fields=None) -> None:
        self.doc.update(data)


class _Rooted(folder_mod.FolderConnector):
    def _resolve_root(self, sync_cfg) -> Path:
        return Path(sync_cfg["root"]).resolve()


async def test_refile_changes_the_stored_type_once(backend, tmp_path) -> None:
    processor, _producer = build_processor(backend.provider, ORG)
    cid = f"refile-{_suffix()}"
    await _seed_app(backend, cid, name="repo", app_type=Connectors.LOCAL_REPO.value, app_group="Local Storage")
    owner = await _seed_user(backend, f"owner-{_suffix()}@example.com")
    await backend.provider.batch_upsert_nodes([{"_key": owner, "userId": f"uid-{owner}"}], "users")
    root = tmp_path / f"r-{_suffix()}"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref\n")
    for rel, text in FILES.items():
        (root / rel).write_text(text)
    cfg = MagicMock()
    cfg.get_config = AsyncMock(side_effect=lambda path, *a, **k: {"sync": {"root": str(root)}})
    c = _Rooted(logging.getLogger("refile"), processor, MagicMock(), cfg, cid, "personal", f"uid-{owner}")
    c.record_sync_point = _Point()
    filed: list[str] = []
    real_new = processor.on_new_records

    async def spy(batch, *a, **k):
        filed.extend(r.record_name for r, _ in batch if r.mime_type != MimeTypes.FOLDER.value)
        return await real_new(batch, *a, **k)
    processor.on_new_records = spy

    async def stored() -> dict:
        return {r.record_name: (getattr(r.record_type, "value", r.record_type), r.mime_type)
                for r in await processor.get_records_by_status(cid, None, limit=200, offset=0)}

    with patch.object(folder_mod, "_mime", _old_mime), patch.object(folder_mod, "detect_language", _old_detect):
        await c.run_sync()
    assert (await stored())["a.mm"][0] == RecordType.FILE.value
    filed.clear()
    await c.run_sync()
    assert sorted(filed) == ["BUILD.gn", "a.mm", "d.xml"], filed
    now = await stored()
    assert now["a.mm"] == (RecordType.CODE_FILE.value, "text/plain"), now
    assert now["BUILD.gn"][0] == RecordType.CODE_FILE.value, now
    assert set(now) >= set(FILES), f"a re-filed record fell out of the typed listing: {now}"
    filed.clear()
    await c.run_sync()
    assert filed == [], f"third sync re-filed: {filed}"
