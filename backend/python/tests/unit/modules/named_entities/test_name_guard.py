"""The name guard: what it refuses as a name of a semantic kind, and what it
must keep. The kept cases are real names that a naive rule would drop."""
import pytest

from app.modules.named_entities.domain.kinds import (
    KIND_GUIDE,
    EntityKind,
    EntitySource,
    spec_for,
)
from app.modules.named_entities.guardrails import name_rejection
from app.modules.named_entities.normalizers.dates import NormalizationContext
from app.modules.named_entities.strategies.agent import prompt
from app.modules.named_entities.strategies.agent.tools import (
    ExtractionSession,
    stage_wire_entity,
)
from app.modules.named_entities.text import TextUnit
from app.modules.named_entities.wire import WireEntity

K = EntityKind


@pytest.mark.parametrize(
    ("kind", "text", "reason"),
    [
        (K.PRODUCT, "purchase order", "description"),
        (K.PRODUCT, "internal dashboards", "description"),
        (K.EVENT, "site review", "description"),
        (K.ORGANIZATION, "the company", "description"),
        (K.ORGANIZATION, "procurement team", "description"),
        (K.LOCATION, "training room", "description"),
        (K.PERSON, "our account manager", "description"),
        (K.ORGANIZATION, "PA-2404", "identifier"),
        (K.ORGANIZATION, "ABC-16", "identifier"),
        (K.ORGANIZATION, " JIRA-1 ", "identifier"),
        (K.ORGANIZATION, "A1-9", "identifier"),
        (K.PERSON, "ABC-16", "identifier"),
        (K.LOCATION, "ABC-16", "identifier"),
        (K.LOCATION, "PA-2404", "identifier"),
        (K.LOCATION, "US-101", "identifier"),
        (K.LOCATION, "IH-35", "identifier"),
        (K.LOCATION, "I-95", "identifier"),
        (K.CITY, "ABC-16", "identifier"),
        (K.STATE, "ABC-16", "identifier"),
        (K.COUNTRY_REGION, "ABC-16", "identifier"),
        (K.ADDRESS, "ABC-16", "identifier"),
        (K.ADDRESS, "I-95", "identifier"),
        (K.ORGANIZATION, "I-95", "identifier"),
        (K.ORGANIZATION, "LMS-MSA-2025-006", "identifier"),
        (K.PERSON, "INC-2025-001", "identifier"),
        (K.PRODUCT, "a130f2ea-6a53-4d11-8fd8-7e9acbf813f6", "identifier"),
        (K.LOCATION, "backend/python/app/connectors/core/constants.py", "identifier"),
        (K.PRODUCT, "integration-tests/connectors/gitlab", "identifier"),
        (K.PRODUCT, "issue_reconciler.py", "identifier"),
        (K.PRODUCT, "REPORT.md", "identifier"),
        (K.EVENT, "001.txt", "identifier"),
        (K.ORGANIZATION, "https://github.com/pipeshub-ai", "identifier"),
        (K.PERSON, "darshan.godase@pipeshub.com", "identifier"),
        (K.EVENT, "304", "no_letters"),
        (K.SKILL, "one two three four five six seven eight nine", "too_long"),
    ],
)
def test_what_is_never_a_name(kind: EntityKind, text: str, reason: str) -> None:
    assert name_rejection(kind, text) == reason


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        (K.CITY, "The Hague"),
        (K.ORGANIZATION, "The Home Depot"),
        (K.ORGANIZATION, "The Economist"),
        (K.PRODUCT, "GPT-4"),
        (K.PRODUCT, "F-35"),
        (K.EVENT, "COVID-19"),
        (K.PRODUCT, "Edge Pro 2"),
        (K.PRODUCT, "ISO 27001"),
        (K.PRODUCT, "kubernetes"),
        (K.PRODUCT, "npm"),
        (K.PRODUCT, "iPhone"),
        (K.ORGANIZATION, "AT&T"),
        (K.ORGANIZATION, "McKinsey & Co."),
        (K.ORGANIZATION, "Acme (UK)"),
        (K.PERSON, "José Álvarez"),
        (K.PERSON, "田中 太郎"),
        (K.CITY, "القاهرة"),
        (K.ORGANIZATION, "टाटा मोटर्स"),
        (K.PERSON_TYPE, "account lead"),
        (K.SKILL, "contract negotiation"),
        (K.SKILL, "TCP/IP"),
        (K.ADDRESS, "4100 ridgeway drive"),
        (K.ADDRESS, "4100 Ridgeway Drive, Suite 200, Portland, OR 97201, United States of America"),
        (K.PRODUCT, "F-150"),
        (K.PRODUCT, "RTX-4090"),
        (K.EVENT, "COP-2025"),
        (K.PRODUCT, "PA-2404"),
        (K.CITY, "new york"),
        (K.COUNTRY_REGION, "united states"),
        (K.PRODUCT, "React/Node.js"),
        (K.SKILL, "Vue/Nuxt.js"),
        (K.PRODUCT, "Node.js"),
        (K.PRODUCT, "three.js"),
        (K.PRODUCT, "Socket.IO"),
        (K.PRODUCT, "ASP.NET"),
        (K.PRODUCT, "Microsoft.Graph.json"),
    ],
)
def test_real_names_are_kept(kind: EntityKind, text: str) -> None:
    assert name_rejection(kind, text) is None


