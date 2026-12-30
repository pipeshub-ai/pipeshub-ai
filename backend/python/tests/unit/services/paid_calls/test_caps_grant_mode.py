"""The decision plane, the grant and the pod mode."""

from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.services.paid_calls import grant as grant_mod
from app.services.paid_calls.caps import (
    AiMode,
    Caps,
    CapsInvalid,
    OcrPlan,
    OcrRoute,
    TablesPlan,
    route_from_selection,
    violation,
)
from app.services.paid_calls.grant import (
    GrantRejected,
    algorithm_for,
    decode_grant,
    read_claims,
)
from app.services.paid_calls.pod_mode import InvalidPodMode, PodMode, parse_pod_mode

SECRET = "s" * 32


def caps(mode=AiMode.CLOUD, route=OcrRoute.VLM, tables=TablesPlan.ALLOWED) -> Caps:
    return Caps(mode, OcrPlan(route, "t"), tables, "d")


def token(claims: dict, *, secret=SECRET, headers=None, algorithm="HS256", ttl=300) -> str:
    body = {**claims, "exp": datetime.now(timezone.utc) + timedelta(seconds=ttl)}
    return jwt.encode(body, secret, algorithm=algorithm, headers=headers)


GOOD = {
    "orgId": "org1", "scopes": ["document:parse"], "rec": "rec1", "rev": "abc123", "jti": "j1",
    "caps": caps().to_claim(),
}


def test_caps_round_trip_and_strict_parse() -> None:
    assert Caps.from_claim(caps().to_claim()) == caps()
    for bad in (None, "x", {}, {**caps().to_claim(), "tables": "maybe"}, {**caps().to_claim(), "mode": "x"},
                {**caps().to_claim(), "ocr": {"route": "teleport"}}, {**caps().to_claim(), "ocr": "vlm"}):
        with pytest.raises(CapsInvalid):
            Caps.from_claim(bad)


@pytest.mark.parametrize(
    ("grant", "core", "why"),
    [
        (caps(), caps(), None),
        (caps(), caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL), "mode"),
        (caps(), caps(route=OcrRoute.NONE), "ocr_route"),
        (caps(), caps(route=OcrRoute.AZURE_DI), "ocr_route"),
        (caps(tables=TablesPlan.ALLOWED), caps(tables=TablesPlan.PLAIN), "tables"),
        # A grant may ask for less than core allows: never refused for that.
        (caps(route=OcrRoute.NONE, tables=TablesPlan.PLAIN), caps(), None),
        (caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL), caps(mode=AiMode.PRIVATE, route=OcrRoute.CPU_LOCAL), None),
    ],
)
def test_core_refuses_a_grant_that_allows_more_than_its_own_plan(grant, core, why) -> None:
    assert violation(grant, core) == why


@pytest.mark.parametrize(
    ("kind", "kwargs", "route"),
    [
        ("legacy", {"has_vlm": True}, OcrRoute.VLM),
        ("legacy", {"azure_di_first": True}, OcrRoute.AZURE_DI),
        ("legacy", {"has_vlm": False}, OcrRoute.NONE),
        ("api", {}, OcrRoute.AZURE_DI),
        ("gpu_local", {}, OcrRoute.GPU_LOCAL),
        ("cpu_local", {}, OcrRoute.CPU_LOCAL),
        ("refused", {}, OcrRoute.REFUSED),
        ("legacy", {"refused": True}, OcrRoute.REFUSED),
        ("something_new", {}, OcrRoute.REFUSED),
    ],
)
def test_route_map_from_select_route(kind, kwargs, route) -> None:
    assert route_from_selection(kind, **kwargs) is route


def test_verifier_rule_no_kid_is_v1_hs256_and_kid_uses_the_registry_algorithm() -> None:
    assert algorithm_for({"alg": "HS256"}) == "HS256"
    with pytest.raises(GrantRejected):          # no kid and not HS256: never trusted from the header
        algorithm_for({"alg": "none"})
    with pytest.raises(GrantRejected):
        algorithm_for({"alg": "RS256"})
    with pytest.raises(GrantRejected) as exc:   # a kid the registry does not know
        algorithm_for({"alg": "HS256", "kid": "k9"})
    assert exc.value.reason == "unknown_kid"
    # a kid is verified with what the registry says, whatever the header's alg claims
    assert algorithm_for({"alg": "HS256", "kid": "k1"}, {"k1": "EdDSA"}) == "EdDSA"


def test_decode_grant_checks_signature_expiry_and_refuses_a_kid_nobody_registered() -> None:
    assert decode_grant(token(GOOD), SECRET)["rec"] == "rec1"
    with pytest.raises(GrantRejected):
        decode_grant(token(GOOD, secret="x" * 32), SECRET)
    with pytest.raises(GrantRejected) as expired:
        decode_grant(token(GOOD, ttl=-5), SECRET)
    assert expired.value.reason == "expired"
    assert grant_mod.KID_REGISTRY == {}
    with pytest.raises(GrantRejected):
        decode_grant(token(GOOD, headers={"kid": "k1"}), SECRET)


def test_read_claims_fails_closed() -> None:
    assert read_claims(GOOD).caps == caps()
    for removed in ("rec", "rev", "jti", "orgId", "caps"):
        with pytest.raises(GrantRejected):
            read_claims({k: v for k, v in GOOD.items() if k != removed})
    with pytest.raises(GrantRejected):
        read_claims({**GOOD, "scopes": ["fetch:config"]})
    with pytest.raises(GrantRejected):
        read_claims({**GOOD, "caps": {"mode": "cloud"}})
    with pytest.raises(GrantRejected):          # the context names another record than the grant
        read_claims({**GOOD, "pcp": {"rec": "other"}})
    with pytest.raises(GrantRejected):
        read_claims({**GOOD, "rec": "../x"})


def test_pod_mode_accepts_only_the_two_values_and_defaults_to_remote_legacy() -> None:
    assert parse_pod_mode(None) is PodMode.REMOTE_LEGACY
    assert parse_pod_mode("") is PodMode.REMOTE_LEGACY
    assert parse_pod_mode("remotePaidCore") is PodMode.REMOTE_PAID_CORE
    assert parse_pod_mode("remoteLegacy") is PodMode.REMOTE_LEGACY
    for bad in ("component", "remotepaidcore", "true", "REMOTE_PAID_CORE"):
        with pytest.raises(InvalidPodMode):
            parse_pod_mode(bad)
