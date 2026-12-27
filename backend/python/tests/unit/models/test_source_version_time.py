"""The source's time for the content version a record holds, bound to the revision it was read for.

A stored time counts only while the revision it was read for is the record's current revision; otherwise
the record waits for a read (pending) and no reader sees a time. A stated knowledge-base date lives in its
own fields and is never read as a version time.
"""

from __future__ import annotations

import ast
import inspect

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import entities
from app.models.entities import FileRecord, Record, RecordType
from app.models.source_dates import (
    SOURCE_VERSION_PENDING_FIELD,
    SOURCE_VERSION_REVISION_FIELD,
    SOURCE_VERSION_TIME_FIELD,
    STATED_DOCUMENT_DATE_BY_FIELD,
    STATED_DOCUMENT_DATE_VIA_FIELD,
    STATED_DOCUMENT_TIMESTAMP_FIELD,
    VersionTimeState,
    served_version_time,
    version_time,
    version_time_state,
)

NOW = 1_790_000_000_000
DAY_MS = 86_400_000
SAVED = 1_780_000_000_000

VERSION_KEYS = (SOURCE_VERSION_TIME_FIELD, SOURCE_VERSION_REVISION_FIELD, SOURCE_VERSION_PENDING_FIELD)
DOCUMENT_KEYS = (STATED_DOCUMENT_TIMESTAMP_FIELD, STATED_DOCUMENT_DATE_BY_FIELD, STATED_DOCUMENT_DATE_VIA_FIELD)


def _record(**overrides: object) -> Record:
    fields: dict = {
        "id": "r1",
        "org_id": "o1",
        "record_name": "a.pdf",
        "record_type": RecordType.FILE,
        "external_record_id": "e1",
        "external_revision_id": "rev-2",
        "version": 1,
        "origin": OriginTypes.CONNECTOR,
        "connector_name": Connectors.GOOGLE_DRIVE,
        "connector_id": "c1",
    }
    fields.update(overrides)
    return Record(**fields)


class TestVersionTime:
    """A value a source sends is a time only when it is a plausible epoch in milliseconds; anything else is
    retried later (pending), never taken as the source's final answer."""

    def test_a_past_epoch_is_a_time(self) -> None:
        assert version_time(SAVED, now_ms=NOW) == SAVED
        assert version_time(float(SAVED), now_ms=NOW) == SAVED

    def test_up_to_a_day_ahead_is_still_a_time(self) -> None:
        assert version_time(NOW + DAY_MS, now_ms=NOW) == NOW + DAY_MS

    @pytest.mark.parametrize("value", [0, -1, -SAVED])
    def test_version_time_rejects_zero_and_negatives(self, value: int) -> None:
        assert version_time(value, now_ms=NOW) is None

    @pytest.mark.parametrize("value", [True, False])
    def test_version_time_rejects_bools(self, value: bool) -> None:
        assert version_time(value, now_ms=NOW) is None

    @pytest.mark.parametrize("value", ["1780000000000", "2026-05-28T00:00:00Z", "", b"1", [SAVED], {"t": SAVED}])
    def test_version_time_rejects_strings_and_other_types(self, value: object) -> None:
        assert version_time(value, now_ms=NOW) is None

    def test_version_time_rejects_the_future(self) -> None:
        assert version_time(NOW + DAY_MS + 1, now_ms=NOW) is None

    def test_version_time_rejects_nan_and_infinity(self) -> None:
        assert version_time(float("nan"), now_ms=NOW) is None
        assert version_time(float("inf"), now_ms=NOW) is None


def _doc(**overrides: object) -> dict:
    doc: dict = {
        "externalRevisionId": "rev-2",
        SOURCE_VERSION_TIME_FIELD: SAVED,
        SOURCE_VERSION_REVISION_FIELD: "rev-2",
    }
    doc.update(overrides)
    return {k: v for k, v in doc.items() if v is not _ABSENT}


_ABSENT = object()


