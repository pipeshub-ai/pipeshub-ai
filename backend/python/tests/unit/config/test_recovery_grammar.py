"""The recovery field grammar answers the same here as in Node (shared vectors), and the AI-model rows follow the provider registry."""

import json
from pathlib import Path

import pytest

from app.config.ai_models.providers import ai_model_registry
from app.config.secret_keys import (
    RECOVERY_SECRET_FIELDS,
    field_problem,
    recovery_fields_for,
    replacement_problem,
)

CASES = json.loads((Path(__file__).resolve().parents[4] / "config" / "secret_key_registry_cases.json").read_text())


@pytest.mark.parametrize("case", CASES["fields"], ids=[c["name"] for c in CASES["fields"]])
def test_field_grammar_vectors(case: dict) -> None:
    assert (field_problem(case["value"], case["path"]) is not None) is case["problem"]


@pytest.mark.parametrize("case", CASES["keys"], ids=[c["key"] for c in CASES["keys"]])
def test_key_lookup_vectors(case: dict) -> None:
    found = recovery_fields_for(case["key"])
    if "fields" in case:
        assert list(found or ()) == case["fields"]
    else:
        assert (found is not None) is case["has"]


def test_a_star_segment_matches_exactly_one_path_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(RECOVERY_SECRET_FIELDS, "/services/things/*/config", ("secret",))
    assert recovery_fields_for("/services/things/abc/config") == ("secret",)
    assert recovery_fields_for("org1/services/things/abc/config") == ("secret",)
    assert recovery_fields_for("/services/things//config") is None
    assert recovery_fields_for("/services/things/a/b/config") is None
    assert recovery_fields_for("/services/things/abc") is None


def _ai_rows() -> tuple[str, ...]:
    return RECOVERY_SECRET_FIELDS["/services/aiModels"]


def test_the_ai_model_rows_are_derived_from_the_provider_registry() -> None:
    """Every provider id is listed; a provider with a required secret field must supply it; others (bedrock: IAM role) none."""
    providers = ai_model_registry.list_providers()
    all_ids = {p["providerId"] for p in providers}
    required: dict[str, set[str]] = {}
    for p in providers:
        for fields in p["fields"].values():
            for f in fields:
                if f.get("isSecret") and f.get("required"):
                    required.setdefault(f["name"], set()).add(p["providerId"])
    rows = _ai_rows()
    assert rows[0] == "*[provider=" + "|".join(sorted(all_ids)) + "]"
    expected = sorted(
        f"*[provider={'|'.join(sorted(ids))}].configuration.{name}" for name, ids in required.items()
    )
    assert sorted(rows[1:]) == expected


def _model(provider: str, **config: str) -> dict:
    return {"provider": provider, "configuration": dict(config), "modelKey": "k"}


def test_an_ai_model_replacement_needs_its_providers_secret_fresh() -> None:
    key = "org1/services/aiModels"
    assert replacement_problem(key, {"llm": [_model("openAI", apiKey="sk-new")]}) is None
    assert replacement_problem(key, {"llm": [_model("openAI")]}) is not None  # key missing
    assert replacement_problem(key, {"llm": [_model("openAI", apiKey="")]}) is not None
    assert replacement_problem(key, {"llm": [_model("openAI", apiKey="*" * 16)]}) is not None  # placeholder
    assert replacement_problem(key, {"embedding": [_model("vertexAI")]}) is not None
    assert replacement_problem(key, {"embedding": [_model("vertexAI", serviceAccountJson="{}")]}) is None
    assert replacement_problem(key, {"llm": [_model("ollama")]}) is None  # no secret required
    assert replacement_problem(key, {"llm": [_model("brandNewProvider", apiKey="x")]}) is not None  # unknown: refused
    assert replacement_problem(key, {"llm": [_model("openAI", apiKey="a"), _model("anthropic")]}) is not None
