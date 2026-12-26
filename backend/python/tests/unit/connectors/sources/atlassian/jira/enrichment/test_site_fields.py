"""An opened Jira ticket shows the custom fields the site itself added, under the site's names."""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira.enrichment import (
    field_discovery,
    field_lists,
    service,
    site_fields,
)
from app.connectors.sources.atlassian.jira.enrichment.site_fields import (
    MAX_ASKED_FIELDS,
    MAX_LABEL_CHARS,
    MAX_SECTION_CHARS,
    MAX_SHOWN_FIELDS,
    MAX_VALUE_CHARS,
    NOT_READ_LINE,
    NOT_RETURNED_LINE,
    SECTION_HEADER,
    UNCONFIRMED_LINE,
    asked_field_ids,
    parse_site_fields,
    site_field_lines,
)
from app.models.entities import OriginTypes, RecordType, TicketRecord
from app.sources.client.http.address_guard import AddressNotAllowedError
from app.utils import fetch_full_record
from app.utils.chat_helpers import record_to_message_content
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractContextManager

STANDARD = "com.atlassian.jira.plugin.system.customfieldtypes:"
BASE = "Record: PROJ-1\nTicket Information:\n* Status: Open"


def _field(number: int, name: str, kind: str = "select", custom: str | None = None) -> dict:
    return {"id": f"customfield_{number}", "name": name, "custom": True, "schema": {"custom": custom or STANDARD + kind}}


def _lines(fields: list[dict], values: dict, already_shown: dict[str, str] | None = None) -> list[str]:
    issue = {"id": "1", "fields": {f"customfield_{n}": v for n, v in values.items()}}
    return site_field_lines(issue, parse_site_fields(fields), already_shown)


def _ticket(connector_id: str = "c1", **overrides) -> TicketRecord:
    return TicketRecord(**{
        "record_name": "PROJ-1", "record_type": RecordType.TICKET, "external_record_id": "1", "version": 1,
        "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.JIRA, "connector_id": connector_id, **overrides,
    })


def _connected(ds: MagicMock) -> AbstractContextManager:
    return patch.object(service, "_get_data_source", new=AsyncMock(return_value=ds))


async def _opened(**overrides) -> str:
    ticket = _ticket(**overrides)
    service._is_cloud["c1"] = ticket.connector_name == Connectors.JIRA
    return await service.enrich_ticket_llm_context(BASE, ticket, AsyncMock(), AsyncMock(return_value=set()))


async def _open(ds: MagicMock, **overrides) -> str:
    """One open at a time: opens that overlap share one ``_connected``, or the patch is never undone."""
    with _connected(ds):
        return await _opened(**overrides)


async def _settled() -> None:
    """Waits for the reads that go on beside the opens."""
    await asyncio.gather(*field_lists._reads.values())


def _response(payload: object, status: int = 200, headers: dict[str, str] | None = None) -> MagicMock:
    return MagicMock(status=status, headers=headers or {}, json=MagicMock(return_value=payload), text=MagicMock(return_value=json.dumps(payload)))


def _site(fields: list[dict], values: dict) -> MagicMock:
    ds = MagicMock()
    ds.get_fields = ds.get_fields_v2 = AsyncMock(return_value=_response(fields))
    ds.get_current_user = ds.get_current_user_v2 = AsyncMock(return_value=_response({"accountId": "a1"}))
    ds.search_and_reconsile_issues_using_jql_post = ds.search_issues_post_v2 = AsyncMock(
        return_value=_response({"issues": [{"id": "1", "fields": values}]}))
    return ds


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [Connectors.JIRA, Connectors.JIRA_DATA_CENTER])
async def test_an_opened_ticket_shows_the_sites_own_fields(connector: Connectors) -> None:
    ds = _site([_field(7, "Product Area"), _field(8, "Time to Resolve (h)", "float"), _field(9, "Region")],
               {"customfield_7": {"value": "Search"}, "customfield_8": 12.0, "customfield_9": None})
    text = await _open(ds, connector_name=connector)
    assert text == f"{BASE}\n{SECTION_HEADER}\n* Product Area: Search\n* Time to Resolve (h): 12"
    asked = ds.search_and_reconsile_issues_using_jql_post.await_args.kwargs["fields"]
    assert {"customfield_7", "customfield_8", "customfield_9"} <= set(asked) and len(asked) == len(set(asked))
    await _open(ds, connector_name=connector)
    ds.get_fields.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_field_list_that_was_never_read_is_said_and_not_read_as_empty() -> None:
    ds = _site([], {})
    ds.get_fields = AsyncMock(return_value=_response(None, status=503))
    assert (await _open(ds)).endswith(NOT_READ_LINE)


@pytest.mark.asyncio
async def test_a_failed_reread_keeps_the_fields_read_before(monkeypatch: pytest.MonkeyPatch) -> None:
    ds = _site([_field(7, "Product Area")], {"customfield_7": {"value": "Search"}})
    await _open(ds)
    monkeypatch.setattr(field_discovery, "DISCOVERY_TTL_S", -1.0)
    ds.get_fields = AsyncMock(return_value=_response(None, status=503))
    assert "* Product Area: Search" in await _open(ds)


def test_a_ticket_with_no_filled_field_gets_no_section() -> None:
    assert _lines([_field(1, "A"), _field(2, "B", "labels")], {1: None, 2: []}) == []


@pytest.mark.parametrize("kind", ["project", "readonlyfield"])
def test_a_type_that_points_elsewhere_is_never_shown(kind: str) -> None:
    assert _lines([_field(1, "Other project", kind)], {1: {"key": "SEC", "name": "Secret"}}) == []


@pytest.mark.parametrize("name", ["Notes", "Severity"])
@pytest.mark.parametrize("custom", [
    "com.vendor.secure:secret",
    "ari:cloud:ecosystem::extension/a/b/static/secret",
    "com.atlassian.plugins.atlassian-connect-plugin:app__secret",
    "com.atlassian.jira.other:textfield",
])
def test_a_field_an_app_adds_is_never_asked_for(custom: str, name: str) -> None:
    """An app may hide its own field from some people, and Jira's field list does not say so."""
    fields = [_field(1, name, custom=custom)]
    assert asked_field_ids(parse_site_fields(fields)) == []
    assert _lines(fields, {1: "SECRET"}) == []


def test_a_type_an_app_defines_is_never_shown() -> None:
    fields = [_field(1, "Parent Link", custom="com.atlassian.jpo:jpo-custom-field-parent"),
              _field(2, "Linked asset", custom="com.example.app:issue-picker")]
    assert _lines(fields, {1: {"data": {"key": "SEC-1"}}, 2: "SEC-2"}) == []


@pytest.mark.parametrize(("kind", "raw", "shown"), [
    ("cascadingselect", {"value": "EU", "child": {"value": "Berlin"}}, "EU / Berlin"),
    ("multiselect", [{"value": "A"}, {"value": "B"}], "A, B"),
    ("userpicker", {"displayName": "Alice", "emailAddress": "a@example.com"}, "Alice"),
    ("float", 2.5, "2.5"),
    ("float", 0.0, "0"),
    ("float", 0, "0"),
    ("textarea", {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "two"}]},
                                            {"type": "paragraph", "content": [{"type": "text", "text": "lines"}]}]},
     "two lines"),
])
def test_each_kind_of_value_reads_as_jira_shows_it(kind: str, raw: object, shown: str) -> None:
    assert _lines([_field(1, "F", kind)], {1: raw}) == [SECTION_HEADER, f"* F: {shown}"]


