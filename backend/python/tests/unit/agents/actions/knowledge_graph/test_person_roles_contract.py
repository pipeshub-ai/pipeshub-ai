"""The roles a person lookup takes come from one registry (``app.modules.retrieval.person_roles``). The Node
validators, the MCP tool, the OpenAPI by-person contract, the agent tool schema and the control-plane catalog
are checked against it here: a role missing from any copy is rejected before the lookup."""

import re
import subprocess
import sys
from pathlib import Path

from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.modules.retrieval.person_roles import OFFERED_ROLE_NAMES, ROLE_NAMES
from tests.support.openapi_spec import openapi_spec

_NODE_APPS = Path(__file__).resolve().parents[6] / "nodejs" / "apps" / "src"
_NODE = _NODE_APPS / "modules"
_PYTHON_ROOT = Path(__file__).resolve().parents[6] / "python"


def _validator_source() -> str:
    return (_NODE_APPS / "libs" / "validators" / "person-roles.ts").read_text(encoding="utf-8")


def _validator_list() -> list[str]:
    block = re.search(r"export const PERSON_ROLES = \[(.*?)\] as const;", _validator_source(), re.S)
    assert block is not None
    return re.findall(r"'([a-z_]+)'", block.group(1))


def _offered_list() -> list[str]:
    # The Node copy leaves out, by name, each role no connector writes yet.
    left_out = re.findall(r"role !== '([a-z_]+)'", _validator_source())
    return [r for r in _validator_list() if r not in left_out]


def test_node_validator_and_mcp_import_one_list() -> None:
    assert _validator_list() == list(ROLE_NAMES)
    assert _offered_list() == list(OFFERED_ROLE_NAMES)

    mcp = (_NODE / "mcp" / "entity.tools.ts").read_text(encoding="utf-8")
    assert "const PERSON_ROLES" not in mcp and "const OFFERED_PERSON_ROLES" not in mcp
    # The tool is the agent's: it offers what the agent is offered.
    assert re.search(r"import \{[^}]*\bOFFERED_PERSON_ROLES\b[^}]*\} from '\.\./\.\./libs/validators/person-roles'", mcp)
    assert "z.enum(OFFERED_PERSON_ROLES)" in mcp

    validators = (_NODE / "enterprise_search" / "validators" / "es_validators.ts").read_text(encoding="utf-8")
    assert re.search(r"import \{[^}]*\bPERSON_ROLES\b[^}]*\} from '\.\./\.\./\.\./libs/validators/person-roles'", validators)
    assert "pipe(z.enum(PERSON_ROLES))" in validators


def test_the_openapi_contract_takes_every_role_in_order() -> None:
    spec = openapi_spec()
    roles = spec["components"]["schemas"]["RecordsByPersonRequest"]["properties"]["roles"]["items"]["enum"]

    assert roles == list(ROLE_NAMES)


def test_tool_enum_equals_registry() -> None:
    meta = getattr(KnowledgeGraph.find_records_by_person, TOOL_META_ATTR)
    roles = next(p for p in meta.parameters if p.name == "roles")

    assert roles.items["enum"] == list(OFFERED_ROLE_NAMES)
    # Built from the registry, so the list the description names is the enum's.
    assert all(name in roles.description for name in OFFERED_ROLE_NAMES)
    # Offered once a connector writes commenters.
    assert "commenter" in roles.description


def test_catalog_is_current() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "app.control_plane.catalog.dump", "--check"],
        cwd=_PYTHON_ROOT, capture_output=True, text=True, check=False,
    )

    assert done.returncode == 0, done.stderr
