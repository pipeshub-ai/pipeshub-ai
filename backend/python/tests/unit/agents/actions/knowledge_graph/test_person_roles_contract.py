"""The roles a person lookup takes come from one registry (``app.modules.retrieval.person_roles``). The Node
validators, the MCP tool, the OpenAPI by-person contract, the agent tool schema and the control-plane catalog
are checked against it here: a role missing from any copy is rejected before the lookup."""

import re
import subprocess
import sys
from pathlib import Path

import yaml

from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.modules.retrieval.person_roles import ROLE_NAMES

_NODE_APPS = Path(__file__).resolve().parents[6] / "nodejs" / "apps" / "src"
_NODE = _NODE_APPS / "modules"
_PYTHON_ROOT = Path(__file__).resolve().parents[6] / "python"


def _validator_list() -> list[str]:
    source = (_NODE_APPS / "libs" / "validators" / "person-roles.ts").read_text(encoding="utf-8")
    block = re.search(r"export const PERSON_ROLES = \[(.*?)\] as const;", source, re.S)
    assert block is not None
    return re.findall(r"'([a-z_]+)'", block.group(1))


def test_node_validator_and_mcp_import_one_list() -> None:
    assert _validator_list() == list(ROLE_NAMES)

    mcp = (_NODE / "mcp" / "entity.tools.ts").read_text(encoding="utf-8")
    assert "const PERSON_ROLES" not in mcp
    assert re.search(r"import \{[^}]*\bPERSON_ROLES\b[^}]*\} from '\.\./\.\./libs/validators/person-roles'", mcp)

    validators = (_NODE / "enterprise_search" / "validators" / "es_validators.ts").read_text(encoding="utf-8")
    assert re.search(r"import \{[^}]*\bPERSON_ROLES\b[^}]*\} from '\.\./\.\./\.\./libs/validators/person-roles'", validators)
    assert "pipe(z.enum(PERSON_ROLES))" in validators


def test_the_openapi_contract_takes_every_role_in_order() -> None:
    # The C loader: the pure-Python one takes most of a minute on the full spec on a busy runner.
    spec = yaml.load((_NODE / "api-docs" / "pipeshub-openapi.yaml").read_text(encoding="utf-8"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    roles = spec["components"]["schemas"]["RecordsByPersonRequest"]["properties"]["roles"]["items"]["enum"]

    assert roles == list(ROLE_NAMES)


def test_tool_enum_equals_registry() -> None:
    meta = getattr(KnowledgeGraph.find_records_by_person, TOOL_META_ATTR)
    roles = next(p for p in meta.parameters if p.name == "roles")

    assert roles.items["enum"] == list(ROLE_NAMES)


def test_catalog_is_current() -> None:
    done = subprocess.run(
        [sys.executable, "-m", "app.control_plane.catalog.dump", "--check"],
        cwd=_PYTHON_ROOT, capture_output=True, text=True, check=False,
    )

    assert done.returncode == 0, done.stderr