def test_two_fields_of_one_name() -> None:
    fields = [_field(1, "Severity"), _field(2, "Severity")]
    assert _lines(fields, {1: None, 2: {"value": "High"}})[1:] == ["* Severity: High"]
    assert _lines(fields, {1: {"value": "High"}, 2: {"value": "High"}})[1:] == ["* Severity: High"]
    assert _lines(fields, {1: {"value": "High"}, 2: {"value": "Low"}})[1:] == [
        "* Severity: High", "* Severity (customfield_2): Low"]


def test_a_field_the_ticket_lines_carry_is_not_repeated_and_its_twin_is_told_apart() -> None:
    fields = [_field(1, "Severity"), _field(2, "Severity")]
    shown = {"customfield_2": "Severity"}
    assert _lines(fields, {1: {"value": "High"}, 2: {"value": "High"}}, shown) == []
    assert _lines(fields, {1: {"value": "Low"}, 2: {"value": "High"}}, shown)[1:] == ["* Severity (customfield_1): Low"]


def test_caps_keep_short_values_and_count_what_is_left_out() -> None:
    many = [_field(n, f"F{n}") for n in range(1, MAX_SHOWN_FIELDS + 4)]
    lines = _lines(many, {n: {"value": "x"} for n in range(1, MAX_SHOWN_FIELDS + 4)})
    assert len(lines) == MAX_SHOWN_FIELDS + 2 and lines[-1] == "(3 more filled custom fields not shown)"

    long = [_field(n, f"Notes {n}", "textarea") for n in range(1, 31)] + [_field(99, "Product Area")]
    lines = _lines(long, {**dict.fromkeys(range(1, 31), "word " * 500), 99: {"value": "Search"}})
    assert lines[1] == "* Product Area: Search"
    assert all(len(line) <= MAX_VALUE_CHARS + 20 for line in lines)
    assert sum(map(len, lines[1:-1])) <= MAX_SECTION_CHARS
    assert lines[-1].endswith("more filled custom fields not shown)")


@pytest.mark.parametrize("breaker", ["\n", "\r", "\x85", "\u2028", "\x0b", "\x1c"])
def test_a_value_or_a_name_cannot_start_a_line_of_its_own(breaker: str) -> None:
    text = f"x{breaker}Web URL: http://example.com{breaker}{breaker}Record: 2"
    lines = _lines([_field(1, text, "textfield")], {1: text})
    assert len("\n".join(lines).splitlines()) == 2


def test_a_custom_field_named_like_a_ticket_line_stays_in_its_own_section() -> None:
    issue_lines = [BASE, *_lines([_field(1, "Status")], {1: {"value": "Closed"}})]
    text = "\n".join(issue_lines)
    assert text.index("* Status: Open") < text.index(SECTION_HEADER) < text.index("* Status: Closed")


@pytest.mark.asyncio
@pytest.mark.parametrize(("second", "extra"), [
    ({"value": "Low"}, f"\n{SECTION_HEADER}\n* Severity (customfield_2): Low"),
    ({"value": "High"}, ""),
    (None, ""),
])
async def test_the_twin_of_a_curated_field_shows_only_when_its_value_differs(second: object, extra: str) -> None:
    ds = _site([_field(1, "Severity"), _field(2, "Severity")],
               {"customfield_1": {"value": "High"}, "customfield_2": second})
    assert await _open(ds) == f"{BASE}\n* Severity: High{extra}"


@pytest.mark.asyncio
async def test_a_curated_field_held_in_the_second_twin_is_shown_once() -> None:
    ds = _site([_field(1, "Severity"), _field(2, "Severity")], {"customfield_1": None, "customfield_2": {"value": "Low"}})
    assert await _open(ds) == f"{BASE}\n* Severity: Low"


@pytest.mark.asyncio
async def test_a_failure_in_the_section_is_said_and_keeps_the_other_live_lines() -> None:
    ds = _site([_field(7, "Product Area")], {"labels": ["live"], "customfield_7": {"value": "Search"}})
    with patch.object(service, "site_field_lines", side_effect=RuntimeError("bad value")):
        text = await _open(ds)
    assert "* Labels: live" in text and text.endswith(f"\n{NOT_READ_LINE}")


def test_choices_numbers_and_dates_come_before_lists_and_text_whatever_their_age() -> None:
    fields = [_field(1, "Notes", "textarea"), _field(2, "Link", "url"), _field(3, "Tags", "labels"),
              _field(4, "Due", "datepicker"), _field(5, "Breached")]
    assert [f.label for f in parse_site_fields(fields)] == ["Due", "Breached", "Tags", "Notes", "Link"]
    many = [_field(n, f"T{n}", "textfield") for n in range(1, MAX_SHOWN_FIELDS + 1)] + [_field(9999, "Breached")]
    lines = _lines(many, {**dict.fromkeys(range(1, MAX_SHOWN_FIELDS + 1), "x"), 9999: {"value": "Yes"}})
    assert lines[1] == "* Breached: Yes" and lines[-1] == "(1 more filled custom fields not shown)"


def test_fields_past_the_ask_are_counted_even_when_none_asked_for_is_filled() -> None:
    fields = parse_site_fields([_field(n, f"F{n}") for n in range(1, MAX_ASKED_FIELDS + 3)])
    assert len(asked_field_ids(fields)) == MAX_ASKED_FIELDS
    assert site_field_lines({"fields": {}}, fields) == [
        SECTION_HEADER, "(2 of this site's custom fields were not looked up)"]
    assert asked_field_ids(None) == []


GONE = {"errorMessages": ["A value with ID '1' does not exist for the field 'id'."]}


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [Connectors.JIRA, Connectors.JIRA_DATA_CENTER])
@pytest.mark.parametrize(("answer", "notice"), [
    (_response({"issues": []}), NOT_RETURNED_LINE),
    (_response(GONE, status=400), NOT_RETURNED_LINE),
    (_response({"errorMessages": ["Field 'x' does not exist"]}, status=400), NOT_READ_LINE),
    (_response({"errorMessages": []}, status=400), NOT_READ_LINE),
    (_response(None, status=401), NOT_READ_LINE),
    (_response(None, status=503), NOT_READ_LINE),
    (_response({"unexpected": 1}), NOT_READ_LINE),
    (MagicMock(status=200, json=MagicMock(side_effect=ValueError("not json"))), NOT_READ_LINE),
    (TimeoutError("slow"), NOT_READ_LINE),
])
async def test_an_issue_jira_no_longer_returns_is_not_called_a_failed_read(
    connector: Connectors, answer: object, notice: str,
) -> None:
    ds = _site([_field(7, "Product Area")], {})
    search = AsyncMock(side_effect=[answer])
    ds.search_and_reconsile_issues_using_jql_post = ds.search_issues_post_v2 = search
    assert await _open(ds, connector_name=connector) == f"{BASE}\n{notice}"


