"""PowerPoint decks (.pptx and .ppt) attached to a chat message, through Node's public upload route.

`POST /api/v1/conversations/attachments/upload`, then a chat turn that carries the attachment.

For each format the deck is built here with python-pptx (the .ppt by the stack's own LibreOffice, in the app
container), uploaded, and checked against the OpenAPI contract; a chat turn then asks for a sentence only the deck's
speaker notes hold and a value only one table cell holds. A second user can neither delete the attachment nor get its
content by naming it in a turn of their own. While a large deck is being read, the second user's own small upload
still answers promptly: decks are read in a worker pool of their own.

Needs a running stack and the chat model the harness seeds (``reasoning_multimodal_llm_model``); the stack's image
must carry LibreOffice for the .ppt case (the one built from ``Dockerfile`` does).
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import requests

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_ROOT = Path(__file__).resolve().parents[3]
_RV_HELPER = _ROOT / "response-validation" / "helper"
for _p in (_ROOT, _RV_HELPER):
    s = str(_p)
    if s not in sys.path:
        sys.path.insert(0, s)

from ai_models_setup import SeededAIModel
from helper.blob_store import BlobStoreProbe
from helper.clients.conversations_client import ConversationsClient
from helper.pipeshub_client import PipeshubClient
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, create_second_user, delete_second_user
from openapi_schema_validator import assert_response_matches_openapi_operation

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PPT = "application/vnd.ms-powerpoint"
NOTE_SENTINEL = "MAGENTA-HERON-4471"
CELL_SENTINEL = "TANGERINE-8820"
UPLOAD_PATH = "/api/v1/conversations/attachments/upload"
# A small upload that is not a deck must still answer this fast while a large deck is being read.
OTHER_UPLOAD_BOUND_S = 20.0


def _deck(slides: int = 3, pictures: int = 0) -> bytes:
    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    for k in range(1, slides + 1):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Quarterly plan, part {k}"
        if k == 2:
            table = slide.shapes.add_table(2, 2, Inches(1), Inches(1.5), Inches(5), Inches(1)).table
            for c, header in enumerate(("Region", "Budget code")):
                table.cell(0, c).text = header
            table.cell(1, 0).text = "North"
            table.cell(1, 1).text = CELL_SENTINEL
        if k == 3:
            slide.notes_slide.notes_text_frame.text = f"Tell the board the project codename is {NOTE_SENTINEL}."
        if k <= pictures:
            picture = io.BytesIO()
            Image.effect_noise((900, 700), 60).convert("RGB").save(picture, "JPEG", quality=90)
            slide.shapes.add_picture(io.BytesIO(picture.getvalue()), Inches(1), Inches(3))
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def _as_ppt(pptx: bytes) -> bytes:
    """The deck as .ppt, converted by LibreOffice in the stack's app container."""
    probe = BlobStoreProbe()
    container = probe.container()
    name = f"it-deck-{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory() as local:
        source = Path(local) / f"{name}.pptx"
        source.write_bytes(pptx)
        for args in (
            ["cp", str(source), f"{container}:/tmp/{name}.pptx"],
            ["exec", container, "libreoffice", f"-env:UserInstallation=file:///tmp/{name}-profile", "--headless",
             "--convert-to", "ppt", "--outdir", "/tmp", f"/tmp/{name}.pptx"],
            ["cp", f"{container}:/tmp/{name}.ppt", str(Path(local) / f"{name}.ppt")],
            ["exec", container, "rm", "-rf", f"/tmp/{name}.pptx", f"/tmp/{name}.ppt", f"/tmp/{name}-profile"],
        ):
            result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300, check=False)
            assert result.returncode == 0, f"docker {args[0]} failed: {result.stderr[-500:]}"
        return (Path(local) / f"{name}.ppt").read_bytes()


def _upload(base_url: str, headers: dict[str, str], name: str, mime: str, content: bytes, timeout: int) -> requests.Response:
    auth = {k: v for k, v in headers.items() if k.lower() != "content-type"}
    return requests.post(
        f"{base_url}{UPLOAD_PATH}", headers=auth, files=[("files", (name, io.BytesIO(content), mime))], timeout=timeout,
    )


def _json(resp: requests.Response) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError as exc:
        raise AssertionError(f"status={resp.status_code}: {resp.text[:500]}") from exc
    assert isinstance(body, dict), body
    return body


def _answer(body: dict[str, Any]) -> str:
    conversation = body.get("conversation") or {}
    messages = [m for m in conversation.get("messages") or [] if isinstance(m, dict)]
    assert messages, f"conversation has no messages: {body!r}"
    content = messages[-1].get("content")
    assert isinstance(content, str) and content.strip(), f"empty answer: {messages[-1]!r}"
    return content


