"""The AI-mode contract and everything that must agree with it: both language copies, the deployment files, the
consumers its settings name, and the digests Node and Python compute.

``contracts/ai-mode/profiles.json`` is the source. Python, Node and the frontend each keep a byte-identical copy
that ships with their code; Node's half of these checks is ``backend/nodejs/apps/tests/cohesion/ai-mode-contract.test.ts``.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pytest
import yaml

from app.ai_mode.contract import (
    CONTRACT_PATH,
    deployment_floor,
    load_contract,
    parse_contract,
    private_modes_available,
)
from app.ai_mode.policy import policy_to_json
from harness_core.contracts.canonical_json import canonical_digest, canonical_json
from tests.cohesion.support import REPO_ROOT

SOURCE = REPO_ROOT / "contracts" / "ai-mode" / "profiles.json"
NODE_MODULE = REPO_ROOT / "backend" / "nodejs" / "apps" / "src" / "modules" / "ai_mode"
NODE_COPY = NODE_MODULE / "profiles.json"
# The settings page reads the override specs from its own copy (the Advanced drawer).
FRONTEND_COPY = REPO_ROOT / "frontend" / "lib" / "contracts" / "ai-mode" / "profiles.json"
COMPOSE = REPO_ROOT / "deployment" / "docker-compose" / "docker-compose.yml"
COMPOSE_ENV = REPO_ROOT / "deployment" / "docker-compose" / "env.template"
HELM_HELPERS = REPO_ROOT / "deployment" / "helm" / "pipeshub-ai" / "templates" / "_helpers.tpl"
HELM_VALUES = REPO_ROOT / "deployment" / "helm" / "pipeshub-ai" / "values.yaml"
INSTALL_SH = REPO_ROOT / "deployment" / "docker-compose" / "install.sh"
DIGEST_CASES = REPO_ROOT / "contracts" / "ai-mode" / "digest-cases.json"
# Settings whose reader is not built yet: each names "planned" until the change that adds its reader names the reader
# instead. The set is pinned, so a key cannot be added or left as planned by accident, and the settings page hides
# planned overrides.
# No indexing step in this repository reads the relations step yet.
PLANNED = {"agentChatMode", "indexing.relations", "keepMax", "promptProfile", "reasoning", "rerankTopN", "webSearch"}


@pytest.mark.parametrize("copy", [CONTRACT_PATH, NODE_COPY, FRONTEND_COPY], ids=["python", "node", "frontend"])
def test_every_copy_is_byte_identical_to_the_source(copy) -> None:
    assert copy.is_file(), f"{copy.relative_to(REPO_ROOT)} is missing: copy contracts/ai-mode/profiles.json there"
    assert copy.read_bytes() == SOURCE.read_bytes(), f"{copy.relative_to(REPO_ROOT)} differs from the source"


def test_node_imports_its_copy_so_it_ships_in_the_build() -> None:
    """A JSON file the TypeScript build does not import is not copied into dist; an import is."""
    imports = [
        path.name
        for path in NODE_MODULE.glob("*.ts")
        if re.search(r"""from\s+['"]\./profiles\.json['"]""", path.read_text(encoding="utf-8"))
    ]
    assert imports, "no module under src/modules/ai_mode imports ./profiles.json"


def test_every_mode_normalises_to_its_contract_policy() -> None:
    """Python's normalised policy is the contract's own (side calls sorted); Node's test asserts the same of its
    normalisation, so both languages produce one policy per mode."""
    contract = load_contract()
    for mode, spec in contract.modes.items():
        expected = {"mode": mode, **spec["policy"], "sideCalls": sorted(spec["policy"]["sideCalls"])}
        assert policy_to_json(contract.policy(mode)) == expected  # type: ignore[arg-type]


# gpu_small runs the same kind of small quantized model as cpu, only faster: every chat and prompt field is cpu's.
# Only how much it retrieves, reranks, OCRs and indexes (and its endpoint budget) may differ.
CHAT_AND_PROMPT_FIELDS = ("locality", "builtAgents", "agentChatMode", "sideCalls", "webSearchDefault", "promptProfile",
                          "reasoning")


def test_gpu_small_chats_and_prompts_exactly_as_cpu_does() -> None:
    modes = load_contract().modes
    small, cpu = modes["gpu_small"]["policy"], modes["cpu"]["policy"]
    assert set(CHAT_AND_PROMPT_FIELDS) <= set(cpu)
    assert {f: small[f] for f in CHAT_AND_PROMPT_FIELDS} == {f: cpu[f] for f in CHAT_AND_PROMPT_FIELDS}


def test_the_vocabulary_covers_every_policy_value() -> None:
    contract = load_contract()
    vocabulary = contract.raw["vocabulary"]
    for spec in contract.modes.values():
        policy = spec["policy"]
        for field in ("locality", "agentChatMode", "promptProfile", "rerankerClass", "ocrClass", "reasoning"):
            assert policy[field] in vocabulary[field], field
        assert set(policy["sideCalls"]) <= set(vocabulary["sideCalls"])
        assert sorted(policy["indexing"]) == vocabulary["indexing"]
    for key, override in contract.overrides.items():
        if override.type == "enum":
            path = override.policy.split(".")[-1]
            assert set(override.values) <= set(vocabulary.get(path, override.values)), key


