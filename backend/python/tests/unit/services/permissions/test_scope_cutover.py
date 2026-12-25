"""A connector's own `scopes` is read from its stamps only from a pass that started after the mode route switched it: the switch writes the
switched value (`SWITCHED_SCOPES`) and a new unsafe mark in one write; a plain `scopes` is read legacy and named; nothing but the route writes
the switched value, and it never leaves `currency.py`."""

from __future__ import annotations

import pathlib
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.api import router as r
from app.core import org_context
from app.services.permissions import currency
from app.services.permissions.access_status import filter_state
from app.services.permissions.currency import (
    MODE_KEY,
    MODES,
    SWITCHED_SCOPES,
    StampCurrency,
    app_is_current,
    effective_mode,
    switched_in,
)
from app.services.permissions.mode import ENV_ACL_FILTER_MODE, AclFilterMode
from app.services.permissions.scope_fields import (
    SCOPE_FIELDS_VERSION,
    current_scope_generation,
)
from app.services.permissions.structure_generation import UNSAFE_KEY
from app.services.vector_db.scope_backfill import BACKFILL_KEYS, DONE

K = BACKFILL_KEYS
APP_ROOT = pathlib.Path(__file__).resolve().parents[4] / "app"


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_ACL_FILTER_MODE, "shadow")
    monkeypatch.setenv("VECTOR_DB_TYPE", "pgvector")


def passed(**over: Any) -> dict[str, Any]:  # noqa: ANN401
    """An app document whose last pass finished and is current (it read no unsafe mark)."""
    return {"_key": "c1", "status": "IDLE", K["state"]: DONE, K["version"]: SCOPE_FIELDS_VERSION, K["generation"]: current_scope_generation(),
            K["structure_generation"]: 0, **over}


@pytest.mark.parametrize("default", [AclFilterMode.SHADOW, AclFilterMode.SCOPES])
async def test_a_plain_scopes_is_read_legacy_and_names_its_blocker(default: AclFilterMode) -> None:
    app = passed(**{MODE_KEY: "scopes"})      # an older release's route, one stored before this release, a hand edit
    assert app_is_current(app) and not switched_in(app)
    assert effective_mode(app, default) is AclFilterMode.LEGACY
    assert filter_state(app, default, store_serves=True) == {"mode": "scopes", "effective": "legacy", "blockers": ["switch_again"]}
    g = MagicMock()
    g.get_nodes_by_field_in = AsyncMock(return_value=[app])
    g.get_org_apps = AsyncMock(return_value=[app])
    assert await StampCurrency(g).read(["c1"], default=default) == (frozenset(), frozenset())
    assert await currency.switched_connectors(g, "o1") == frozenset()


def test_only_the_mode_route_writes_the_switched_value_and_only_currency_names_it() -> None:
    """No sweep, start-up or repair path may write it: each of them can run during the rollout the switch exists to come after. No reader outside
    `currency.py` matches the stored text, so every reader agrees on what it means."""
    users = sorted(str(p.relative_to(APP_ROOT)) for p in APP_ROOT.rglob("*.py")
                   if re.search(r"\bSWITCHED_SCOPES\b|scopes:marked", p.read_text(encoding="utf-8")))
    assert users == ["services/permissions/currency.py"], users
    writers = sorted(str(p.relative_to(APP_ROOT)) for p in APP_ROOT.rglob("*.py") if re.search(r"\bswitch_fields\(", p.read_text(encoding="utf-8")))
    assert writers == ["connectors/api/router.py", "services/permissions/currency.py"], writers
    router = (APP_ROOT / "connectors/api/router.py").read_text(encoding="utf-8")
    assert len(re.findall(r"\bswitch_fields\(", router)) == 1
    assert not [p for p in APP_ROOT.rglob("*.py") if "aclFilterScopesMark" in p.read_text(encoding="utf-8")]


def test_the_switched_value_is_pinned_and_no_request_can_send_it() -> None:
    """Stored vocabulary: a later release keeps reading this text. Changing it only makes stored switches read legacy (fail closed)."""
    assert SWITCHED_SCOPES == "scopes:marked" and SWITCHED_SCOPES not in MODES
    with pytest.raises(ValueError):
        r.PermissionFilterRequest(mode=SWITCHED_SCOPES)


