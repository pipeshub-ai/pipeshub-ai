"""The chat attachment types the registry owns (``chat_max_bytes``), and what Python derives from them."""
from __future__ import annotations

import re
from pathlib import Path

from app.config import file_types
from app.utils.attachment_mime_types import (
    PRESENTATION_MIME_TYPES,
    SUPPORTED_ATTACHMENT_MIME_TYPES,
)

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def test_a_pptx_and_a_ppt_are_chat_attachments_of_up_to_25_megabytes() -> None:
    assert [ft.key for ft in file_types.chat_attachment_types()] == ["pptx", "ppt"]
    caps = file_types.chat_attachment_max_bytes()
    assert caps[PPTX] == caps["application/vnd.ms-powerpoint"] == caps["application/x-mspowerpoint"] == 25 * 1024 * 1024


def test_the_upload_route_accepts_the_registry_s_presentation_types() -> None:
    assert {PPTX, f"{PPTX}+xml", "application/vnd.ms-powerpoint", "application/x-ppt"} <= PRESENTATION_MIME_TYPES
    assert PRESENTATION_MIME_TYPES <= SUPPORTED_ATTACHMENT_MIME_TYPES


def test_the_python_pptx_the_chat_reader_imports_is_in_the_runtime_lock() -> None:
    """The services do not name python-pptx themselves: Docling's PowerPoint backend brings it. The chat reader imports
    it in the query service, so a change that drops it from the lock must fail here, not on the first deck."""
    lock = (Path(file_types.__file__).resolve().parents[2] / "requirements" / "runtime.lock").read_text()

    assert re.search(r"^python-pptx==\d", lock, re.MULTILINE)
    assert re.search(r"^docling==\d", lock, re.MULTILINE)


_REPO = Path(file_types.__file__).resolve().parents[4]


def test_the_composer_accepts_every_registry_chat_type_by_mime_and_extension() -> None:
    """The browser's allowlist is hand-kept (the frontend cannot import the registry): it must name each type."""
    source = (_REPO / "frontend/app/(main)/chat/utils/attachment-file-types.ts").read_text()
    for ft in file_types.chat_attachment_types():
        assert f"'{ft.mimes[0]}'" in source, ft.mimes[0]
        for ext in ft.extensions:
            assert f"'{ext}'" in source, ext
    caps = {ft.chat_max_bytes for ft in file_types.chat_attachment_types()}
    assert caps == {25 * 1024 * 1024}
    assert "PRESENTATION_MAX_BYTES = 25 * 1024 * 1024" in source


def test_both_upload_operations_in_the_spec_list_every_registry_chat_type() -> None:
    import yaml

    spec = yaml.safe_load((_REPO / "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml").read_text())
    operations = {
        op.get("operationId"): op for path in spec["paths"].values() for op in path.values() if isinstance(op, dict)
    }
    for operation_id in ("uploadConversationChatAttachments", "uploadAgentConversationChatAttachments"):
        files = operations[operation_id]["requestBody"]["content"]["multipart/form-data"]["schema"]["properties"]["files"]
        for ft in file_types.chat_attachment_types():
            assert f"`{ft.mimes[0]}`" in files["description"], (operation_id, ft.mimes[0])