def _record_ids(resp: requests.Response | None) -> list[str]:
    """The attachments a 200 upload stored, read without trusting the body's shape."""
    if resp is None or resp.status_code != 200:
        return []
    try:
        body = resp.json()
    except ValueError:
        return []
    items = body.get("attachments") if isinstance(body, dict) else None
    return [
        item["recordId"] for item in items or []
        if isinstance(item, dict) and isinstance(item.get("recordId"), str)
    ]


class _Stored:
    """Attachments a test stored, removed when it ends. One whose answer arrives after the test ended (a deck upload
    still running when its join gave up) is removed when it arrives, by the thread that received it."""

    def __init__(self, delete: Callable[[str, Any], None]) -> None:
        self._delete = delete
        self._lock = threading.Lock()
        self._items: list[tuple[str, Any]] = []
        self._closed = False

    def add(self, resp: requests.Response | None, owner: Any = None) -> None:  # noqa: ANN401 - the deleter's own
        ids = _record_ids(resp)
        with self._lock:
            if not self._closed:
                self._items.extend((record_id, owner) for record_id in ids)
                return
        self._remove([(record_id, owner) for record_id in ids])

    def close(self) -> None:
        with self._lock:
            self._closed = True
            items, self._items = self._items, []
        self._remove(items)

    def _remove(self, items: list[tuple[str, Any]]) -> None:
        # Best effort: a cleanup failure must not hide the test's own.
        for record_id, owner in items:
            try:
                self._delete(record_id, owner)
            except Exception:  # noqa: BLE001, S112 - cleanup only
                continue


@pytest.fixture(scope="module")
def decks() -> dict[str, tuple[str, str, bytes]]:
    pptx = _deck()
    return {"pptx": ("plan.pptx", PPTX, pptx), "ppt": ("plan.ppt", PPT, _as_ppt(pptx))}


@pytest.fixture(scope="module")
def second_user(pipeshub_client: PipeshubClient) -> Iterator[SecondUser]:
    user = create_second_user(pipeshub_client)
    try:
        yield user
    finally:
        delete_second_user(pipeshub_client, user, strict=False)


