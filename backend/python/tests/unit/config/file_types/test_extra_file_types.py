"""The file types a build reads besides the ones in the table (``edition.extra_file_types``)."""
from __future__ import annotations

import pytest

from app import edition
from app.config import file_types
from app.config.file_types import Route
from app.modules.parsers.file_prep import needs_preparing, prepare_file, prepared_labels
from app.modules.pipeline.parser_identity import parser_key
from app.services.parsing.interface import UnsupportedFormatError


def _note(data: bytes) -> str:
    if not data.startswith(b"<note>"):
        raise UnsupportedFormatError("xml", "This .xml file is not a note.")
    return "# Note"


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({"xml": _note}))


def _gate(mime: str | None, name: str, *, extension: str | None = "xml", code: bool = False, **kw: object) -> file_types.GateDecision:
    return file_types.gate_decision(
        mime=mime, extension=extension, record_name=name, is_code_file=code, code_file_extension="xml" if code else None, **kw,  # type: ignore[arg-type]
    )


def test_this_build_reads_no_file_the_table_does_not() -> None:
    assert edition.extra_file_types() == {}
    assert not _gate("application/xml", "a.xml").supported
    assert "xml" not in file_types.filter_option_ids()


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("mime", ["application/xml", "text/xml", "application/octet-stream", "unknown", None])
@pytest.mark.parametrize("extension", ["xml", "XML", ".xml", "unknown"])
def test_a_file_nothing_read_is_read_as_markdown(mime: str | None, extension: str) -> None:
    decision = _gate(mime, "a.xml", extension=extension)
    assert decision.supported and decision.file_type is file_types.EXTRA_TYPES["xml"]
    dispatch = file_types.labels_route(extension, mime, record_name="a.xml")
    assert dispatch is not None and dispatch.route is Route.MD
    assert needs_preparing(dispatch.file_type)
    assert prepared_labels(dispatch.file_type, extension, mime) == ("md", "text/markdown")
    assert (file_types.read_tier(dispatch), file_types.read_kind(dispatch)) == ("light", "text")
    assert parser_key(mime, extension, "a.xml", "FILE") == parser_key(None, "md", "a.md", "FILE")
    assert parser_key(mime, extension, "a.xml", "FILE", service=True) == parser_key(None, "md", "a.md", "FILE", service=True)


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize(("mime", "route"), [
    ("text/plain", Route.TXT), ("text/html", Route.HTML), ("application/pdf", Route.PDF), ("application/json", Route.JSON),
])
def test_a_file_that_had_a_reader_keeps_it(mime: str, route: Route) -> None:
    dispatch = file_types.labels_route("xml", mime, record_name="a.xml")
    assert dispatch is not None and dispatch.route is route
    assert dispatch.file_type is None or dispatch.file_type.to_markdown is None


@pytest.mark.usefixtures("notes")
def test_a_repository_s_file_is_refused_as_before() -> None:
    assert not _gate("application/xml", "pom.xml", code=True).supported
    assert file_types.legacy_route(
        "application/xml", "xml", code_ext="xml", reads_as_code_file=False, is_code_file_record=True,
    ) is None


@pytest.mark.usefixtures("notes")
def test_a_signed_file_is_judged_as_the_one_it_holds() -> None:
    assert _gate("application/pkcs7-mime", "a.xml.p7m", extension="p7m").supported


@pytest.mark.usefixtures("notes")
def test_an_admin_can_turn_it_off_and_a_sync_can_filter_by_it() -> None:
    assert _gate("application/xml", "a.xml", disabled=frozenset({"xml"})).refusal == "disabled"
    assert "xml" in file_types.filter_option_ids()
    assert "xml" not in file_types.filter_option_ids(repository=True)


@pytest.mark.usefixtures("notes")
async def test_the_file_is_written_as_markdown_or_refused_with_a_reason() -> None:
    note = file_types.EXTRA_TYPES["xml"]
    prepared = await prepare_file(b"<note>", note, extension="xml", mime_type="application/xml")
    assert prepared is not None
    assert (prepared.content, prepared.extension, prepared.mime_type) == (b"# Note", "md", "text/markdown")
    with pytest.raises(UnsupportedFormatError, match="not a note"):
        await prepare_file(b"<other>", note, extension="xml", mime_type="application/xml")
