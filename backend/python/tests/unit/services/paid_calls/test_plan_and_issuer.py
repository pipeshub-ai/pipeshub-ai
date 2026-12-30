# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.
# Test doubles take and return whatever the code under test passes them.

"""The decision plane computed in core (``plan.compute_caps``) and signed by the issuer (``ParsingClient``)."""

from __future__ import annotations

from typing import Any

import jwt
import pytest

from app.ai_mode import runtime
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.modules.pipeline.ai_mode import install_indexing_gate, reset_indexing_gate
from app.services.paid_calls.caps import AiMode, Caps, OcrRoute, TablesPlan
from app.services.paid_calls.issuer import (
    bound_grant_claims,
    current_grant_claims,
    current_grant_ttl_s,
    grant_claims_for,
)
from app.services.paid_calls.plan import compute_caps
from tests.support.ai_mode_world import ModeConfig

VLM_MODEL = {"provider": "openAI", "isMultimodal": True, "configuration": {"model": "gpt-x"}}
TEXT_MODEL = {"provider": "openAI", "configuration": {"model": "text-only"}}


@pytest.fixture(autouse=True)
def _clean() -> Any:
    yield
    reset_indexing_gate()
    runtime._resolvers.clear()


def world(mode: str, models: dict) -> ModeConfig:
    config = ModeConfig(mode, models)
    install_indexing_gate(config)
    return config


@pytest.mark.parametrize(
    ("models", "route"),
    [
        ({"llm": [VLM_MODEL]}, OcrRoute.VLM),
        ({"llm": [TEXT_MODEL]}, OcrRoute.NONE),
        ({}, OcrRoute.NONE),
        ({"llm": [TEXT_MODEL], "ocr": [{"provider": "vlmOCR"}]}, OcrRoute.VLM),
        ({"llm": [VLM_MODEL], "ocr": [{"provider": "azureDI"}]}, OcrRoute.AZURE_DI),
    ],
)
async def test_a_cloud_orgs_ocr_route_follows_its_saved_models(models, route) -> None:
    caps = await compute_caps(world("cloud", models), "org1")
    assert (caps.mode, caps.ocr.route, caps.tables) == (AiMode.CLOUD, route, TablesPlan.ALLOWED)
    assert len(caps.digest) == 16


async def test_a_private_org_never_gets_a_core_route_for_a_cloud_model() -> None:
    caps = await compute_caps(world("cpu", {"llm": [VLM_MODEL]}), "org1")
    assert caps.mode is AiMode.PRIVATE and caps.ocr.route is OcrRoute.CPU_LOCAL


async def test_the_plan_holds_the_modes_table_decision_only_never_the_callers_skip_flag() -> None:
    """``skip_table_enrichment`` stays a field of the parse request (the Docling converter applies it after the mode's
    decision, and the two give different output), so ``compute_caps`` does not take it."""
    import inspect

    assert "skip_table_enrichment" not in inspect.signature(compute_caps).parameters
    assert (await compute_caps(world("cloud", {"llm": [VLM_MODEL]}), "org1")).tables is TablesPlan.ALLOWED


async def test_an_unreadable_mode_is_not_guessed() -> None:
    config = world("cloud", {"llm": [VLM_MODEL]})
    config.fail_reads = True
    with pytest.raises(AISettingsUnavailableError):
        await compute_caps(config, "org-unread")


async def test_the_issuer_signs_identity_and_plan_and_omits_both_when_it_cannot_decide() -> None:
    config = world("cloud", {"llm": [VLM_MODEL]})
    claims = await grant_claims_for(config, "org1", "rec1", "rev-abc")
    assert (claims["rec"], claims["rev"]) == ("rec1", "rev-abc") and len(claims["jti"]) == 24
    assert Caps.from_claim(claims["caps"]).ocr.route is OcrRoute.VLM
    again = await grant_claims_for(config, "org1", "rec1", "rev-abc")
    assert again["jti"] != claims["jti"]
    assert await grant_claims_for(config, "org1", None, "rev") == {}            # no record: no grant claims
    assert await grant_claims_for(None, "org1", "rec1", "rev") == {}
    config.fail_reads = True
    assert await grant_claims_for(config, "org-new", "rec1", "rev") == {}       # an unknown plan is never guessed


async def test_the_parse_client_mints_the_grant_with_the_claims_and_a_record_long_expiry() -> None:
    from app.services.parsing.client import ParsingClient
    from tests.unit.services.paid_calls.support import SECRET

    class Config:
        async def get_config(self, key, *_a, **_k) -> Any:
            return {"scopedJwtSecret": SECRET, "jwtSecret": "x"}

    client = ParsingClient(service_url="http://parsing", config_service=Config())
    plan = await compute_caps(world("cloud", {"llm": [VLM_MODEL]}), "org1")
    fields = {"rec": "rec1", "rev": "r1", "jti": "j1", "caps": plan.to_claim()}
    with bound_grant_claims(fields, record_budget_s=900):
        assert current_grant_claims() == fields and current_grant_ttl_s() == 1020
        headers = await client._auth_headers("org1")
    token = headers["Authorization"].removeprefix("Bearer ")
    body = jwt.decode(token, SECRET, algorithms=["HS256"])
    assert {k: body[k] for k in ("rec", "rev", "jti", "caps")} == fields
    assert body["scopes"] == ["document:parse"] and body["orgId"] == "org1" and "aud" not in body and "kid" not in jwt.get_unverified_header(token)
    assert 1000 < body["exp"] - body["iat"] <= 1020
    # without bound claims the token is what it always was
    plain = jwt.decode((await client._auth_headers("org1"))["Authorization"].removeprefix("Bearer "), SECRET, algorithms=["HS256"])
    assert "caps" not in plain and "rec" not in plain
    assert plain["exp"] - plain["iat"] == 3600
