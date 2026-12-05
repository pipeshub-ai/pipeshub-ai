"""SharePoint's combined certificate file is named and marked for the temp sweep, and cleanup removes the file and its marker."""

import inspect
import logging
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.microsoft.sharepoint_online import connector as sharepoint
from app.utils.temp_sweep import (
    MARKER_SUFFIX,
    SHAREPOINT_PEM_PREFIX,
    owned_named_tempfile,
)


def test_the_certificate_file_is_created_with_the_swept_prefix_and_a_marker() -> None:
    source = inspect.getsource(sharepoint)
    assert "owned_named_tempfile(prefix=SHAREPOINT_PEM_PREFIX, suffix='.pem')" in source
    assert "NamedTemporaryFile" not in source


async def test_cleanup_removes_the_certificate_and_its_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    handle = owned_named_tempfile(prefix=SHAREPOINT_PEM_PREFIX, suffix=".pem")
    handle.write("pem")
    handle.close()
    assert Path(handle.name).name.startswith("pipeshub-sp-")
    assert os.path.exists(handle.name + MARKER_SUFFIX)

    c = object.__new__(sharepoint.SharePointConnector)
    c.logger = logging.getLogger("test.sharepoint.pem")
    c.credential = AsyncMock()
    c.client = None
    c.msgraph_client = None
    c.site_cache = {}
    c.certificate_path = handle.name
    await c.cleanup()

    assert list(tmp_path.iterdir()) == []
