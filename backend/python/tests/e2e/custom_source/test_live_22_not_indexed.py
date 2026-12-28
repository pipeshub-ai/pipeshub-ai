"""What could not be made searchable is in the list of problems, with a reason, and what has a title is found by it."""

from __future__ import annotations

import struct
import time
import zlib
from typing import TYPE_CHECKING, Any

import pytest
from answers import passages
from client import no_content
from source_app.docx import one_page as word_file
from source_app.pdf import one_page
from waiting import indexed

if TYPE_CHECKING:
    from world import World


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\0" + b"\xff\xff\xff" * 64 for _ in range(64))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _locked_pdf() -> bytes:
    """Needs a password that nobody has: the check value in it fits none."""
    lock = b"/Encrypt << /Filter /Standard /V 1 /R 2 /Length 40 /P -4 /O <%s> /U <%s> >> /ID [<%s> <%s>]" % (b"11" * 32, b"22" * 32, b"33" * 16, b"33" * 16)
    return one_page("Locked", "Nobody reads this.").replace(b"/Root 1 0 R >>", b"/Root 1 0 R " + lock + b" >>")


def _long_pdf(pages: int, word: str) -> bytes:
    """Every page is the same short text, and the word is on the last one only: whoever finds it has read the whole file."""
    texts = [b"BT /F1 14 Tf 72 720 Td (%s) Tj ET" % text for text in (b"One of many pages", b"The last page " + word.encode())]
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents %d 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % (6 + n) for n in range(pages)), pages),
        *[b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text) for text in texts],
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        *[page % 3] * (pages - 1), page % 4,
    ]
    out, places = b"%PDF-1.4\n", []
    for number, body in enumerate(bodies, 1):
        places.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % place for place in places)
    return out + b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(bodies) + 1, table, len(bodies) + 1, len(out))


# What the source sends: a file, or a type and its text. None of them was asked to stay out of the index.
CANNOT_BE_READ: dict[str, dict[str, Any]] = {
    "a broken PDF": {"file": ("broken.pdf", b"%PDF-1.4\nnothing that a reader understands\n%%EOF\n")},
    "a PDF with a password": {"file": ("locked.pdf", _locked_pdf())},
    "a PDF with nothing on it": {"file": ("blank.pdf", one_page("", ""))},
    "a Word file with nothing in it": {"file": ("empty.docx", word_file("", ""))},
    "a PDF with more pages than are indexed": {"file": ("long.pdf", lambda word: _long_pdf(501, word))},
    "a picture": {"file": ("picture.png", _png())},
    "a code file with no ending": {"type": "code_file"},
    "a release": {"type": "release"},
}


def _send(world: World, item_id: str, title: str, content: dict[str, Any], **rest: Any) -> dict[str, Any]:  # noqa: ANN401
    version = int(time.time() * 1000)
    grants = [{"type": "user", "email": world.org.people["dana"].email}]
    return world.source.client.push("/items", "items", [{
        "id": item_id, "kind": "note", "version": version, "title": title, "content": content,
        "access": {"version": version, "inheritFrom": "none", "grants": grants}, **rest}])[0]


@pytest.mark.parametrize("name", CANNOT_BE_READ)
def test_what_is_not_searchable_is_in_the_list_of_problems(world: World, name: str) -> None:
    how, word = CANNOT_BE_READ[name], world.crm.new_word()
    content = {"mimeType": "text/plain", "text": f"The shipping code is {word}."}
    if "file" in how:
        file_name, data = how["file"]
        up = world.source.client.upload(word, file_name, data(word) if callable(data) else data)
        if "error" in up:  # refused at once: the sender knows
            assert up["error"]["retryable"] is False, up
            return
        content = {"contentRef": up["contentRef"]}
    # The title has a word of its own: a passage with the title alone is not the text
    sent = _send(world, word, f"Thing {world.crm.new_word()}", content, **{k: v for k, v in how.items() if k == "type"})
    assert "error" not in sent, sent
    state = indexed(world.source.client, word)[word]
    row = world.source.client.status([word])[0]
    if state == "COMPLETED" and word in passages(world.org.people["dana"].search(word), sent["recordId"]):
        return  # it is searchable after all
    listed = {p["id"]: p for p in world.source.client.problems()}
    assert word in listed, f"{name}: {state}, {row.get('indexingReason')!r}, and the list of problems is {list(listed.values())}"
    assert listed[word]["message"]


@pytest.mark.parametrize("kind", [None, "page", "ticket", "release", "iteration", "project", "code_file"])
def test_an_item_without_text_is_found_by_its_title(world: World, kind: str | None) -> None:
    word = world.crm.new_word()
    sent = _send(world, word, f"Thing {word}", no_content("no_text"), **({"type": kind} if kind else {}))
    assert "error" not in sent, sent
    state = indexed(world.source.client, word)[word]
    assert word not in [p["id"] for p in world.source.client.problems()], "a problem, though the source said there is no text"
    end = time.monotonic() + 30
    while True:
        said = world.org.people["dana"].search(f"Thing {word}")
        if sent["recordId"] in said.text:
            return
        assert time.monotonic() < end, f"{kind}, {state}: not found by its title: {said.status} {said.text[:300]}"
        time.sleep(1)


def test_a_file_over_the_size_limit_is_refused_before_it_is_sent(world: World) -> None:
    """The answer to the request for a link says so: nothing is stored, so there is nothing to list."""
    client, word = world.source.client, world.crm.new_word()
    most = client.about()["limits"]["fileBytes"]
    said = client.upload(word, "large.pdf", b"%PDF-1.4\n", size=most + 1)
    assert said["error"]["code"] == "file_too_large", said
    assert said["error"]["retryable"] is False
    assert said["error"]["message"]
    assert client.status([word])[0]["state"] == "unknown"
    assert not client.problems()