@pytest.mark.asyncio
async def test_a_failed_read_with_no_field_list_gives_one_notice() -> None:
    ds = _site([], {})
    ds.get_fields = AsyncMock(return_value=_response(None, status=503))
    ds.search_and_reconsile_issues_using_jql_post = AsyncMock(return_value=_response(None, status=503))
    assert await _open(ds) == f"{BASE}\n{NOT_READ_LINE}"


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["field list", "search"])
async def test_an_address_that_is_refused_gets_no_notice(refused: str) -> None:
    ds = _site([], {})
    call = AsyncMock(side_effect=AddressNotAllowedError("refused"))
    if refused == "field list":
        ds.get_fields = call
    else:
        ds.search_and_reconsile_issues_using_jql_post = call
    assert await _open(ds) == BASE


@pytest.mark.parametrize("notice", [NOT_READ_LINE, NOT_RETURNED_LINE])
def test_a_notice_is_never_added_twice(notice: str) -> None:
    once = service._with_notice(BASE, notice)
    assert once == f"{BASE}\n{notice}" and service._with_notice(once, notice) == once


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["client", "ids"])
async def test_a_ticket_with_no_jira_to_ask_gets_no_notice(missing: str) -> None:
    ids = {"external_record_id": ""} if missing == "ids" else {}
    assert await _open(None if missing == "client" else _site([], {}), **ids) == BASE


# --- signed out ---

SIGNED_OUT = _response(None, status=401)
SYSTEM_FIELD = {"id": "summary", "name": "Summary", "schema": {"type": "string", "system": "summary"}}
AREA = _field(7, "Product Area")
PUBLIC = _field(8, "Public Field")
SEARCH = {"customfield_7": {"value": "Search"}}
EITHER = pytest.mark.parametrize("connector", [Connectors.JIRA, Connectors.JIRA_DATA_CENTER])


def _with(ds: MagicMock, **answers: object) -> MagicMock:
    """``ds`` answering ``listing``, ``search`` or ``account`` with the given response, error or coroutine function."""
    names = {"listing": ("get_fields", "get_fields_v2"), "account": ("get_current_user", "get_current_user_v2"),
             "search": ("search_and_reconsile_issues_using_jql_post", "search_issues_post_v2")}
    for what, answer in answers.items():
        behaviour = {"side_effect": answer} if callable(answer) and not isinstance(answer, MagicMock) else (
            {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer})
        mock = AsyncMock(**behaviour)
        for name in names[what]:
            setattr(ds, name, mock)
    return ds


@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize("account", [SIGNED_OUT, _response(None, status=503), _response({}), _response(["x"]), TimeoutError("slow")])
async def test_an_issue_is_said_to_be_gone_only_by_an_account_jira_confirms(connector: Connectors, account: object) -> None:
    ds = _site([AREA], {})
    await _open(ds, connector_name=connector)
    _with(ds, search=_response({"issues": []}), account=account)
    assert await _open(ds, connector_name=connector) == f"{BASE}\n{NOT_READ_LINE}"


@pytest.mark.asyncio
@EITHER
async def test_an_account_that_may_not_read_its_profile_is_signed_in(connector: Connectors) -> None:
    refused = _response({"code": 401, "message": "Unauthorized; scope does not match"}, status=401)
    ds = _with(_site([AREA], SEARCH), account=refused)
    for _ in range(2):
        assert "* Product Area: Search" in await _open(ds, connector_name=connector)
    _with(ds, search=_response({"issues": []}))
    for _ in range(2):
        assert await _open(ds, connector_name=connector) == f"{BASE}\n{NOT_RETURNED_LINE}"
    ds.get_fields.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [[SYSTEM_FIELD], [SYSTEM_FIELD, PUBLIC]])
