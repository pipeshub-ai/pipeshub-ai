"""A signed envelope (.p7m) is judged, by the gate and by parser tracking, as the file its name says it holds."""
from __future__ import annotations

import pytest

from app.config import file_types
from app.migrations.file_type_requeue import gate_v1
from app.modules.pipeline import parser_identity

_P7M = "application/pkcs7-mime"
_PDF = "application/pdf"


def _gate(extension: str, name: str, *, mime: str = _P7M, **kw: object) -> file_types.GateDecision:
    return file_types.gate_decision(
        mime=mime, extension=extension, record_name=name, is_code_file=False, code_file_extension=None, **kw,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("extension", "name", "held"),
    [
        ("p7m", "contract.pdf.p7m", "pdf"),  # a connector keeps the whole name
        ("p7m", "contract.pdf", "pdf"),  # an upload's name is stored without its last extension
        ("P7M", "CONTRACT.PDF.P7M", "pdf"),
        ("unknown", "minutes.docx.p7m", "docx"),
        ("p7m", "minutes.docx.p7m.p7m", "docx"),  # signed again by a second person
    ],
)
@pytest.mark.parametrize("mime", [_P7M, "application/x-pkcs7-mime", "application/octet-stream", "unknown"])
def test_an_envelope_is_taken_when_the_file_it_holds_is(extension: str, name: str, held: str, mime: str) -> None:
    decision = _gate(extension, name, mime=mime)
    assert (decision.supported, decision.judged_extension) == (True, held)
    assert decision.file_type is file_types.by_extension(held)


@pytest.mark.parametrize(
    ("extension", "name", "reported"),
    [
        ("p7m", "invoice.xml.p7m", "xml"),  # refused under the held file's extension, as that file would be
        ("p7m", "archive.zip.p7m", "zip"),
        ("p7m", "notes.zzqx.p7m", "zzqx"),
        ("p7m", "contract.p7m", "p7m"),  # the name does not say what it holds
        ("p7m", "contract", "p7m"),
        ("unknown", "contract.p7m", "p7m"),
    ],
)
def test_an_envelope_is_refused_when_the_file_it_holds_is(extension: str, name: str, reported: str) -> None:
    decision = _gate(extension, name)
    assert (decision.supported, decision.judged_extension, decision.refusal) == (False, reported, "type")
    assert decision.envelope == "p7m"  # what the re-queue's scope reads, whatever the envelope holds


def test_an_envelope_whose_name_says_nothing_more_is_told_how_to_fix_it() -> None:
    from app.utils.user_errors import unsupported_file_type

    decision = _gate("p7m", "contract.p7m")
    assert "contract.pdf.p7m" in unsupported_file_type(decision.judged_extension, envelope=decision.envelope)
    held = _gate("p7m", "invoice.xml.p7m")
    assert unsupported_file_type(held.judged_extension, envelope=held.envelope) == unsupported_file_type("xml")
    assert _gate("pdf", "contract.pdf").envelope is None


def test_a_type_turned_off_stays_off_inside_an_envelope() -> None:
    assert _gate("p7m", "contract.pdf.p7m", disabled=frozenset({"pdf"})).refusal == "disabled"


def test_only_an_envelope_is_looked_through() -> None:
    assert file_types.inside_envelope("pdf", "contract.pdf") is None
    assert file_types.inside_envelope("pdf", "contract.p7m.pdf") is None
    assert file_types.inside_envelope("unknown", None) is None
    assert [ft.key for ft in file_types.FILE_TYPES if ft.envelope] == ["p7m"]
    # The envelope is no type of its own: nothing indexes it, by extension or by mime.
    assert not file_types.by_extension("p7m").indexable


def test_a_repository_file_is_judged_by_its_own_extension() -> None:
    decision = file_types.gate_decision(
        mime="text/plain", extension="p7m", record_name="contract.pdf.p7m", is_code_file=True, code_file_extension="p7m",
    )
    assert not decision.supported


def test_the_requeue_takes_back_the_envelopes_the_first_gate_refused() -> None:
    scope = file_types.requeue_scope_since(5)
    assert scope.covers("p7m", None) and not scope.covers("docm", "docm")
    assert scope.extensions == {"p7m"} | file_types.requeue_scope_since(6).extensions
    assert file_types.EXTENSION_ADDED_IN["p7m"] == 6
    assert gate_v1.supported(extension="p7m", mime=_P7M, record_name="contract.pdf.p7m", is_code_file=False) is False
    assert _gate("p7m", "contract.pdf.p7m").supported


@pytest.mark.parametrize("service", [False, True])
def test_the_parser_of_an_envelope_is_the_parser_of_the_file_it_holds(service: bool) -> None:
    """The graph holds the envelope's labels and a run carries the held file's: both name the same parser."""
    stored = parser_identity.parser_key(_P7M, "p7m", "contract.pdf.p7m", "FILE", service=service)
    run = parser_identity.parser_key(_PDF, "pdf", "contract.pdf.p7m", "FILE", service=service)
    assert stored == run == parser_identity.parser_key(_PDF, "pdf", "contract.pdf", "FILE", service=service)
    assert stored is not None


def test_a_signed_log_is_still_not_classified() -> None:
    assert not file_types.classifies("server.log.p7m")
    assert file_types.classifies("contract.pdf.p7m")