class Apps:
    """One app document; each write lands whole."""

    def __init__(self, doc: dict[str, Any]) -> None:
        self.doc = doc
        self.writes: list[dict[str, Any]] = []

    def graph(self) -> MagicMock:
        g = MagicMock()
        g.get_document = AsyncMock(side_effect=lambda key, coll, **k: dict(self.doc))

        async def update(key: str, coll: str, fields: dict, **k: object) -> bool:
            self.writes.append(dict(fields))
            self.doc.update(fields)
            return True

        g.update_node = AsyncMock(side_effect=update)
        return g

    def pass_ran(self) -> None:
        """A pass that started now finished: it recorded the unsafe mark it read."""
        self.doc[K["unsafe"]] = self.doc.get(UNSAFE_KEY)


async def _switch(g: MagicMock, mode: str) -> dict:
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    req.app.state.connector_registry.get_connector_instance = AsyncMock(return_value={"id": "c1"})
    with org_context.for_org("o1", job="test"):
        return await r.set_permission_filter("c1", r.PermissionFilterRequest(mode=mode), req, g)


@pytest.mark.parametrize("away", ["legacy", "inherit"])
async def test_every_switch_into_scopes_pays_one_pass_and_only_a_pass_that_started_after_it_counts(away: str) -> None:
    apps = Apps(passed())
    g = apps.graph()
    assert app_is_current(apps.doc)
    marks = []
    for _ in range(3):
        assert (await _switch(g, "scopes"))["effective"] == "legacy"
        assert apps.writes[-1] == {MODE_KEY: SWITCHED_SCOPES, UNSAFE_KEY: apps.doc[UNSAFE_KEY]}      # one write holds both
        marks.append(apps.doc[UNSAFE_KEY])
        assert not app_is_current(apps.doc)                       # the pass from before the switch is not trusted
        apps.pass_ran()
        assert app_is_current(apps.doc) and effective_mode(apps.doc, AclFilterMode.SHADOW) is AclFilterMode.SCOPES
        assert filter_state(apps.doc, AclFilterMode.SHADOW, store_serves=True)["effective"] == "scopes"
        await _switch(g, away)
        assert apps.doc[MODE_KEY] == away                         # a `scopes` written later without the route is not trusted
        apps.doc[MODE_KEY] = "scopes"                             # (as an older release's route would write it)
        assert effective_mode(apps.doc, AclFilterMode.SHADOW) is AclFilterMode.LEGACY
    assert len(set(marks)) == 3


@pytest.mark.parametrize("away", ["legacy", "inherit"])
async def test_a_scopes_an_older_route_wrote_after_leaving_a_switched_scopes_is_not_trusted(away: str) -> None:
    """A release that writes only the mode can leave `scopes` and come back to it; the switch it left must not vouch for the return."""
    apps = Apps(passed())
    g = apps.graph()
    await _switch(g, "scopes")
    apps.pass_ran()
    assert effective_mode(apps.doc, AclFilterMode.SHADOW) is AclFilterMode.SCOPES
    apps.doc.update({MODE_KEY: away})                             # as the released route writes it: the mode alone
    apps.doc.update({MODE_KEY: "scopes"})
    assert app_is_current(apps.doc)
    assert effective_mode(apps.doc, AclFilterMode.SHADOW) is AclFilterMode.LEGACY
    assert filter_state(apps.doc, AclFilterMode.SHADOW, store_serves=True) == {"mode": "scopes", "effective": "legacy",
                                                                               "blockers": ["switch_again"]}
    g.get_nodes_by_field_in = AsyncMock(return_value=[dict(apps.doc)])
    g.get_org_apps = AsyncMock(return_value=[dict(apps.doc)])
    assert await StampCurrency(g).read(["c1"], default=AclFilterMode.SHADOW) == (frozenset(), frozenset())
    assert await currency.switched_connectors(g, "o1") == frozenset()


@pytest.mark.parametrize(("away", "effective"), [("legacy", AclFilterMode.LEGACY), ("inherit", AclFilterMode.SHADOW)])
async def test_a_mode_an_older_route_writes_over_a_switched_scopes_is_honoured(away: str, effective: AclFilterMode) -> None:
    apps = Apps(passed())
    g = apps.graph()
    await _switch(g, "scopes")
    apps.pass_ran()
    apps.doc.update({MODE_KEY: away})
    assert effective_mode(apps.doc, AclFilterMode.SHADOW) is effective
    assert filter_state(apps.doc, AclFilterMode.SHADOW, store_serves=True)["mode"] == away


async def test_the_answer_says_scopes_never_the_stored_value() -> None:
    apps = Apps(passed())
    out = await _switch(apps.graph(), "scopes")
    assert out["mode"] == "scopes" and SWITCHED_SCOPES not in str(out)
    apps.pass_ran()
    assert filter_state(apps.doc, AclFilterMode.SHADOW, store_serves=True) == {"mode": "scopes", "effective": "scopes", "blockers": []}
