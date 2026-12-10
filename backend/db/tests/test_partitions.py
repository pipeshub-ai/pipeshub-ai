"""The month partitions of platform.notifications and platform.mail_log (``python -m db.maintain monthly``, and the daily pass of ``placement --watch``):
months are created ahead, empty months past retention are dropped, a month that still holds rows is dropped only with --drop, and rows in the DEFAULT
partition move only with --split-default. Against a migrated database (PostgreSQL 17 and 18)."""
from datetime import date, datetime, timezone

import pytest

from db import maintain
from db.lib import partitions

from .rls_fixture import ORG_A

OID = "0123456789abcdef01234567"


def env(monkeypatch, cluster, name):
    monkeypatch.setenv("PG_MIGRATE_URL", cluster.url(name, "pipeshub_migrate"))


def month(n: int) -> date:
    first = datetime.now(timezone.utc).date().replace(day=1)
    y, m = divmod(first.year * 12 + first.month - 1 + n, 12)
    return date(y, m + 1, 1)


def leaves(cluster, name, table) -> list[str]:
    with cluster.admin(name) as c:
        return sorted(r[0] for r in c.execute(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = %s::regclass", (f"platform.{table}",)))


def put_mail(cluster, name, at: datetime) -> None:
    with cluster.admin(name) as c:
        c.execute("INSERT INTO platform.mail_log (org_id, id, created_at, from_address, to_addresses, email_template_type, updated_at) "
                  "VALUES (%s, %s, %s, 'a@example.com', '{b@example.com}', 'test', now())", (ORG_A, OID, at))


def put_notification(cluster, name, at: datetime) -> None:
    with cluster.admin(name) as c:
        c.execute("INSERT INTO platform.notifications (org_id, id, created_at, type, assigned_to, updated_at) VALUES (%s, %s, %s, 'test', %s, now())",
                  (ORG_A, OID, at, OID))


def owner(cluster, name, work):
    return maintain._owner_pass(cluster.url(name, "pipeshub_migrate"), work)


def violations(cluster, name) -> int:
    with cluster.admin(name) as c:
        return c.execute("SELECT count(*) FROM kernel.rls_violations").fetchone()[0]


def test_the_job_creates_the_coming_months_secured_like_the_migration_did(rdb, monkeypatch):
    cluster, name = rdb
    env(monkeypatch, cluster, name)
    gone = f"notifications_y{month(3):%Y}m{month(3):%m}"
    with cluster.admin(name) as c:
        c.execute(f"DROP TABLE platform.{gone}")
    assert gone not in leaves(cluster, name, "notifications")
    assert maintain.main(["monthly"]) == 0
    assert gone in leaves(cluster, name, "notifications")
    with cluster.admin(name) as c:
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = %s::regclass", (f"platform.{gone}",)).fetchone()[0]
        assert c.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid = %s::regclass AND tgname = 'docstore_change_log'", (f"platform.{gone}",)).fetchone()[0] == 1
    assert violations(cluster, name) == 0
    assert maintain.main(["monthly"]) == 0 and gone in leaves(cluster, name, "notifications")                # idempotent


def test_only_empty_months_past_retention_are_dropped_unless_drop_is_given(rdb, monkeypatch):
    cluster, name = rdb
    env(monkeypatch, cluster, name)
    created, blocked = owner(cluster, name, lambda o: partitions.ensure_months(o, "mail_log", ahead=1, now=datetime(2024, 2, 10, tzinfo=timezone.utc)))
    assert created == ["platform.mail_log_y2024m01", "platform.mail_log_y2024m02", "platform.mail_log_y2024m03"] and blocked == []
    put_mail(cluster, name, datetime(2024, 2, 5, tzinfo=timezone.utc))
    current = leaves(cluster, name, "mail_log")
    assert maintain.main(["monthly"]) == 0
    after = leaves(cluster, name, "mail_log")
    assert "mail_log_y2024m02" in after                                                                       # holds a row: kept, listed
    assert "mail_log_y2024m01" not in after and "mail_log_y2024m03" not in after                              # empty and past 90 days: dropped
    assert set(current) - set(after) == {"mail_log_y2024m01", "mail_log_y2024m03"}                            # nothing recent goes
    with cluster.admin(name) as c:
        assert c.execute("SELECT count(*) FROM platform.mail_log").fetchone()[0] == 1
    assert maintain.main(["monthly", "--drop"]) == 0
    assert "mail_log_y2024m02" not in leaves(cluster, name, "mail_log")
    with cluster.admin(name) as c:
        assert c.execute("SELECT count(*) FROM platform.mail_log").fetchone()[0] == 0
    assert violations(cluster, name) == 0


def test_the_previous_month_and_recent_months_are_never_past_retention(rdb, monkeypatch):
    cluster, name = rdb
    env(monkeypatch, cluster, name)
    before = leaves(cluster, name, "notifications")
    assert maintain.main(["monthly", "--drop", "--notifications-days", "1", "--mail-log-days", "1"]) == 0
    assert leaves(cluster, name, "notifications") == before
    assert f"notifications_y{month(-1):%Y}m{month(-1):%m}" in before


def test_rows_in_the_default_partition_block_their_month_until_an_explicit_split(rdb, monkeypatch):
    cluster, name = rdb
    env(monkeypatch, cluster, name)
    m = month(2)
    leaf = f"notifications_y{m:%Y}m{m:%m}"
    with cluster.admin(name) as c:
        c.execute(f"DROP TABLE platform.{leaf}")
    put_notification(cluster, name, datetime(m.year, m.month, 3, tzinfo=timezone.utc))                       # no partition for its month: the DEFAULT one
    assert maintain.main(["monthly"]) == maintain.EXIT_PARTIAL                                                  # blocked, and nothing moved
    assert leaf not in leaves(cluster, name, "notifications")
    with cluster.admin(name) as c:
        assert c.execute("SELECT count(*) FROM platform.notifications_def").fetchone()[0] == 1
        assert c.execute("SELECT to_regclass(%s)", (f"platform.{leaf}",)).fetchone()[0] is None                # the failed attach left no table
    monkeypatch.setenv("MAINTAIN_SPLIT_DEFAULT_MAX_ROWS", "0")
    assert maintain.main(["monthly", "--split-default"]) == maintain.EXIT_PARTIAL                               # over the cap: refused
    with cluster.admin(name) as c:
        assert c.execute("SELECT count(*) FROM platform.notifications_def").fetchone()[0] == 1
    monkeypatch.delenv("MAINTAIN_SPLIT_DEFAULT_MAX_ROWS")
    with cluster.admin(name) as c:
        changes = c.execute("SELECT count(*) FROM platform.docstore_changes").fetchone()[0]
    assert maintain.main(["monthly", "--split-default"]) == 0
    assert leaf in leaves(cluster, name, "notifications") and "notifications_def" in leaves(cluster, name, "notifications")
    with cluster.admin(name) as c:
        assert c.execute(f"SELECT count(*) FROM platform.{leaf}").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM platform.notifications_def").fetchone()[0] == 0
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'platform.notifications_def'::regclass").fetchone()[0]
        assert c.execute("SELECT count(*) FROM platform.docstore_changes").fetchone()[0] == changes            # a move is not a change
    assert violations(cluster, name) == 0


@pytest.mark.parametrize("argv", [["monthly", "--drop", "--drop"], ["monthly", "--notifications-days"], ["monthly", "--mail-log-days", "0"],
                                  ["monthly", "--mail-log-days", "x"], ["monthly", "now"]])
def test_wrong_monthly_arguments_are_configuration_errors(argv, monkeypatch):
    monkeypatch.setenv("PG_MIGRATE_URL", "postgresql+psycopg://x@127.0.0.1:1/x")
    assert maintain.main(argv) == 2


def test_bad_retention_settings_stop_the_worker_at_start(monkeypatch):
    monkeypatch.setenv("MAINTAIN_MAIL_LOG_DAYS", "ninety")
    with pytest.raises(ValueError):
        partitions.keep_days_from_env()
    assert maintain.main(["placement", "--watch"]) == 2


def test_the_worker_runs_the_monthly_pass_once_a_day_and_retries_a_failed_one_within_the_hour(monkeypatch):
    class Stop(BaseException):
        pass
    calls: list[str] = []
    clock = [0.0]
    monkeypatch.setattr(maintain, "_placement_pass", lambda url: ([], [], []))
    monkeypatch.setattr(maintain, "_analyze_pass", lambda url: [])
    outcomes = iter([OSError("away"), False, False])

    def monthly_pass(url, work, wait_s=None):
        calls.append(f"monthly {wait_s}")
        out = next(outcomes)
        if isinstance(out, Exception):
            raise out
        return out

    def sleep(seconds):
        clock[0] += 1800
        if clock[0] > 2 * 24 * 3600:
            raise Stop
    monkeypatch.setattr(maintain, "_owner_pass", monthly_pass)
    monkeypatch.setattr(maintain.time, "sleep", sleep)
    monkeypatch.setattr(maintain.time, "monotonic", lambda: clock[0])
    with pytest.raises(Stop):
        maintain._watch("unused", 1.0)
    assert calls == ["monthly 5.0"] * 3                         # at start, an hour after the failure, a day after that