def test_every_override_names_a_policy_field() -> None:
    contract = load_contract()
    cloud = contract.modes["cloud"]["policy"]
    for key, override in contract.overrides.items():
        node: Any = cloud
        for part in override.policy.split("."):
            assert part in node, f"{key} points at {override.policy}, which is not a policy field"
            node = node[part]


def test_the_contract_refuses_a_shape_it_cannot_read() -> None:
    raw = json.loads(SOURCE.read_text(encoding="utf-8"))
    raw["order"] = ["cpu", "gpu_small"]
    with pytest.raises(ValueError):
        parse_contract(raw)


# --- deployment files ----------------------------------------------------------------------------------------------


def _compose_environment() -> dict[str, str]:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    environment = compose["services"]["pipeshub-ai"]["environment"]
    # A bare NAME passes the variable only when it is set: it carries no value to read here.
    return dict(item.split("=", 1) for item in environment if "=" in item)


def test_deploy_parity_the_release_switch_ships_off_everywhere() -> None:
    default = str(load_contract().private_modes_default()).lower()
    assert default == "false"
    assert _compose_environment()["PIPESHUB_PRIVATE_AI_MODES"] == f"${{PIPESHUB_PRIVATE_AI_MODES:-{default}}}"
    assert re.search(rf"^PIPESHUB_PRIVATE_AI_MODES={default}$", COMPOSE_ENV.read_text(encoding="utf-8"), re.MULTILINE)
    helpers = HELM_HELPERS.read_text(encoding="utf-8")
    assert re.search(
        r"- name: PIPESHUB_PRIVATE_AI_MODES\n\s+value: \{\{ \.Values\.config\.privateAiModes \| default false \| quote \}\}",
        helpers,
    )
    assert yaml.safe_load(HELM_VALUES.read_text(encoding="utf-8"))["config"]["privateAiModes"] is False


def test_deploy_parity_the_deployment_floor_is_set_only_by_the_installer() -> None:
    """``install.sh --ai-mode`` writes PIPESHUB_AI_MODE and Compose passes it to the app, empty unless chosen. Helm
    does not set it yet."""
    compose = COMPOSE.read_text(encoding="utf-8")
    assert "- PIPESHUB_AI_MODE=${PIPESHUB_AI_MODE:-}\n" in compose
    assert "\nPIPESHUB_AI_MODE=\n" in COMPOSE_ENV.read_text(encoding="utf-8")
    install = INSTALL_SH.read_text(encoding="utf-8")
    # The floor is written through ai_mode_set_env, which saves to .env and exports for this launch.
    assert "ai_mode_set_env PIPESHUB_AI_MODE " in install
    setter = re.search(r"\nai_mode_set_env\(\) \{[^\n]*\n(.*?)\n\}\n", install, re.S)
    assert setter and 'persist_env_var "$1" "$2"' in setter.group(1) and 'export "${1?}"' in setter.group(1)
    for path in (HELM_HELPERS, HELM_VALUES):
        assert "PIPESHUB_AI_MODE=" not in path.read_text(encoding="utf-8").replace("PIPESHUB_AI_MODES", ""), path
        assert "name: PIPESHUB_AI_MODE\n" not in path.read_text(encoding="utf-8"), path


def test_the_release_switch_and_floor_parse() -> None:
    assert private_modes_available("") is False
    assert private_modes_available("true") is True
    assert deployment_floor("") is None and deployment_floor("cloud") is None
    assert deployment_floor(" gpu_small ") == "gpu_small"
    with pytest.raises(ValueError):
        deployment_floor("gpu")


# --- consumers -----------------------------------------------------------------------------------------------------


def _settings_with_consumers() -> dict[str, dict[str, Any]]:
    raw = load_contract().raw
    return {**raw["overrides"], **raw["deploymentOnly"]}


def test_liveness_consumers_exist() -> None:
    """Every setting names the code that reads it, or "planned" until that code exists; the planned set is pinned."""
    planned = set()
    for key, spec in _settings_with_consumers().items():
        consumer = spec.get("consumer")
        assert consumer, f"{key} ({spec['liveness']}) names no consumer"
        if consumer == "planned":
            planned.add(key)
            continue
        path = REPO_ROOT / consumer
        assert path.is_file(), f"{key}'s consumer {consumer} does not exist"
        assert key.split(".")[-1] in path.read_text(encoding="utf-8") or key in path.read_text(encoding="utf-8"), (
            f"{consumer} does not read {key}"
        )
    assert planned == PLANNED


# --- digests -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", json.loads(DIGEST_CASES.read_text(encoding="utf-8"))["cases"], ids=lambda c: c["name"])
def test_digest_cases(case: dict[str, Any]) -> None:
    """The preview's opaque tokens, which Node computes: Python reaches the same bytes from the same inputs."""
    doc_digest = "sha256:" + hashlib.sha256((case["ciphertext"] or "").encode()).hexdigest()
    assert doc_digest == case["docDigest"]
    assert canonical_json(case["diff"]).decode() == case["canonicalDiff"]
    assert (
        canonical_digest(
            {"contractVersion": case["contractVersion"], "diff": case["diff"], "docDigest": doc_digest, "target": case["target"]}
        )
        == case["diffHash"]
    )