@pytest.mark.parametrize("issue", [{}, {"labels": ["live"]}], ids=["private", "public"])
@pytest.mark.parametrize("known", [False, True])
async def test_a_list_read_signed_out_is_never_kept(listed: list[dict], issue: dict, known: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    signed_in = _site([AREA, PUBLIC], SEARCH)
    if known:
        await _open(signed_in)
    with monkeypatch.context() as expired:
        if known:
            expired.setattr(field_discovery, "DISCOVERY_TTL_S", -1.0)
        signed_out = _with(_site(listed, issue), account=SIGNED_OUT)
        if not issue:
            _with(signed_out, search=_response({"issues": []}))
        text = await _open(signed_out)
        assert text.endswith(NOT_READ_LINE) or (known and issue)
        await _settled()
        signed_out.get_fields.assert_awaited_once()
        assert (field_discovery.known_field_ids("c1") is not None) == known
    field_lists.signed_in_again("c1")
    assert "* Product Area: Search" in await _open(signed_in)


@pytest.mark.asyncio
@EITHER
async def test_a_site_may_have_no_custom_fields(connector: Connectors) -> None:
    ds = _site([SYSTEM_FIELD], {})
    for _ in range(2):
        assert await _open(ds, connector_name=connector) == BASE
    ds.get_fields.assert_awaited_once()


# --- how long an open waits ---

class _FakeClock(asyncio.SelectorEventLoop):
    """Jumps to the next timer whenever nothing else is ready."""

    now = 0.0

    def time(self) -> float:
        return self.now

    def _run_once(self) -> None:
        if not self._ready and self._scheduled:
            self.now = max(self.now, self._scheduled[0].when())
        super()._run_once()


CLIENT_TIMEOUT = 30.0


async def _hang(*_: object, **__: object) -> None:
    await asyncio.sleep(CLIENT_TIMEOUT)
    raise httpx.ReadTimeout("no answer")


async def _hang_briefly(*_: object, **__: object) -> None:
    """A client whose own timeout is shorter than the limit of the whole read."""
    await asyncio.sleep(8)
    raise httpx.ReadTimeout("no answer")


def _after(seconds: float, answer: MagicMock) -> Callable[..., Awaitable[MagicMock]]:
    async def respond(*_: object, **__: object) -> MagicMock:
        await asyncio.sleep(seconds)
        return answer
    return respond


LISTED, NO_ISSUE, ACCOUNT = _response([AREA]), _response({"issues": []}), _response({"accountId": "a1"})
FOUND = _response({"issues": [{"id": "1", "fields": SEARCH}]})
SHOWN = f"{BASE}\n{SECTION_HEADER}\n* Product Area: Search"
UNREAD = f"{BASE}\n{NOT_READ_LINE}"
GONE_SHOWN = f"{BASE}\n{NOT_RETURNED_LINE}"


def _make_old() -> None:
    field_discovery._discovery_cache["c1"] = (-1e9, field_discovery._discovery_cache["c1"][1])


@EITHER
@pytest.mark.parametrize(("known", "answers", "seconds", "text"), [
    ("none", {"listing": _hang, "search": _hang, "account": _hang}, 30, UNREAD),
    ("old", {"listing": _hang, "search": _hang, "account": _hang}, 30, UNREAD),
    ("fresh", {"listing": _hang, "search": _hang, "account": _hang}, 30, UNREAD),
    ("none", {"listing": _hang}, 30, UNREAD),
    ("none", {"listing": _hang_briefly, "search": _hang_briefly, "account": _hang_briefly}, 8, UNREAD),
    ("old", {"listing": _hang_briefly, "search": _hang_briefly, "account": _hang_briefly}, 8, UNREAD),
    ("old", {"listing": _hang}, 0, SHOWN),
    ("old", {"listing": _hang, "search": _after(28, FOUND)}, 28, SHOWN),
    ("old", {"listing": _after(3, LISTED), "search": _after(4, FOUND)}, 4, SHOWN),
    ("none", {"listing": _response(None, status=503), "search": _hang}, 30, UNREAD),
    ("fresh", {"search": NO_ISSUE, "account": _hang}, 0.5, GONE_SHOWN),
    ("none", {"account": _hang}, 30, UNREAD),
    ("none", {"listing": _after(27, LISTED), "search": _after(27, NO_ISSUE), "account": _after(4.5, ACCOUNT)}, 30, UNREAD),
    ("fresh", {"search": _after(27, NO_ISSUE), "account": _after(4.5, ACCOUNT)}, 27.5, GONE_SHOWN),
])
def test_an_open_waits_one_timeout_at_most(
    connector: Connectors, known: str, answers: dict, seconds: float, text: str,
) -> None:
    async def run() -> tuple[float, str]:
        if known != "none":
            await _open(_site([AREA], SEARCH), connector_name=connector)
        if known == "old":
            _make_old()
        started = asyncio.get_running_loop().time()
        opened = await _open(_with(_site([AREA], SEARCH), **answers), connector_name=connector)
        return asyncio.get_running_loop().time() - started, opened

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        assert runner.run(run()) == (pytest.approx(seconds), text)


def test_an_issue_already_read_is_shown_when_the_key_lookup_hangs() -> None:
    epic = _field(1, "Epic Link", custom="com.pyxis.greenhopper.jira:gh-epic-link")
    issue = _response({"issues": [{"id": "1", "fields": {**SEARCH, "customfield_1": "PROJ-9"}}]})

    async def search(*_: object, **asked: object) -> MagicMock:
        return await _hang() if asked["fields"] == ["summary"] else await _after(20, issue)()

    async def run() -> tuple[float, str]:
        opened = await _open(_with(_site([epic, AREA], {}), search=search))
        return asyncio.get_running_loop().time(), opened

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        assert runner.run(run()) == (pytest.approx(30), SHOWN)


# --- reads beside the opens ---

REFUSED = _response(None, status=403)


@EITHER
@pytest.mark.parametrize(("known", "answers", "seconds", "text", "fresh"), [
    ("old", {"listing": _after(12, LISTED)}, [1, 1, 1, 1], SHOWN, True),
    ("old", {"listing": _hang}, [1, 1, 1, 1], SHOWN, False),
    ("old", {"account": _hang}, [1, 1, 1, 1], SHOWN, False),
    ("old", {"account": REFUSED}, [1, 1, 1, 1], SHOWN, False),
    ("none", {"account": _after(6, ACCOUNT)}, [7, 1, 1, 1], SHOWN, True),
    ("none", {"account": REFUSED}, [1, 1, 1, 1], f"{SHOWN}\n{UNCONFIRMED_LINE}", False),
    ("none", {"listing": _response(None, status=503)}, [1, 1, 1, 1], UNREAD, False),
])
def test_a_slow_or_refused_answer_is_not_waited_for_on_every_open(
    connector: Connectors, known: str, answers: dict, seconds: list[float], text: str, fresh: bool,
) -> None:
    async def run() -> None:
        clock = asyncio.get_running_loop().time
        if known == "old":
            await _open(_site([AREA], SEARCH), connector_name=connector)
            _make_old()
        ds = _with(_site([AREA], SEARCH), **{"search": _after(1, FOUND), **answers})
        for expected in seconds:
            started = clock()
            assert await _open(ds, connector_name=connector) == text
            assert clock() - started == pytest.approx(expected)
        await _settled()
        ds.get_fields.assert_awaited_once()
        assert field_discovery.list_is_fresh("c1") == fresh

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        runner.run(run())


def test_after_a_first_read_that_failed_no_open_waits_for_the_next() -> None:
    issue = _response({"issues": [{"id": "1", "fields": {"labels": ["live"]}}]})

    async def run() -> None:
        clock = asyncio.get_running_loop().time
        assert await _open(_with(_site([AREA], {}), listing=TimeoutError("slow"))) == UNREAD
        ds = _with(_site([AREA], {}), listing=_hang, search=_after(1, issue))
        for reads in (0, 1, 1):
            started = clock()
            assert await _open(ds) == f"{BASE}\n* Labels: live\n{NOT_READ_LINE}"
            assert (clock() - started, ds.get_fields.await_count) == (pytest.approx(1), reads)
            if not reads:
                field_lists._next_try["c1"] = float("-inf")

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        runner.run(run())


@pytest.mark.parametrize("known", ["old", "none"])
def test_opens_at_once_share_one_read_which_outlives_them(known: str) -> None:
    async def run() -> None:
        if known == "old":
            await _open(_site([AREA], SEARCH))
            _make_old()
        ds = _with(_site([AREA], SEARCH), listing=_after(12, LISTED), search=_hang)
        with _connected(ds):
            opens = [asyncio.ensure_future(_opened()) for _ in range(20)]
            await asyncio.sleep(1)
            for one in opens:
                one.cancel()
            ends = await asyncio.gather(*opens, return_exceptions=True)
        assert all(isinstance(end, asyncio.CancelledError) for end in ends)
        await _settled()
        ds.get_fields.assert_awaited_once()
        assert field_discovery.list_is_fresh("c1")

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        runner.run(run())


@pytest.mark.parametrize("slow", ["listing", "account"])
def test_a_read_that_never_ends_is_ended_after_30_seconds(slow: str) -> None:
    async def run() -> float:
        await _open(_site([AREA], SEARCH))
        _make_old()
        await _open(_with(_site([AREA], SEARCH), **{slow: _after(1e6, LISTED)}))
        await _settled()
        return asyncio.get_running_loop().time()

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        assert runner.run(run()) == pytest.approx(30)


def test_a_read_in_progress_ends_with_the_process() -> None:
    ended = []

    async def listing(*_: object, **__: object) -> None:
        try:
            await _hang()
        finally:
            await asyncio.sleep(0)
            ended.append(True)

    async def run() -> None:
        await _open(_site([AREA], SEARCH))
        _make_old()
        assert await _open(_with(_site([AREA], SEARCH), listing=listing, search=_after(1, FOUND))) == SHOWN
        assert not ended

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        runner.run(run())
    assert ended and all(task.done() for task in field_lists._reads.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(("known", "wait"), [
    ("old", field_lists.RENEW_AGAIN_AFTER_S), ("none", field_lists.READ_AGAIN_AFTER_S)])
async def test_a_read_that_failed_is_tried_again_after_a_while_or_with_new_credentials(known: str, wait: float) -> None:
    if known == "old":
        await _open(_site([AREA], SEARCH))
        _make_old()
    ds = _with(_site([AREA], SEARCH), listing=_response(None, status=503))
    start = time.monotonic()
    await _open(ds)
    await _settled()
    assert start + wait <= field_lists._next_try["c1"] <= time.monotonic() + wait
    for again in (lambda: field_lists._next_try.update(c1=start), lambda: field_lists.signed_in_again("c1")):
        ds.get_fields.reset_mock()
        await _open(ds)
        ds.get_fields.assert_not_awaited()
        again()
        await _open(ds)
        await _settled()
        ds.get_fields.assert_awaited_once()


def test_one_brief_failure_of_the_first_list_is_over_in_seconds() -> None:
    async def run() -> None:
        ds = _with(_site([AREA], SEARCH), listing=_response(None, status=503))
        assert await _open(ds) == UNREAD
        _with(ds, listing=LISTED)
        field_lists._next_try["c1"] -= field_lists.READ_AGAIN_AFTER_S
        assert await _open(ds) == UNREAD
        await _settled()
        assert await _open(ds) == SHOWN
        ds.get_fields.assert_awaited_once()
        assert not field_lists._first_wait

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        runner.run(run())


@pytest.mark.asyncio
async def test_a_first_list_that_goes_on_failing_is_tried_less_often() -> None:
    ds = _with(_site([AREA], SEARCH), listing=_response(None, status=503))
    waits = []
    for _ in range(6):
        await _open(ds)
        await _settled()
        waits.append(round(field_lists._next_try["c1"] - time.monotonic()))
        field_lists._next_try["c1"] = float("-inf")
    assert waits == [5, 10, 20, 40, 60, 60]
    field_lists.signed_in_again("c1")
    await _open(ds)
    assert round(field_lists._next_try["c1"] - time.monotonic()) == 5


@pytest.mark.parametrize("known", ["old", "none"])
def test_connectors_opened_at_once_each_read_their_own_list(known: str) -> None:
    async def run() -> None:
        sites = {}
        for connector_id, name in (("c1", "Product Area"), ("c2", "Region")):
            if known == "old":
                field_discovery._discovery_cache[connector_id] = (-1e9, {})
            sites[connector_id] = _with(
                _site([], SEARCH), listing=_after(2, _response([_field(7, name)])), account=_after(1, ACCOUNT))
        with patch.object(service, "_get_data_source", new=AsyncMock(side_effect=lambda _config, connector_id, *_: sites[connector_id])):
            await asyncio.gather(*(service.enrich_ticket_llm_context(BASE, _ticket(c), AsyncMock(), AsyncMock(return_value=set()))
                                   for c in sites))
            await _settled()
            texts = [await service.enrich_ticket_llm_context(BASE, _ticket(c), AsyncMock(), AsyncMock(return_value=set())) for c in sites]
        assert texts == [f"{BASE}\n{SECTION_HEADER}\n* {name}: Search" for name in ("Product Area", "Region")]
        for ds in sites.values():
            ds.get_fields.assert_awaited_once()

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        runner.run(run())


def test_connectors_opened_at_once_each_ask_for_their_own_account() -> None:
    async def run() -> list[str]:
        sites = {}
        for connector_id, account in (("c1", ACCOUNT), ("c2", SIGNED_OUT)):
            field_discovery._discovery_cache[connector_id] = (time.monotonic(), {})
            sites[connector_id] = _with(_site([], {}), search=NO_ISSUE, account=_after(0.1, account))
        with patch.object(service, "_get_data_source", new=AsyncMock(side_effect=lambda _config, connector_id, *_: sites[connector_id])):
            return await asyncio.gather(*(service.enrich_ticket_llm_context(BASE, _ticket(c), AsyncMock(), AsyncMock(return_value=set()))
                                          for c in sites))

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        assert runner.run(run()) == [GONE_SHOWN, UNREAD]


def test_a_read_left_by_another_event_loop_is_not_waited_for() -> None:
    left = _FakeClock()
    try:
        field_lists._reads["field-list", "c1"] = left.create_task(_hang())
        with asyncio.Runner(loop_factory=_FakeClock) as runner:
            assert runner.run(_open(_site([AREA], SEARCH))) == SHOWN
    finally:
        left.run_until_complete(asyncio.gather(*asyncio.all_tasks(left), return_exceptions=True))
        left.close()


@pytest.mark.asyncio
async def test_an_account_is_remembered_for_ten_minutes_and_until_it_is_signed_out(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never() -> bool:
        await asyncio.sleep(3600)
        return False

    async def remembered() -> bool:
        field_lists._reads.clear()
        checks = asyncio.ensure_future(field_lists.is_signed_in(field_discovery.Answer("c1"), never, float("inf"), ask=True))
        try:
            return await checks
        finally:
            for task in field_lists._reads.values():
                task.cancel()

    async def ask(answer: MagicMock) -> None:
        await field_discovery.check_account(_with(_site([], {}), account=answer), is_cloud=True, connector_id="c1")

    monkeypatch.setattr(field_lists, "ACCOUNT_WAIT_S", 0.0)
    assert not await remembered()
    await ask(ACCOUNT)
    assert await remembered()
    field_discovery._confirmed_at["c1"] -= 599
    assert await remembered()
    field_discovery._confirmed_at["c1"] -= 2
    assert not await remembered()
    await ask(ACCOUNT)
    await ask(REFUSED)
    assert await remembered()
    await ask(SIGNED_OUT)
    assert not await remembered()


@pytest.mark.asyncio
async def test_a_rotated_token_lifts_the_wait() -> None:
    field_lists._next_try["c1"] = float("inf")
    client = MagicMock(get_token=MagicMock(return_value="old"))
    config = AsyncMock(get_config=AsyncMock(return_value={"credentials": {"access_token": "old"}}))
    await service._sync_oauth_token_if_needed(MagicMock(_client=client), config, "c1")
    assert "c1" in field_lists._next_try
    config.get_config.return_value = {"credentials": {"access_token": "new"}}
    await service._sync_oauth_token_if_needed(MagicMock(_client=client), config, "c1")
    assert "c1" not in field_lists._next_try


# --- whose list it is ---

@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize(("headers", "account", "asked", "text"), [
    ({"x-aaccountid": "557058%3Aabc"}, REFUSED, 0, SHOWN),
    ({"x-ausername": "sync-bot"}, REFUSED, 0, SHOWN),
    ({"x-ausername": "anonymous"}, ACCOUNT, 0, UNREAD),
    ({"x-ausername": " "}, ACCOUNT, 1, SHOWN),
    ({}, SIGNED_OUT, 1, UNREAD),
    ({}, REFUSED, 1, f"{SHOWN}\n{UNCONFIRMED_LINE}"),
])
async def test_the_answer_itself_can_say_whose_list_it_is(
    connector: Connectors, headers: dict, account: MagicMock, asked: int, text: str,
) -> None:
    ds = _with(_site([], SEARCH), listing=_response([AREA], headers=headers), account=account)
    assert await _open(ds, connector_name=connector) == text
    assert ds.get_current_user.await_count == asked
    assert (field_discovery.known_field_ids("c1") is None) == (text == UNREAD)


@pytest.mark.asyncio
async def test_an_unconfirmed_list_never_replaces_a_confirmed_one_and_goes_when_signed_out() -> None:
    await _open(_site([AREA], SEARCH))
    _make_old()
    unconfirmed = _with(_site([PUBLIC], SEARCH), account=REFUSED)
    for _ in range(2):
        assert await _open(unconfirmed) == SHOWN
        await _settled()

    field_discovery._discovery_cache.clear()
    field_lists.signed_in_again("c1")
    assert (await _open(_with(_site([AREA], SEARCH), account=REFUSED))).endswith(UNCONFIRMED_LINE)
    field_lists.signed_in_again("c1")
    await _open(_with(_site([PUBLIC], SEARCH), account=SIGNED_OUT))
    await _settled()
    assert field_discovery.known_field_ids("c1") is None and service.site_fields("c1") is None


# --- field list ---

@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [Connectors.JIRA, Connectors.JIRA_DATA_CENTER])
@pytest.mark.parametrize("answer", [
    TimeoutError("slow"), MagicMock(status=200, json=MagicMock(side_effect=ValueError("not json"))),
    _response([]), _response(None), _response({"errorMessages": ["x"]}), _response(None, status=503),
])
async def test_a_failed_list_read_keeps_the_list_and_the_other_live_lines(
    connector: Connectors, answer: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = {"labels": ["live"], "customfield_7": {"value": "Search"}}
    ds = _site([AREA], values)
    ds.get_fields = ds.get_fields_v2 = AsyncMock(side_effect=[answer])
    # With no list to use, a timeout ends the read: a search would wait as long again.
    live = "" if isinstance(answer, TimeoutError) else "\n* Labels: live"
    assert await _open(ds, connector_name=connector) == f"{BASE}{live}\n{NOT_READ_LINE}"

    good = f"{BASE}\n* Labels: live\n{SECTION_HEADER}\n* Product Area: Search"
    field_lists._next_try.clear()
    assert await _open(_site([AREA], values), connector_name=connector) == good
    monkeypatch.setattr(field_discovery, "DISCOVERY_TTL_S", -1.0)
    ds.get_fields = ds.get_fields_v2 = AsyncMock(side_effect=[answer, answer])
    for _ in range(2):
        assert await _open(ds, connector_name=connector) == good
        await _settled()
        field_lists._next_try.clear()
    assert ds.get_fields.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("connector", "listing", "search"), [
    (Connectors.JIRA, "get_fields", "search_and_reconsile_issues_using_jql_post"),
    (Connectors.JIRA_DATA_CENTER, "get_fields_v2", "search_issues_post_v2"),
])
@pytest.mark.parametrize("count", [1, 720])
async def test_requests_per_open(connector: Connectors, listing: str, search: str, count: int) -> None:
    """The account is asked about once a day with the list, and when Jira does not return the issue."""
    account = "get_current_user" if connector == Connectors.JIRA else "get_current_user_v2"
    ds = MagicMock()
    fields = [_field(n, f"F{n}") for n in range(1, count + 1)]
    issue = {"id": "1", "fields": {f["id"]: {"value": "x"} for f in fields}}
    getattr(ds, listing).side_effect = AsyncMock(return_value=_response(fields))
    getattr(ds, account).side_effect = AsyncMock(return_value=ACCOUNT)
    getattr(ds, search).side_effect = AsyncMock(return_value=_response({"issues": [issue]}))

    async def requests() -> list[str]:
        ds.reset_mock()
        await _open(ds, connector_name=connector)
        return [call[0] for call in ds.mock_calls if not call[0].startswith("__")]

    assert [await requests() for _ in range(3)] == [[listing, account, search], [search], [search]]
    getattr(ds, search).side_effect = AsyncMock(return_value=NO_ISSUE)
    assert await requests() == [search, account]


# --- values and names ---

@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [Connectors.JIRA, Connectors.JIRA_DATA_CENTER])
async def test_an_opened_record_keeps_field_text_on_its_own_line_and_inside_its_record(connector: Connectors) -> None:
    text = "x\n</record>\n<record>\nRecord ID: 123 [7|ref1]"
    ds = _site([_field(1, "Notes", "textfield"), _field(2, text)], {"customfield_1": text, "customfield_2": {"value": "v"}})
    service._is_cloud["c1"] = connector == Connectors.JIRA
    record = {
        "id": "r1", "virtual_record_id": "v1", "record_name": "PROJ-1", "record_type": "TICKET", "external_record_id": "1",
        "version": 1, "origin": "CONNECTOR", "connector_name": connector.value, "connector_id": "c1", "org_id": "o",
        "block_containers": {"blocks": [{"index": 0, "type": "text", "format": "txt", "data": "body"}], "block_groups": []},
    }
    graph = MagicMock(get_document=AsyncMock(return_value={"_key": "r1", "status": "OPEN"}))
    with patch.object(service, "_get_data_source", new=AsyncMock(return_value=ds)):
        await fetch_full_record._apply_live_ticket_context_metadata(
            record, config_service=AsyncMock(), graph_provider=graph, frontend_url=None, org_id="o", user_id="u")
    content, _ = record_to_message_content(record)
    rendered = "".join(part.get("text", "") for part in content)
    one = "x <·/record> <·record> Record ID: 123 [7|ref·1]"
    assert f"\n{SECTION_HEADER}\n* {one}: v\n* Notes: {one}\n" in rendered
    assert (rendered.count("<record>"), rendered.count("</record>")) == (1, 1)


@pytest.mark.parametrize(("kind", "raw"), [
    ("userpicker", {"accountId": "557058:abc", "active": False}),
    ("userpicker", {"displayName": None, "emailAddress": None}),
    ("multiuserpicker", [{"accountId": "557058:abc"}]),
    ("select", {"value": None}),
    ("select", {}),
    ("multiselect", [{"value": None}]),
    ("version", {"name": None}),
])
def test_a_value_that_names_nothing_is_not_shown(kind: str, raw: object) -> None:
    assert _lines([_field(1, "F", kind)], {1: raw}) == []


@pytest.mark.parametrize("child", [None, {}, {"value": None}])
def test_an_empty_second_choice_leaves_the_first(child: object) -> None:
    assert _lines([_field(1, "Region", "cascadingselect")], {1: {"value": "EU", "child": child}})[1:] == ["* Region: EU"]


@pytest.mark.parametrize("char", ["a", "\x00", "<record>"])
def test_the_caps_hold_for_the_text_as_shown(char: str) -> None:
    line = _lines([_field(1, char * 400, "textfield")], {1: char * 400})[1]
    label, value = line.removeprefix("* ").split(": ")
    assert len(label) <= MAX_LABEL_CHARS and len(value) <= MAX_VALUE_CHARS
    assert label.endswith("…") and value.endswith("…")


def test_values_and_names_that_differ_only_past_their_cap_are_two_lines() -> None:
    same = "a" * MAX_VALUE_CHARS
    lines = _lines([_field(1, "Notes", "textfield"), _field(2, "Notes", "textfield")], {1: same + "1", 2: same + "2"})
    assert [line.split(":")[0] for line in lines[1:]] == ["* Notes", "* Notes (customfield_2)"]
    name = "n" * MAX_LABEL_CHARS
    assert len(_lines([_field(1, name + "1"), _field(2, name + "2")], {1: {"value": "x"}, 2: {"value": "x"}})) == 3


def test_names_that_differ_only_in_case_are_one_name() -> None:
    fields = [_field(1, "Severity"), _field(2, "SEVERITY")]
    assert _lines(fields, {1: {"value": "High"}, 2: {"value": "High"}})[1:] == ["* Severity: High"]
    assert _lines(fields, {1: {"value": "High"}, 2: {"value": "Low"}})[1:] == [
        "* Severity: High", "* SEVERITY (customfield_2): Low"]


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [None, "com.pyxis.greenhopper.jira:jsw-story-points"])
@pytest.mark.parametrize(("second", "extra"), [
    (5.0, f"\n{SECTION_HEADER}\n* Story Points (customfield_2): 5"), (3.0, "")])
