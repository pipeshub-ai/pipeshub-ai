"""The statements one Knowledge Hub page sends: what a page reads once instead of once per window, and that it still lists exactly the same rows."""
from __future__ import annotations

import re
from collections import Counter
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

import app.core.db.uow as uow
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres import kh_listing

from .pg_support import new_org
from .test_kg_read import _admin
from .test_kh_listing_flat import prov, seed, walk

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

_TAG = re.compile(r"pipeshub:([\w.]+)")


@contextmanager
def statements(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter]:
    """The statements the code under test sends, by their ``pipeshub:`` tag."""
    seen: Counter = Counter()
    real = uow.Tx._run

    async def run(self, op, sql, *args, internal=False) -> object:
        m = _TAG.search(sql or "")
        seen[m.group(1) if m else "?"] += 1
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", run)
    yield seen


async def test_a_page_sets_the_window_settings_once_not_around_every_window(pg_db, monkeypatch) -> None:
    """300 records, 3 readable, windows of 50: the page reads six windows to find its rows. The window settings (``kg.page_profile``) are set once and put back once for the
    page's windows, not around each of them, and the page lists what the default windows list."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    expected, _, _ = await walk(p, org, 2, granted=3)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    with statements(monkeypatch) as seen:
        got, _, _ = await walk(p, org, 2, granted=3)
    windows = seen["kg.listing_page"] + seen["kg.listing_page_admitted"]
    assert got == expected
    assert windows >= 6, seen
    assert seen["kg.page_profile"] < windows, seen
    assert seen["kg.page_profile"] == seen["kg.page_restore"], seen


async def test_the_access_check_between_windows_reads_with_the_units_own_settings(pg_db, monkeypatch) -> None:
    """A connector kg does not serve: every window's rows are asked of the walk. The walk never runs under the window settings (sorts, sequential and bitmap scans off)."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=3)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 50)
    settings: list[tuple[str, str, str]] = []
    real = access_sql.accessible_rows

    async def spy(tx, org_, ids, vrids, access) -> list:
        settings.append(tuple([await tx.fetchval(f"SELECT current_setting('{k}')") for k in ("enable_sort", "enable_seqscan", "enable_bitmapscan")]))
        return await real(tx, org_, ids, vrids, access)
    monkeypatch.setattr(access_sql, "accessible_rows", spy)
    got, _, _ = await walk(p, org, 2, granted=3)
    assert got == [f"r{i:04d}" for i in range(3)]
    assert settings and set(settings) == {("on", "on", "on")}, settings