class TestStateTruthTable:
    """One helper decides the state for every reader: the API, the header, the runner."""

    def test_state_truth_table(self) -> None:
        cases = [
            (_doc(), VersionTimeState.TIME),
            (_doc(**{SOURCE_VERSION_TIME_FIELD: None}), VersionTimeState.NONE),
            (_doc(**{SOURCE_VERSION_TIME_FIELD: _ABSENT}), VersionTimeState.NONE),
            # a time read for an older revision
            (_doc(**{SOURCE_VERSION_REVISION_FIELD: "rev-1"}), VersionTimeState.PENDING),
            (_doc(**{SOURCE_VERSION_REVISION_FIELD: "rev-1", SOURCE_VERSION_TIME_FIELD: None}), VersionTimeState.PENDING),
            # no revision stored with the time (a record from before the field, or an older writer)
            (_doc(**{SOURCE_VERSION_REVISION_FIELD: _ABSENT}), VersionTimeState.PENDING),
            (_doc(**{SOURCE_VERSION_REVISION_FIELD: None}), VersionTimeState.PENDING),
            # an empty revision never matches, even an empty one
            (_doc(externalRevisionId="", **{SOURCE_VERSION_REVISION_FIELD: ""}), VersionTimeState.PENDING),
            (_doc(externalRevisionId=None, **{SOURCE_VERSION_REVISION_FIELD: None}), VersionTimeState.PENDING),
            (_doc(externalRevisionId=_ABSENT), VersionTimeState.PENDING),
            # a read is owed whatever the pair says
            (_doc(**{SOURCE_VERSION_PENDING_FIELD: SAVED}), VersionTimeState.PENDING),
            (_doc(**{SOURCE_VERSION_TIME_FIELD: None, SOURCE_VERSION_PENDING_FIELD: 1}), VersionTimeState.PENDING),
            # a stored value that is no time is read again
            (_doc(**{SOURCE_VERSION_TIME_FIELD: 0}), VersionTimeState.PENDING),
            (_doc(**{SOURCE_VERSION_TIME_FIELD: "x"}), VersionTimeState.PENDING),
            ({}, VersionTimeState.PENDING),
        ]
        for doc, expected in cases:
            assert version_time_state(doc) is expected, doc

    def test_only_state_time_serves_a_time(self) -> None:
        assert served_version_time(_doc()) == SAVED
        assert served_version_time(_doc(**{SOURCE_VERSION_REVISION_FIELD: "rev-1"})) is None
        assert served_version_time(_doc(**{SOURCE_VERSION_TIME_FIELD: None})) is None
        assert served_version_time(_doc(**{SOURCE_VERSION_PENDING_FIELD: 5})) is None

    def test_a_record_reads_its_own_state(self) -> None:
        assert _record(source_version_at=SAVED, source_version_revision="rev-2").version_time_state() is VersionTimeState.TIME
        assert _record(source_version_at=SAVED, source_version_revision="rev-1").version_time_state() is VersionTimeState.PENDING
        assert _record(source_version_revision="rev-2").version_time_state() is VersionTimeState.NONE
        assert _record(external_revision_id="").version_time_state() is VersionTimeState.PENDING

    def test_stated_date_never_a_version_time(self) -> None:
        """A date an uploader states sits in its own fields: no state, header or API reads it as the source's."""
        doc = {"externalRevisionId": "rev-2", STATED_DOCUMENT_TIMESTAMP_FIELD: 1_779_926_400_000, STATED_DOCUMENT_DATE_VIA_FIELD: "user"}
        assert version_time_state(doc) is VersionTimeState.PENDING
        assert served_version_time(doc) is None
        kb = _record(
            origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE,
            stated_document_at=1_779_926_400_000, stated_document_date_by="u1", stated_document_date_via="user",
        )
        assert kb.version_time_state() is not VersionTimeState.TIME
        assert kb.source_dates().version_ms is None
        stored = kb.to_arango_base_record()
        assert SOURCE_VERSION_TIME_FIELD not in stored
        assert stored[STATED_DOCUMENT_TIMESTAMP_FIELD] == 1_779_926_400_000


class TestRoundTrip:
    def test_a_record_without_the_fields_writes_none_of_their_keys(self) -> None:
        """A pod still on an older strict ArangoDB schema refuses unknown keys, even as null."""
        doc = _record().to_arango_base_record()
        assert not (set(VERSION_KEYS) | set(DOCUMENT_KEYS)) & doc.keys()

    def test_a_cleared_pair_is_written_as_null(self) -> None:
        """Dropping a stale time must reach every store: the upserts merge, and a null removes the stored key."""
        record = _record()
        record.mark_version_time_written()
        doc = record.to_arango_base_record()
        assert {k: doc[k] for k in VERSION_KEYS} == dict.fromkeys(VERSION_KEYS)

    def test_the_fields_round_trip_through_the_base_record(self) -> None:
        original = _record(
            source_version_at=SAVED, source_version_revision="rev-2", source_version_pending_at=None,
            stated_document_at=1_779_926_400_000 - DAY_MS, stated_document_date_by="u1", stated_document_date_via="user",
        )
        doc = original.to_arango_base_record()
        assert doc[SOURCE_VERSION_TIME_FIELD] == SAVED
        assert doc[SOURCE_VERSION_REVISION_FIELD] == "rev-2"
        back = Record.from_arango_base_record(doc)
        assert (back.source_version_at, back.source_version_revision, back.source_version_pending_at) == (SAVED, "rev-2", None)
        assert (back.stated_document_at, back.stated_document_date_by, back.stated_document_date_via) == (1_779_926_400_000 - DAY_MS, "u1", "user")

    def test_a_pending_marker_round_trips(self) -> None:
        back = Record.from_arango_base_record(_record(source_version_pending_at=SAVED).to_arango_base_record())
        assert back.source_version_pending_at == SAVED
        assert back.version_time_state() is VersionTimeState.PENDING

    def test_a_typed_record_carries_the_fields(self) -> None:
        base = _record(source_version_at=SAVED, source_version_revision="rev-2", stated_document_at=1_779_926_400_000).to_arango_base_record()
        file_doc = {"_key": "r1", "orgId": "o1", "name": "a.pdf", "isFile": True, "extension": "pdf"}
        typed = FileRecord.from_arango_record(file_doc, base)
        assert (typed.source_version_at, typed.source_version_revision, typed.stated_document_at) == (SAVED, "rev-2", 1_779_926_400_000)

    def test_every_record_class_round_trips(self) -> None:
        """Every typed converter reads the six fields (found by walking the module), so no record class drops them on a
        read and erases them on its next write."""
        assert converters_missing_the_fields(inspect.getsource(entities)) == []

    def test_the_converter_check_sees_a_converter_that_forgot(self) -> None:
        """The negative control: a converter without the call is reported."""
        source = inspect.getsource(entities).replace("**Record.dates_from_arango(record_doc),", "", 1)
        assert converters_missing_the_fields(source)