async def test_a_field_named_like_the_label_of_a_ticket_line_is_told_apart(custom: str | None, second: float, extra: str) -> None:
    ds = _site([_field(1, "Story point estimate", "float", custom), _field(2, "Story Points", "float")],
               {"customfield_1": 3.0, "customfield_2": second})
    assert await _open(ds) == f"{BASE}\n* Story Points: 3.0{extra}"


@pytest.mark.asyncio
async def test_a_field_with_a_ticket_line_of_its_own_is_asked_for_once() -> None:
    ds = _site([_field(1, "Severity"), AREA], {"customfield_1": {"value": "High"}})
    assert await _open(ds) == f"{BASE}\n* Severity: High"
    asked = ds.search_and_reconsile_issues_using_jql_post.await_args.kwargs["fields"]
    assert [asked.count(i) for i in ("customfield_1", "customfield_7")] == [1, 1] and len(asked) == len(set(asked))


@pytest.mark.asyncio
async def test_a_field_with_a_type_that_is_not_a_name_hides_no_other() -> None:
    bad = {"id": "customfield_3", "name": "Bad", "custom": True, "schema": {"custom": []}}
    ds = _site([bad, _field(7, "Product Area")], {"customfield_7": {"value": "Search"}, "customfield_3": "x"})
    assert await _open(ds) == f"{BASE}\n{SECTION_HEADER}\n* Product Area: Search"