@pytest.mark.parametrize(
    ("kind", "text", "context", "expected"),
    [
        (K.LOCATION, "IH-35", "Take exit 234 off IH-35 northbound toward Austin.", None),
        (K.LOCATION, "I-95", "The warehouse sits along the I-95 corridor.", None),
        (K.LOCATION, "US-101", "Drive south on Highway US-101 past San Jose.", None),
        (K.LOCATION, "SR-9", "Route SR-9 is closed for bridge work.", None),
        (K.LOCATION, "TX-71", "Head east along TX-71 near the airport.", None),
        (K.LOCATION, "HWY-1", "Scenic overlook off HWY-1.", None),
        (K.LOCATION, "IH-35", "Traffic incident on highway IH-35 causes 20-minute delays.", None),
        (K.LOCATION, "IH-35", "Open a Jira ticket for the detour along IH-35 northbound.", None),
        (K.LOCATION, "IH-35", "An IH-35 incident near exit 23 slowed traffic.", None),
        (K.LOCATION, "I-95", "I-95, the interstate highway through town, is open.", None),
        (K.LOCATION, "I-95", "The interstate highway, I-95, connects Boston and Miami.", None),
        (K.LOCATION, "US-101", "Take US-101 past exit no. 5 to the highway.", None),
        (K.LOCATION, "IH-35", "Close ticket no. IH-35 before driving on the highway.", "identifier"),
        (K.LOCATION, "US-101", "Assign Jira ticket US-101 to the platform sprint.", "identifier"),
        (K.LOCATION, "IH-35", "Track issue IH-35 before the next release.", "identifier"),
        (K.LOCATION, "IH-35", "Close ticket IH-35 before Friday.", "identifier"),
        (K.LOCATION, "US-101", "Route Jira ticket US-101 to highway operations.", "identifier"),
        (K.LOCATION, "IH-35", "Fix issue: IH-35.", "identifier"),
        (K.LOCATION, "US-101", "Working on US-101 this afternoon.", "identifier"),
        (K.LOCATION, "ABC-16", "Take highway ABC-16 to the depot.", "identifier"),
        (K.ADDRESS, "IH-35", "Drive north on Highway IH-35.", "identifier"),
    ],
)
def test_location_routes_require_route_context_and_reject_tickets(
    kind: EntityKind, text: str, context: str, expected: str | None,
) -> None:
    assert name_rejection(kind, text, context=context) == expected


def test_stage_wire_entity_judges_routes_by_surrounding_context() -> None:
    session = _session(
        "Close Jira ticket US-101 before shipping. Deliver along IH-35 to the depot.",
        K.LOCATION,
    )
    ticket = stage_wire_entity(session, 0, WireEntity(text="US-101", block=0, kind="location", normalized=""))
    highway = stage_wire_entity(session, 1, WireEntity(text="IH-35", block=0, kind="location", normalized=""))

    assert ticket["status"] == "dropped"
    assert session.staging.rejected_reasons == {"not_a_name:identifier": 1}
    assert highway["status"] == "accepted"
    assert [m.surface for m in session.staging.mentions()] == ["IH-35"]