class TestStatedDayIsEpochMs:
    """Every stored time is epoch ms: the stated day is kept as epoch ms at 00:00 UTC of that day, never as text."""

    def test_an_iso_string_is_refused(self) -> None:
        import pydantic

        for value in ("2026-12-19", "1797638400000"):
            with pytest.raises(pydantic.ValidationError):
                _record(stated_document_at=value)

    def test_a_time_that_is_not_a_utc_midnight_is_no_stated_day(self) -> None:
        from app.models.source_dates import stated_day_ms

        assert stated_day_ms(1_797_638_400_000) == 1_797_638_400_000          # 2026-12-19T00:00:00Z
        assert stated_day_ms(1_797_638_400_000 + 1) is None
        assert stated_day_ms("2026-12-19") is None
        assert stated_day_ms(True) is None and stated_day_ms(0) == 0   # 1970-01-01 is a day like any other


class TestStatedDayRange:
    """A stated day is any 00:00 UTC from 1900-01-01 on, before 1970 included; only an integer counts, the same as Node."""

    @pytest.mark.parametrize(("day", "ms"), [("1900-01-01", -2_208_988_800_000), ("1969-12-31", -86_400_000), ("1970-01-01", 0),
                                             ("2026-12-19", 1_797_638_400_000)])
    def test_a_day_round_trips(self, day: str, ms: int) -> None:
        from app.models.source_dates import date_only_ms, iso_day, stated_day_ms

        assert date_only_ms(day) == ms and stated_day_ms(ms) == ms and iso_day(ms) == day
        assert _record(stated_document_at=ms).stated_document_at == ms

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), 1_797_638_400_000.5, "2026-12-19", True,
                                       None, 1_797_638_400_001, -2_209_075_200_000])
    def test_what_is_no_stated_day_reads_as_none_and_never_raises(self, value: object) -> None:
        from app.models.source_dates import stated_day_ms

        assert stated_day_ms(value) is None

    def test_an_integral_float_from_a_store_reads_as_its_day(self) -> None:
        from app.models.source_dates import stated_day_ms

        assert stated_day_ms(1_797_638_400_000.0) == 1_797_638_400_000

    @pytest.mark.parametrize("value", [1_797_638_400_001, -2_209_075_200_000])
    def test_the_record_refuses_what_is_no_stated_day(self, value: int) -> None:
        import pydantic

        with pytest.raises(pydantic.ValidationError):
            _record(stated_document_at=value)


class TestDateOnlyRegistry:
    """Every date-only field is listed once (Python and its Node twin); the edge formats each one in UTC."""

    def test_the_registry_lists_the_stated_day(self) -> None:
        from app.models.source_dates import DATE_ONLY_FIELDS, date_only_api_name

        assert DATE_ONLY_FIELDS == frozenset({STATED_DOCUMENT_TIMESTAMP_FIELD})
        assert date_only_api_name(STATED_DOCUMENT_TIMESTAMP_FIELD) == "statedDocumentDate"

    def test_the_node_twin_lists_the_same_fields(self) -> None:
        import re
        from pathlib import Path

        from app.models.source_dates import DATE_ONLY_FIELDS

        ts = Path(__file__).resolve().parents[4] / "nodejs/apps/src/modules/enterprise_search/utils/date-only-fields.ts"
        body = ts.read_text(encoding="utf-8").split("DATE_ONLY_FIELDS", 1)[1].split("]);", 1)[0]
        assert set(re.findall(r"'([A-Za-z0-9]+)'", body)) == set(DATE_ONLY_FIELDS)

    def test_a_stated_day_converts_both_ways_in_utc(self) -> None:
        from app.models.source_dates import date_only_ms, iso_day

        assert date_only_ms("2026-12-19") == 1_797_638_400_000
        assert iso_day(1_797_638_400_000) == "2026-12-19"
        for bad in ("2026-02-30", "19-12-2026", "", None, 5):
            assert date_only_ms(bad) is None


def converters_missing_the_fields(source: str) -> list[str]:
    tree = ast.parse(source)
    missing, converters = [], 0
    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        for fn in (n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in ("from_arango_record", "from_arango_base_record")):
            if not issubclass(getattr(entities, cls.name), Record):
                continue
            converters += 1
            if "Record.dates_from_arango(" not in ast.unparse(fn):
                missing.append(cls.name)
    assert converters >= 17
    return missing
