"""The file types a build reads besides the ones in the table (``edition.extra_file_types``)."""
from __future__ import annotations

import pytest

from app import edition
from app.config import file_types
from app.config.file_types import Route
from app.modules.parsers.file_prep import needs_preparing, prepare_file, prepared_labels
from app.modules.pipeline import parser_identity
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
    for service in (False, True):  # not the copy of a Markdown file with the same bytes, which is not converted
        assert parser_key(mime, extension, "a.xml", "FILE", service=service) == "md.xml@1"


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


def test_an_admin_can_turn_off_a_type_the_table_has_no_name_for(monkeypatch: pytest.MonkeyPatch) -> None:
    assert file_types.disabled_keys({"disabled": ["note"]}) == frozenset()
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({"note": _note}))
    disabled = file_types.disabled_keys({"disabled": ["Note", "nonsense"]})
    assert disabled == {"note"}
    for mime in ("application/octet-stream", "text/plain"):
        assert _gate(mime, "a.note", extension="note").supported
        assert _gate(mime, "a.note", extension="note", disabled=disabled).refusal == "disabled"


def test_turned_off_it_is_not_read_as_text_either(monkeypatch: pytest.MonkeyPatch) -> None:
    # What a connector that goes by the extension stores.
    stored = file_types.mime_for_extension("xml")
    assert stored == "text/plain"
    disabled = frozenset({"xml"})
    assert _gate(stored, "a.xml", disabled=disabled).supported  # a build without a type of its own: text, as before
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({"xml": _note}))
    assert _gate(stored, "a.xml", disabled=disabled).refusal == "disabled"
    assert _gate(stored, "a.txt", extension="txt", disabled=disabled).supported


def test_a_type_the_table_reads_keeps_its_reader() -> None:
    for extension in ("log", "txt", "pdf"):
        with pytest.raises(ValueError, match=extension):
            file_types._build_types({extension: _note})


def test_a_filter_offers_each_extension_once(monkeypatch: pytest.MonkeyPatch) -> None:
    ext = file_types.EXCLUDE_ONLY_EXTENSIONS[0]
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({ext: _note}))
    assert file_types.filter_option_ids().count(ext) == 1


@pytest.mark.parametrize("service", [False, True])
def test_a_file_stored_as_text_is_known_by_both_its_readers(service: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    def key(name: str = "a.xml", ext: str = "xml") -> str | None:
        return parser_key("text/plain", ext, name, "FILE", service=service)

    plain = key("a.txt", "txt")
    before = key()
    monkeypatch.setattr(file_types, "EXTRA_TYPES", file_types._build_types({"xml": _note}))
    assert key("a.txt", "txt") == plain
    seen = {before, key()}
    for route in (Route.TXT, Route.MD):
        monkeypatch.setitem(parser_identity.PARSER_ROUTE_REV, route.value, 2)
        seen.add(key())
    assert len(seen) == 4  # a new reader for the extension, or a new version of either reader, is a new identity


@pytest.mark.usefixtures("notes")
async def test_the_file_is_written_as_markdown_or_refused_with_a_reason() -> None:
    note = file_types.EXTRA_TYPES["xml"]
    prepared = await prepare_file(b"<note>", note, extension="xml", mime_type="application/xml")
    assert prepared is not None
    assert (prepared.content, prepared.extension, prepared.mime_type) == (b"# Note", "md", "text/markdown")
    with pytest.raises(UnsupportedFormatError, match="not a note"):
        await prepare_file(b"<other>", note, extension="xml", mime_type="application/xml")
