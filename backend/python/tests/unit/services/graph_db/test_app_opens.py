"""Which App opens every record of it (``app_opens``), and that no reader spells the rule for itself."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.services.graph_db.common import app_opens as rule
from app.services.graph_db.interface.graph_db_provider import gate_opens_every_record
from app.services.graph_db.postgres.kg.stampgraph import app_facts
from app.services.graph_db.postgres.kh_listing import chain_tops_apply

ROOT = Path(__file__).resolve().parents[4] / "app"


@pytest.mark.parametrize(("app", "opens"), [
    ({"type": "WEB", "permissionModel": "APP_LEVEL"}, True),
    ({"type": "WEB", "permissionModel": "APP_LEVEL", "accessLimit": "ORG"}, True),
    ({"type": "JIRA", "permissionModel": "APP_LEVEL", "accessLimit": "CREATOR"}, False),
    ({"type": "JIRA", "permissionModel": "RECORD_LEVEL"}, False),
    ({"type": "JIRA"}, False),
    ({"type": "KB"}, True),
    ({"type": "KB", "accessLimit": "CREATOR"}, True),
])
def test_an_app_level_model_opens_nothing_under_a_creator_limit(app: dict, opens: bool) -> None:
    assert rule.app_opens(app) is opens
    assert gate_opens_every_record([{"id": "a", **app}], ["a"]) == (["a"] if opens else [])
    assert app_facts(app).opens is opens
    assert chain_tops_apply(app) is not opens


def test_every_store_reads_the_rule_from_one_place() -> None:
    """A query or a comparison written out elsewhere would miss the limit."""
    spelled = re.compile(r"""permissionModel[^\n]{0,24}(?:==|!=|<>|=) *(?:["']APP_LEVEL|[@$]app_?[lL]evel|PermissionModel\.APP_LEVEL)""")
    allowed = {"services/graph_db/common/app_opens.py", "services/graph_db/postgres/kg/drainer.py", "services/graph_db/postgres/permission_stamps.py"}
    found = [f"{p.relative_to(ROOT)}: {m.group(0)}"
             for base in ("services/graph_db", "services/permissions", "modules/retrieval")
             for p in (ROOT / base).rglob("*.py") if str(p.relative_to(ROOT)) not in allowed
             for m in spelled.finditer(p.read_text(encoding="utf-8"))]
    assert not found, found
