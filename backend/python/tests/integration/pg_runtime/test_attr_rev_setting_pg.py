"""``pipeshub.attr_rev_write`` follows the code's release switch (``attr_rev.ATTR_REV_WRITE``) on a real PostgreSQL: the kernel
sets it in every unit, and refuses to start while a database or role default says otherwise (graph_0046, graph_0047 read it)."""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit

import asyncpg
import pytest

from app.core.db import DbConfig, DbConfigError, KernelDB
from app.core.org_context import OrgContext, bind
from app.services.graph_db import attr_rev
from tests.integration.pg_runtime.conftest import URL
from tests.support.require_service import missing

pytestmark = pytest.mark.integration

ADMIN_URL = os.environ.get("PG_ADMIN_URL", "")


def _db(monkeypatch: pytest.MonkeyPatch) -> KernelDB:
    if not URL:
        missing("PG_RUNTIME_TEST_URL is not set")
    monkeypatch.setenv("PG_CORE_URL", URL)
    monkeypatch.setenv("PG_POOLER", "none")
    return KernelDB(DbConfig.from_env("connectors"))


@pytest.mark.parametrize(("switch", "value"), [(False, "off"), (True, "on")])
async def test_every_unit_carries_the_code_switch(monkeypatch: pytest.MonkeyPatch, switch: bool, value: str) -> None:
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", switch)
    db = _db(monkeypatch)
    await db.start()
    try:
        with bind(OrgContext(uuid.uuid4().hex[:24], None, "job", "job:test", "t")):
            for write in (False, True):
                async with db.uow(write=write) as tx:
                    assert await tx.fetchval("/* pipeshub:test.attr_rev_setting */ SELECT current_setting('pipeshub.attr_rev_write', true)") == value
    finally:
        await db.close()


async def _start_with_role_default(monkeypatch: pytest.MonkeyPatch, role: str | None, value: str, *, switch: bool) -> None:
    """Start a KernelDB while ``role`` (None: the app's own login) has ``value`` as its default in the test database."""
    # Both before any connection: without the runtime URL the role and database below would be "None" and "".
    if not URL:
        missing("PG_RUNTIME_TEST_URL is not set")
    if not ADMIN_URL:
        missing("PG_ADMIN_URL is not set")
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", switch)
    parts = urlsplit(URL)
    dbname, login = parts.path.lstrip("/"), parts.username
    admin = await asyncpg.connect(ADMIN_URL)
    created = None
    try:
        if role is None:
            role = login
        else:
            created = role
            await admin.execute(f'CREATE ROLE "{role}" NOLOGIN')
        await admin.execute(f'ALTER ROLE "{role}" IN DATABASE "{dbname}" SET pipeshub.attr_rev_write = \'{value}\'')
        try:
            db = _db(monkeypatch)
            await db.start()
            await db.close()
        finally:
            await admin.execute(f'ALTER ROLE "{role}" IN DATABASE "{dbname}" RESET pipeshub.attr_rev_write')
    finally:
        if created:
            await admin.execute(f'DROP ROLE IF EXISTS "{created}"')
        await admin.close()


async def test_start_refuses_while_the_login_default_disagrees_with_the_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(DbConfigError, match="attr_rev_write"):
        await _start_with_role_default(monkeypatch, None, "off", switch=True)


async def test_another_roles_default_never_blocks_start(monkeypatch: pytest.MonkeyPatch) -> None:
    # an operator may pin a restore role off; it is not the app's login
    await _start_with_role_default(monkeypatch, f"cc_attr_rev_{uuid.uuid4().hex[:8]}", "off", switch=True)


async def test_with_the_switch_off_nothing_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    await _start_with_role_default(monkeypatch, None, "on", switch=False)
