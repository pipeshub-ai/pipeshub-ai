"""One classifier: Python decides plain / secret / legacy-plaintext exactly as Node does, from the shared registry.

The cases file lists every key the stack writes (live key shapes, every registry entry scoped and unscoped, every literal
key in the code); Node runs the same file (tests/libs/secrets/secretKeyClassification.test.ts).
"""

import importlib.util
import json
import math
import re
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

from app.config.secret_key_registry_data import REGISTRY
from app.config.secret_keys import (
    UNENCRYPTED_KEYS,
    classify,
    is_secret_bearing,
    is_unencrypted_key,
    unscoped_path,
)

BACKEND = Path(__file__).resolve().parents[4]
REPO = BACKEND.parent
# The plain keys this build adds through its extension point: merged into UNENCRYPTED_KEYS beside the registry's.
EXTRA_PLAIN = frozenset(UNENCRYPTED_KEYS) - frozenset(REGISTRY["unencryptedKeys"])


def built_class(key: str, shared_class: str) -> str:
    """The class this build gives ``key``: the shared one (the cases follow the shared registry alone, checked by the
    reference rule below), except for a key this build adds as plain through its extension point."""
    return "plain" if unscoped_path(key) in EXTRA_PLAIN else shared_class


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_secret_key_registry", REPO / "scripts" / "gen_secret_key_registry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The shared cases and any case file this build adds (the generator's ``EXTRA_CASES``).
CASES = _generator().all_cases()["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["key"] for c in CASES])
def test_every_written_key_gets_the_shared_class(case: dict) -> None:
    expected = built_class(case["key"], case["class"])
    assert classify(case["key"]) == expected
    assert is_secret_bearing(case["key"]) == (expected != "plain")
    assert is_unencrypted_key(case["key"]) == (expected == "plain")


def test_an_org_scoped_key_is_judged_by_its_unscoped_path() -> None:
    assert unscoped_path("6a1f/services/storage") == "/services/storage"
    assert unscoped_path("6a1f/migrations/x_v1") == "/migrations/x_v1"
    assert unscoped_path("/services/storage") == "/services/storage"
    assert unscoped_path("a/b/services/storage") == "a/b/services/storage"
    for key in ("org1/services/storage", "org1/services/inheritance", "org1/services/mcp/accessPolicy/p1"):
        assert classify(key) == "plain", key


def test_the_embedded_registry_is_the_shared_file() -> None:
    assert REGISTRY == json.loads((BACKEND / "config" / "secret_key_registry.json").read_text())


def test_generated_files_are_current_and_every_literal_key_has_a_case(capsys: pytest.CaptureFixture[str]) -> None:
    generator = _generator()
    registry = json.loads((BACKEND / "config" / "secret_key_registry.json").read_text())
    cases = {"cases": CASES}
    assert generator.missing_cases(registry, cases) == [], "run scripts/gen_secret_key_registry.py --add-missing-cases"
    assert (BACKEND / "python" / "app" / "config" / "secret_key_registry_data.py").read_text() == generator.python_module(
        generator._registry_text()
    ), "run scripts/gen_secret_key_registry.py"
    assert (BACKEND / "nodejs" / "apps" / "src" / "libs" / "secrets" / "secretKeyRegistry.generated.ts").read_text() == (
        generator.ts_module(generator._registry_text())
    ), "run scripts/gen_secret_key_registry.py"


def test_the_key_scan_reads_code_literals_not_paths_quoted_in_docstrings() -> None:
    """A backticked path in a Python docstring or comment is documentation (a connector's docstring may quote its
    vendor's own ``/services/mcp/v1/...`` URLs), not a key; it must not demand a classification case. A literal in code still does,
    and in TypeScript a backtick opens a template literal, so a backticked path there is still a key."""
    generator = _generator()
    source = (
        'def url():\n'
        '    """Oracle serves ``/services/mcp/v1/all``; the store keeps `/services/doc/only`."""\n'
        '    # see ``/services/comment/only``\n'
        '    return "/services/real/key", f"/services/real/{org}/item"\n'
    )
    assert generator.keys_in(source, python=True) == {"/services/real/key", "/services/real/x/item"}
    assert generator.keys_in("const k = `/services/node/${id}/config`;", python=False) == {"/services/node/x/config"}
    assert "/services/mcp/v1/all" not in generator.literal_keys()
    assert generator.is_generated_module(generator.python_module('{"k": "/services/data/copy"}'))
    assert not generator.is_generated_module(source)
    assert "/services/mcp/v1/suiteapp/com.netsuite.mcpstandardtools" not in generator.literal_keys()


def test_a_case_file_a_build_adds_in_a_config_subfolder_counts_as_a_case(tmp_path: Path) -> None:
    """A build keeps the cases of keys only its own code writes in its own file one subfolder down; the generator reads
    them with the shared cases, so such a key needs no row in the shared file. A file of another name, at the top or two
    folders down, is not read."""
    generator = _generator()
    shared = {"key": "/services/a", "class": "secret"}
    added = {"key": "/services/b", "class": "secret"}
    (tmp_path / "secret_key_classification_cases.json").write_text(json.dumps({"cases": [shared]}))
    (tmp_path / "extra" / "deeper").mkdir(parents=True)
    (tmp_path / "extra" / "secret_key_classification_cases_extra.json").write_text(json.dumps({"cases": [added]}))
    not_read = {"cases": [{"key": "/services/c", "class": "plain"}]}
    for path in ("secret_key_classification_cases_top.json", "extra/other_cases.json",
                 "extra/deeper/secret_key_classification_cases_deep.json"):
        (tmp_path / path).write_text(json.dumps(not_read))
    generator.CASES = tmp_path / "secret_key_classification_cases.json"
    assert generator.all_cases() == {"cases": [shared, added]}


def test_the_cases_agree_with_the_independent_reference_rule() -> None:
    """The generator's rule is written without app code; a case whose class differs from it was edited by hand."""
    generator = _generator()
    for case in CASES:
        assert generator.reference_class(REGISTRY, case["key"]) == case["class"], case["key"]


def test_the_fuzz_vectors_get_the_shared_class_and_are_current() -> None:
    """Fixed seeds (one from the design review) over registry entries, org prefixes, line terminators and control
    characters, and random paths; Node classifies the same file."""
    generator = _generator()
    fuzz_path = BACKEND / "config" / "secret_key_classification_fuzz.json"
    assert fuzz_path.read_text() == generator.fuzz_file(REGISTRY), "run scripts/gen_secret_key_registry.py"
    wrong = [(c["name"], classify(c["name"]), c["class"]) for c in json.loads(fuzz_path.read_text())["cases"]
             if classify(c["name"]) != built_class(c["name"], c["class"])]
    assert wrong == []


def test_the_fuzz_vectors_need_no_secret_scan_exemption() -> None:
    """The secret scan reads a property called ``key`` (or ``token``, ...) holding a random path as a credential. The
    rows name their field neutrally, so the file is scanned like any other."""
    rows = json.loads((BACKEND / "config" / "secret_key_classification_fuzz.json").read_text())["cases"]
    assert {field for row in rows for field in row} == {"name", "class"}
    assert "secret_key_classification_fuzz" not in (REPO / "scripts" / "security" / "gitleaks.toml").read_text()


# The generic-api-key rule of the gitleaks the security gate pins, copied from that release's default config: a word
# such as key, token or secret, an assignment, then a value whose Shannon entropy is at least 3.5. Its stopword list is
# left out on purpose: the names must not depend on which words a scanner release happens to forgive.
_GITLEAKS_VERSION = "8.30.1"
_GENERIC_API_KEY = re.compile(
    r"""(?i)[\w.-]{0,50}?(?:access|auth|(?-i:[Aa]pi|API)|credential|creds|key|passw(?:or)?d|secret|token)"""
    r"""(?:[ \t\w.-]{0,20})[\s'"]{0,3}(?:=|>|:{1,3}=|\|\||:|=>|\?=|,)[\x60'"\s=]{0,5}"""
    r"""([\w.=-]{10,150}|[a-z0-9][a-z0-9+/]{11,}={0,3})(?:[\x60'"\s;]|\\[nr]|$)""",
    re.ASCII,
)
_GENERIC_API_KEY_ENTROPY = 3.5
_ONLY_LETTERS = re.compile(r"^[a-zA-Z_.-]+$")  # the rule's own allowlist: a value of letters alone is never a key


def _shannon(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _credential_shaped(text: str) -> list[str]:
    return [
        value for match in _GENERIC_API_KEY.finditer(text)
        if _shannon(value := match.group(1)) >= _GENERIC_API_KEY_ENTROPY and not _ONLY_LETTERS.match(value)
    ]


def test_the_rule_copy_follows_the_pinned_scanner() -> None:
    """A new gitleaks release may change the rule: copy it again when the pin moves."""
    tools = json.loads((REPO / "scripts" / "security" / "tools.json").read_text())
    assert tools["gitleaks"]["version"] == _GITLEAKS_VERSION


def test_no_fuzz_name_looks_like_a_credential_whatever_field_holds_it() -> None:
    """The secret scan once flagged these names when their field was called ``key``. The field name alone should not
    be what keeps them out of a scan: no name, even right after a credential-like property, reads as a key."""
    fuzz_text = (BACKEND / "config" / "secret_key_classification_fuzz.json").read_text()
    assert _credential_shaped(fuzz_text) == []
    names = [row["name"] for row in json.loads(fuzz_text)["cases"]]
    flagged = [name for name in names if _credential_shaped(f'"key": {json.dumps(name, ensure_ascii=True)},\n')]
    assert flagged == []


@pytest.mark.parametrize("org", ["", "org1"])
@pytest.mark.parametrize("level", ["warning", "critical"])
def test_the_sandbox_alert_claims_are_stored_plain_as_their_writer_expects(org: str, level: str) -> None:
    """The cooldown claims (services/sandbox_alerts/cooldown.py) carry no secret and are written, read and deleted as
    plain values; they must not become secret-bearing (encrypted, fenced, refused as plain writes)."""
    from app.config.constants.service import config_node_constants

    key = f"{org + '/' if org else ''}{config_node_constants.SANDBOX_ALERTS.value.lstrip('/') if org else config_node_constants.SANDBOX_ALERTS.value}/scope-1/{level}"
    assert classify(key) == "plain"
    assert not is_secret_bearing(key)


def test_component_sealed_documents_are_not_secret_key_secrets_and_are_the_component_key_documents() -> None:
    """One definition: the registry's list is component_key.COMPONENT_DOCUMENTS."""
    from app.config.secret_keys import COMPONENT_SEALED_KEYS, holds_secret_key_secret
    from app.utils.encryption.component_key import COMPONENT_DOCUMENTS

    assert sorted(COMPONENT_SEALED_KEYS) == sorted(COMPONENT_DOCUMENTS.values())
    for path in COMPONENT_DOCUMENTS.values():
        for key in (path, f"org1{path}"):
            assert classify(key) == "component-sealed"
            assert is_secret_bearing(key) and not is_unencrypted_key(key)  # the stores still encrypt it
            assert not holds_secret_key_secret(key)
    assert holds_secret_key_secret("/services/agentHarness/components/other")
    assert holds_secret_key_secret("/services/smtp")


def test_chat_panel_choices_are_plain() -> None:
    for choice in ("introSeen", "openByDefault"):
        assert classify(f"/services/chatPanel/org1/users/u1/{choice}") == "plain"