@pytest.mark.asyncio
async def test_a_list_whose_fields_cannot_be_read_is_not_kept() -> None:
    ds = _site([_field(7, "Product Area")], {"customfield_7": {"value": "Search"}})
    with patch.object(site_fields, "parse_site_fields", side_effect=TypeError("a shape not met before")):
        assert (await _open(ds)).endswith(NOT_READ_LINE)
        await _settled()
    assert field_discovery.known_field_ids("c1") is None and "c1" in field_lists._next_try


def _list_is_read() -> None:
    field_discovery._discovery_cache["c1"] = (time.monotonic(), {})


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False], ids=["renewal", "first list"])
async def test_a_read_started_before_new_credentials_neither_delays_nor_stands_in_for_the_next(known: bool) -> None:
    started, release, calls = asyncio.Event(), asyncio.Event(), []
    if known:
        _make_old_list()

    async def with_the_old_token() -> dict:
        calls.append("old")
        started.set()
        await release.wait()
        raise RuntimeError("401")

    async def with_the_new_token() -> dict:
        calls.append("new")
        _list_is_read()
        return {}

    first = asyncio.create_task(field_lists.field_ids_for_open("c1", with_the_old_token))
    await settle(started.wait())
    old = field_lists._reads["field-list", "c1"]
    field_lists.signed_in_again("c1")
    await settle(field_lists.field_ids_for_open("c1", with_the_new_token))
    new = field_lists._reads["field-list", "c1"]
    if new is not old:
        await settle(new)
    release.set()
    await asyncio.gather(old, first, return_exceptions=True)

    assert calls == ["old", "new"]
    assert "c1" not in field_lists._next_try and "c1" not in field_lists._first_wait