def test_stage_wire_entity_uses_full_clause_and_occurrence_position() -> None:
    long_highway = (
        "After the quarterly West Coast supply-chain planning review concluded with every logistics team lead, "
        "route regional freight along Highway US-101 toward San Jose."
    )
    long_ticket = (
        "After the quarterly platform infrastructure reliability review concluded with every engineering team lead, "
        "close Jira ticket US-101 before Friday."
    )
    mixed = "Close ticket US-101, then deliver along Highway US-101 to the depot."

    s_hw = _session(long_highway, K.LOCATION)
    assert stage_wire_entity(s_hw, 0, WireEntity(text="US-101", block=0, kind="location", normalized=""))["status"] == "accepted"

    s_tkt = _session(long_ticket, K.LOCATION)
    assert stage_wire_entity(s_tkt, 0, WireEntity(text="US-101", block=0, kind="location", normalized=""))["status"] == "dropped"

    s_mix = _session(mixed, K.LOCATION)
    first = stage_wire_entity(s_mix, 0, WireEntity(text="US-101", block=0, kind="location", normalized=""))
    # First match hits "Close ticket US-101" and is dropped.
    assert first["status"] == "dropped"
    # With full clause + occurrence position checked separately, highway clause is accepted when aligned there.
    from app.modules.named_entities.guardrails import extract_clause_with_position

    hw_start = mixed.rindex("US-101")
    clause, rel_pos = extract_clause_with_position(mixed, hw_start, hw_start + len("US-101"))
    assert name_rejection(K.LOCATION, "US-101", context=clause, position=rel_pos) is None
    assert name_rejection(K.LOCATION, "US-101", context=clause, position=mixed.index("US-101")) == "identifier"


def _session(text: str, *kinds: EntityKind) -> ExtractionSession:
    return ExtractionSession(
        [TextUnit(0, "b", text)], enabled=frozenset(kinds), norm_ctx=NormalizationContext(), seed_count=0,
    )


def test_a_rejected_name_is_dropped_and_counted_with_its_reason() -> None:
    session = _session("Please raise a purchase order with Acme Corp.", K.PRODUCT, K.ORGANIZATION)

    dropped = stage_wire_entity(session, 0, WireEntity(text="purchase order", block=0, kind="product", normalized=""))
    kept = stage_wire_entity(session, 1, WireEntity(text="Acme Corp", block=0, kind="organization", normalized=""))

    assert dropped["status"] == "dropped" and "do not resubmit" in dropped["error"]
    assert kept["status"] == "accepted"
    assert len(session.staging) == 1
    assert session.staging.rejected_reasons == {"not_a_name:description": 1}
    # Not a correctable rejection: it earns no feedback turn and keeps a clean finish.
    assert session.staging.rejected == 0


def test_pattern_kinds_are_not_judged_as_names() -> None:
    session = _session("Write to ops@acme.com or see https://acme.com/status.", K.EMAIL, K.URL)

    email = stage_wire_entity(session, 0, WireEntity(text="ops@acme.com", block=0, kind="email", normalized=""))
    url = stage_wire_entity(session, 1, WireEntity(text="https://acme.com/status", block=0, kind="url", normalized=""))

    assert email["status"] == "accepted" and url["status"] == "accepted"


def test_short_ticket_key_is_dropped_for_org_while_product_codes_stay_accepted() -> None:
    session = _session("Track ABC-16 alongside F-35 and GPT-4.", K.ORGANIZATION, K.PRODUCT)

    ticket = stage_wire_entity(session, 0, WireEntity(text="ABC-16", block=0, kind="organization", normalized=""))
    aircraft = stage_wire_entity(session, 1, WireEntity(text="F-35", block=0, kind="product", normalized=""))
    model = stage_wire_entity(session, 2, WireEntity(text="GPT-4", block=0, kind="product", normalized=""))

    assert ticket["status"] == "dropped"
    assert aircraft["status"] == "accepted"
    assert model["status"] == "accepted"
    assert session.staging.rejected_reasons == {"not_a_name:identifier": 1}
    assert len(session.staging) == 2


def test_every_semantic_kind_has_a_guide_and_the_prompt_carries_it() -> None:
    semantic = {kind for kind in EntityKind if (spec := spec_for(kind)) and spec.source is EntitySource.SEMANTIC}
    assert semantic == set(KIND_GUIDE)
    for kind, text in KIND_GUIDE.items():
        assert f"- {kind.value}: {text}" in prompt.STATIC_PREFIX


def test_the_prompt_prefix_is_static() -> None:
    """Built once at import: the same bytes for every record keep provider caching."""
    assert "{kinds}" not in prompt.STATIC_PREFIX
    assert prompt.STATIC_PREFIX.startswith("You extract named entities")