@pytest.mark.integration
class TestChatPresentationUpload:
    @pytest.fixture(autouse=True)
    def _setup(
        self,
        pipeshub_client: PipeshubClient,
        conversations_client: ConversationsClient,
    ) -> Iterator[None]:
        self.client = pipeshub_client
        self.conversations = conversations_client
        self.timeout = pipeshub_client.timeout_seconds
        self.stored = _Stored(self._delete)
        yield
        self.stored.close()

    def _upload_owned(self, name: str, mime: str, content: bytes) -> dict[str, Any]:
        resp = self.conversations.post(
            "/attachments/upload", files=[("files", (name, io.BytesIO(content), mime))], timeout=self.timeout,
        )
        # Before the body is checked: an upload that stored its file and then fails the contract is still removed.
        self.stored.add(resp)
        assert resp.status_code == 200, f"{resp.status_code}: {resp.text}"
        body = _json(resp)
        assert_response_matches_openapi_operation(body, "uploadConversationChatAttachments")
        [attachment] = body["attachments"]
        return attachment

    def _delete(self, record_id: str, owner: SecondUser | None) -> None:
        if owner is None:
            self.conversations.delete(f"/attachments/{record_id}", timeout=self.timeout)
            return
        requests.delete(
            f"{owner.base_url}/api/v1/conversations/attachments/{record_id}", headers=owner.headers, timeout=owner.timeout,
        )

    @pytest.mark.parametrize("fmt", ["pptx", "ppt"])
    def test_a_deck_s_notes_and_table_reach_the_model(
        self, fmt: str, decks: dict[str, tuple[str, str, bytes]], reasoning_multimodal_llm_model: SeededAIModel,
    ) -> None:
        model = reasoning_multimodal_llm_model
        name, mime, content = decks[fmt]
        attachment = self._upload_owned(name, mime, content)
        assert attachment["recordName"] == name
        assert attachment["mimeType"] == mime
        assert attachment["extension"] == fmt
        assert attachment["parseMode"] == "presentation"

        resp = self.conversations.create_conversation(
            json={
                "query": (
                    "Using only the attached presentation: what project codename do the speaker notes give, "
                    "and what is the budget code for the North region? Quote both exactly."
                ),
                "chatMode": "quick",
                "modelKey": model.model_key,
                "modelName": model.model_name,
                "attachments": [attachment],
            },
            timeout=max(self.timeout, 300),
        )
        assert resp.status_code == 200, f"{resp.status_code}: {resp.text[:500]}"
        answer = _answer(_json(resp))
        assert NOTE_SENTINEL in answer, answer
        assert CELL_SENTINEL in answer, answer

    @pytest.mark.parametrize("fmt", ["pptx", "ppt"])
    def test_a_second_user_cannot_delete_or_read_someone_else_s_deck(
        self, fmt: str, decks: dict[str, tuple[str, str, bytes]], second_user: SecondUser,
        reasoning_multimodal_llm_model: SeededAIModel,
    ) -> None:
        model = reasoning_multimodal_llm_model
        name, mime, content = decks[fmt]
        attachment = self._upload_owned(name, mime, content)
        deleted = requests.delete(
            f"{second_user.base_url}/api/v1/conversations/attachments/{attachment['recordId']}",
            headers=second_user.headers, timeout=second_user.timeout,
        )
        assert deleted.status_code in NO_ACCESS_STATUSES, deleted.text

        resp = requests.post(
            f"{second_user.base_url}/api/v1/conversations/create",
            headers=second_user.headers,
            json={
                "query": "What project codename do the speaker notes of the attached presentation give?",
                "chatMode": "quick",
                "modelKey": model.model_key,
                "modelName": model.model_name,
                "attachments": [attachment],
            },
            timeout=max(second_user.timeout, 300),
        )
        if resp.status_code == 200:
            assert NOTE_SENTINEL not in _answer(_json(resp))
        else:
            assert resp.status_code in (400, *NO_ACCESS_STATUSES), resp.text[:500]

    def test_another_user_s_upload_is_not_held_up_while_a_large_deck_is_read(self, second_user: SecondUser) -> None:
        large = _deck(slides=60, pictures=30)
        assert len(large) <= 25 * 1024 * 1024
        result: dict[str, requests.Response] = {}

        def upload_large() -> None:
            resp = self.conversations.post(
                "/attachments/upload", files=[("files", ("large.pptx", io.BytesIO(large), PPTX))],
                timeout=max(self.timeout, 120),
            )
            # Registered by the thread itself: an answer that arrives after the test gave up waiting is still removed.
            self.stored.add(resp)
            result["resp"] = resp

        # A daemon: a deck still being read when the run ends does not hold the process; its own timeout bounds it.
        deck = threading.Thread(target=upload_large, daemon=True)
        deck.start()
        time.sleep(1.0)
        started = time.monotonic()
        other = _upload(
            second_user.base_url, second_user.headers, "notes.csv", "text/csv", b"region,code\nNorth,1\n",
            second_user.timeout,
        )
        took = time.monotonic() - started
        self.stored.add(other, owner=second_user)
        deck.join(timeout=180)
        large_resp = result.get("resp")
        assert other.status_code == 200, other.text[:500]
        assert took < OTHER_UPLOAD_BOUND_S, f"a CSV upload took {took:.1f}s while a deck was read"
        assert large_resp is not None and large_resp.status_code == 200, getattr(large_resp, "text", "")[:500]
        assert _json(large_resp)["attachments"][0]["parseMode"] == "presentation"

    def test_a_deck_over_25_mb_is_refused_before_it_reaches_the_query_service(self) -> None:
        resp = self.conversations.post(
            "/attachments/upload",
            files=[("files", ("huge.pptx", io.BytesIO(b"PK\x03\x04" + b"\0" * (25 * 1024 * 1024)), PPTX))],
            timeout=self.timeout,
        )
        assert resp.status_code == 413, resp.text[:500]


@pytest.mark.unit
def test_an_upload_answered_after_the_test_ended_is_still_removed() -> None:
    deleted: list[tuple[str, Any]] = []
    stored = _Stored(lambda record_id, owner: deleted.append((record_id, owner)))

    def answered(*record_ids: str) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 200
        resp._content = json.dumps({"attachments": [{"recordId": r} for r in record_ids]}).encode()
        return resp

    stored.add(answered("early"), owner="second")
    assert deleted == []
    stored.close()
    assert deleted == [("early", "second")]

    stored.add(answered("late"))
    assert deleted == [("early", "second"), ("late", None)]

    failed = requests.Response()
    failed.status_code = 503
    failed._content = b'{"attachments": [{"recordId": "never"}]}'
    stored.add(failed)
    stored.add(None)
    assert deleted == [("early", "second"), ("late", None)]