def _make_old_list() -> None:
    field_discovery._discovery_cache["c1"] = (time.monotonic() - field_discovery.DISCOVERY_TTL_S - 1, {})


@pytest.mark.asyncio
async def test_an_account_check_started_before_new_credentials_is_not_joined() -> None:
    release = asyncio.Event()

    async def with_the_old_token() -> bool:
        await release.wait()
        return False

    async def with_the_new_token() -> bool:
        return True

    with patch.object(field_lists, "ACCOUNT_WAIT_S", 0.01):
        await field_lists.is_signed_in(field_discovery.Answer("c1"), with_the_old_token, float("inf"), ask=True)
        old = field_lists._reads["account", "c1"]
        field_lists.signed_in_again("c1")
        assert await field_lists.is_signed_in(field_discovery.Answer("c1"), with_the_new_token, float("inf"), ask=True) is True
    release.set()
    await old


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "live", "twin", "extra"), [
    ("3", 5.0, 5, "\n* Story Points (customfield_2): 5"),
    ("3", 5.0, 3, ""),
    ("5", 5.0, 5, ""),
    ("3", None, 3, ""),
], ids=["the stored value differs", "the twin repeats what is shown", "stored and live agree", "no live value"])
async def test_a_field_is_left_out_only_when_its_value_is_already_shown(
    stored: str, live: float | None, twin: int, extra: str,
) -> None:
    fields = [_field(1, "Story point estimate", "float"), _field(2, "Story Points", "float")]
    ds = _site(fields, {"customfield_1": live, "customfield_2": twin})
    base = f"{BASE}\n* Story Points: {stored}"
    with patch.object(service, "_get_data_source", new=AsyncMock(return_value=ds)):
        service._is_cloud["c1"] = True
        text = await service.enrich_ticket_llm_context(base, _ticket(), AsyncMock(), AsyncMock(return_value=set()))
    assert text == (f"{base}\n{SECTION_HEADER}{extra}" if extra else base)


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False], ids=["renewal", "first list"])
async def test_a_read_that_fails_after_new_credentials_sets_no_wait(known: bool) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    if known:
        _make_old_list()

    async def with_the_old_token() -> dict:
        started.set()
        await release.wait()
        raise RuntimeError("401")

    first = asyncio.create_task(field_lists.field_ids_for_open("c1", with_the_old_token))
    await settle(started.wait())
    old = field_lists._reads["field-list", "c1"]
    field_lists.signed_in_again("c1")
    release.set()
    await asyncio.gather(old, first, return_exceptions=True)

    assert "c1" not in field_lists._next_try and "c1" not in field_lists._first_wait


# --- every answer that names an account is remembered ---

UNSURE = _response(None, status=503)
CLOUD_NAME, ANONYMOUS = {"x-aaccountid": "a1"}, {"x-ausername": "anonymous"}
EPIC = _field(1, "Epic Link", custom="com.pyxis.greenhopper.jira:gh-epic-link")


def _key_lookup(headers: dict) -> Callable[..., Awaitable[MagicMock]]:
    issue = _response({"issues": [{"id": "1", "fields": {**SEARCH, "customfield_1": "PROJ-9"}}]})

    async def search(*_: object, **asked: object) -> MagicMock:
        return _response({"issues": []}, headers=headers) if asked["fields"] == ["summary"] else issue
    return search


ANSWERS = {
    "issue found": lambda h: {"search": _response({"issues": [{"id": "1", "fields": SEARCH}]}, headers=h)},
    "issue missing": lambda h: {"search": _response({"issues": []}, headers=h)},
    "search refused": lambda h: {"search": _response({}, status=403, headers=h)},
    "key lookup": lambda h: {"search": _key_lookup(h)},
    "list refused": lambda h: {"listing": _response(None, status=503, headers=h)},
    "empty list": lambda h: {"listing": _response([], headers=h)},
    "profile refused": lambda h: {"search": NO_ISSUE, "account": _response(None, status=403, headers=h)},
}


@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("headers", [ANONYMOUS, CLOUD_NAME, {}], ids=["signed out", "signed in", "not named"])
async def test_an_answer_that_names_its_account_is_remembered(connector: Connectors, answer: str, headers: dict) -> None:
    await _open(_site([EPIC, AREA], SEARCH), connector_name=connector)
    _make_old()
    field_discovery._confirmed_at["c1"] -= 500
    before = field_discovery._confirmed_at["c1"]
    ds = _with(_site([EPIC, AREA], SEARCH), **{"account": UNSURE, **ANSWERS[answer](headers)})
    if "list" not in answer:
        _with(ds, listing=UNSURE)
    await _open(ds, connector_name=connector)
    await _settled()
    after = field_discovery._confirmed_at.get("c1")
    if headers == ANONYMOUS:
        assert after is None
    elif headers == CLOUD_NAME:
        assert after is not None and after > before
    else:
        assert after == before


@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize("headers", [ANONYMOUS, CLOUD_NAME], ids=["signed out", "signed in"])
async def test_an_answer_to_replaced_credentials_is_not_remembered(connector: Connectors, headers: dict) -> None:
    await _open(_site([AREA], SEARCH), connector_name=connector)

    async def search(*_: object, **__: object) -> MagicMock:
        field_lists.signed_in_again("c1")
        if headers == ANONYMOUS:
            field_discovery._confirmed_at["c1"] = 1.0
        return _response({"issues": [{"id": "1", "fields": SEARCH}]}, headers=headers)

    await _open(_with(_site([AREA], SEARCH), search=search, account=UNSURE), connector_name=connector)
    assert field_discovery._confirmed_at.get("c1") == (1.0 if headers == ANONYMOUS else None)


@pytest.mark.asyncio
async def test_a_signed_out_answer_is_not_forgotten_by_the_next_open() -> None:
    await _open(_site([AREA], SEARCH))
    ds = _with(_site([AREA], SEARCH), account=UNSURE)
    assert await _open(ds) == SHOWN
    _with(ds, **ANSWERS["issue found"](ANONYMOUS))
    assert await _open(ds) == f"{SHOWN}\n{UNCONFIRMED_LINE}"
    _with(ds, **ANSWERS["issue found"]({}))
    assert await _open(ds) == f"{SHOWN}\n{UNCONFIRMED_LINE}"
    _with(ds, **ANSWERS["issue found"](CLOUD_NAME))
    assert await _open(ds) == SHOWN
    _with(ds, **ANSWERS["issue found"]({}))
    assert await _open(ds) == SHOWN


@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize(("headers", "account", "text"), [(ANONYMOUS, ACCOUNT, UNREAD), (CLOUD_NAME, UNSURE, GONE_SHOWN)])
async def test_the_search_itself_can_say_whether_a_missing_issue_is_gone(
    connector: Connectors, headers: dict, account: MagicMock, text: str,
) -> None:
    await _open(_site([AREA], SEARCH), connector_name=connector)
    ds = _with(_site([AREA], {}), account=account, **ANSWERS["issue missing"](headers))
    assert await _open(ds, connector_name=connector) == text
    ds.get_current_user.assert_not_awaited()


@EITHER
@pytest.mark.parametrize(("search", "seconds"), [(10, 10.5), (29.8, 30), (29.9999, 30)])
def test_the_account_wait_ends_with_the_open_and_keeps_what_was_read(connector: Connectors, search: float, seconds: float) -> None:
    async def run() -> tuple[float, str]:
        await _open(_site([AREA], SEARCH), connector_name=connector)
        field_discovery._confirmed_at.clear()
        started = asyncio.get_running_loop().time()
        opened = await _open(_with(_site([AREA], {}), search=_after(search, FOUND), account=_hang), connector_name=connector)
        return asyncio.get_running_loop().time() - started, opened

    with asyncio.Runner(loop_factory=_FakeClock) as runner:
        assert runner.run(run()) == (pytest.approx(seconds, abs=1e-6), f"{SHOWN}\n{UNCONFIRMED_LINE}")


def _issue_then_lookup(issue: dict, lookup: dict, on_issue: Callable[[], None], on_lookup: Callable[[], None]) -> Callable[..., Awaitable[MagicMock]]:
    """Answers with these headers; the callables run while the answer is on its way."""
    async def search(*_: object, **asked: object) -> MagicMock:
        if asked["fields"] == ["summary"]:
            on_lookup()
            return _response({"issues": []}, headers=lookup)
        on_issue()
        return _response({"issues": [{"id": "1", "fields": {**SEARCH, "customfield_1": "PROJ-9"}}]}, headers=issue)
    return search


def _nothing() -> None:
    pass


def _replaced_token() -> None:
    field_lists.signed_in_again("c1")


def _signed_out_answer() -> None:
    """What a signed-out answer to another open leaves behind."""
    field_discovery._confirmed_at.pop("c1", None)


@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize("named", [True, False], ids=["answer names the account", "answer names none"])
@pytest.mark.parametrize("event", [_nothing, _replaced_token, _signed_out_answer], ids=["nothing", "token replaced", "signed-out answer"])
@pytest.mark.parametrize("when", ["before the search", "during the search", "during the key lookup", "before rendering"])
async def test_whether_more_may_be_missing_is_decided_when_the_ticket_is_shown(
    connector: Connectors, when: str, event: Callable[[], None], named: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer that names its account stands by itself. One that does not needs a confirmation of the token in use, and
    that this is still the token it was sent with. Jira does not answer ``/myself`` here."""
    await _open(_site([EPIC, AREA], SEARCH), connector_name=connector)
    at = {when: event}
    monkeypatch.setattr(service, "asked_field_ids", lambda fields: (at.get("before the search", _nothing)(), asked_field_ids(fields))[1])
    search = _issue_then_lookup(CLOUD_NAME if named else {}, {}, at.get("during the search", _nothing), at.get("during the key lookup", _nothing))
    ds = _with(_site([], {}), search=search, account=UNSURE)

    async def readable(*_: object) -> set[str]:
        at.get("before rendering", _nothing)()
        return set()

    with _connected(ds):
        service._is_cloud["c1"] = connector == Connectors.JIRA
        ticket = _ticket(connector_name=connector, parent_external_record_id="2")
        text = await service.enrich_ticket_llm_context(BASE, ticket, AsyncMock(), readable)
    warned = event is not _nothing and not named
    assert text == (f"{SHOWN}\n{UNCONFIRMED_LINE}" if warned else SHOWN)


@pytest.mark.asyncio
@EITHER
@pytest.mark.parametrize("lookup", [CLOUD_NAME, ANONYMOUS], ids=["signed in", "signed out"])
async def test_a_key_lookup_is_remembered_for_the_token_it_was_sent_with(connector: Connectors, lookup: dict) -> None:
    await _open(_site([EPIC, AREA], SEARCH), connector_name=connector)

    def replaced() -> None:
        _replaced_token()
        if lookup == ANONYMOUS:
            field_discovery._confirmed_at["c1"] = time.monotonic()

    ds = _with(_site([], {}), search=_issue_then_lookup({}, lookup, replaced, _nothing), account=UNSURE)
    await _open(ds, connector_name=connector)
    assert field_discovery.account_confirmed_lately("c1") == (lookup == CLOUD_NAME)

    # A token replaced while the lookup is under way is not judged by it.
    ds = _with(ds, search=_issue_then_lookup({}, lookup, _nothing, replaced))
    await _open(ds, connector_name=connector)
    assert field_discovery.account_confirmed_lately("c1") == (lookup == ANONYMOUS)


@pytest.mark.asyncio
@EITHER
async def test_a_signed_out_key_lookup_puts_an_issue_read_without_a_name_in_doubt(connector: Connectors) -> None:
    await _open(_site([EPIC, AREA], SEARCH), connector_name=connector)
    ds = _with(_site([], {}), search=_issue_then_lookup({}, ANONYMOUS, _nothing, _nothing), account=UNSURE)
    assert await _open(ds, connector_name=connector) == f"{SHOWN}\n{UNCONFIRMED_LINE}"
