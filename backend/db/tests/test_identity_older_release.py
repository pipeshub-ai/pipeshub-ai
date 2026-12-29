"""An older release on the schema of identity_0014: it creates, removes, moves and brings back people with statements that know nothing of
holds, in the middle of a rolling upgrade and after a rollback. The statements below are the ones it sends, word for word, as the role it sends them with."""
import hashlib
import hmac
import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import psycopg
import pytest

from .conftest import VETTED, _drop_roles, fresh_database, run_migrate
from .test_integration import MIGRATE, connect

pytestmark = pytest.mark.postgres

DB = "t_older_release"
A, B = "a" * 24, "b" * 24
RESTORE = """/* pipeshub:identity.user_restore */ UPDATE identity.users u SET is_deleted = false, role = 'member', deleted_at = NULL, purge = coalesce(u.purge, '{}'::jsonb) || jsonb_build_object('restoredAt', $4::bigint), updated_at = $3 WHERE u.org_id = $1 AND u.email = ANY($2::text[]) AND u.is_deleted AND u.purge->'requestedAt' IS NULL"""
SWITCH = """/* pipeshub:identity.user_set_disabled */ UPDATE identity.users u SET is_disabled = $3, updated_at = $4
          WHERE u.org_id = $1 AND u.id = ANY($2::text[]) AND NOT u.is_deleted AND u.is_disabled <> $3 RETURNING u.id"""
SWITCH_BY_DOMAIN = r"""/* pipeshub:identity.user_set_disabled_by_domain */ UPDATE identity.users u SET is_disabled = $3, updated_at = $4
          WHERE u.org_id = $1 AND NOT u.is_deleted AND u.email LIKE $2 ESCAPE '\' AND ($5::text IS NULL OR u.id <> $5::text) RETURNING u.id"""
CREATE = """/* pipeshub:identity.user_create */ INSERT INTO identity.users AS u (org_id, id, slug, created_at, updated_at, email, kind, role) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)"""
REMOVE = """/* pipeshub:identity.user_mark_deleted */ UPDATE identity.users u SET is_deleted = true, updated_at = $3, deleted_at = CASE WHEN u.is_deleted THEN u.deleted_at ELSE $3 END WHERE u.org_id = $1 AND u.id = $2::text"""
MOVE = """/* pipeshub:identity.user_set_email */ UPDATE identity.users u SET email = $3, updated_at = $4 WHERE u.org_id = $1 AND u.id = $2::text"""
ERASE = """/* pipeshub:identity.user_delete_removed */ DELETE FROM identity.users u WHERE u.org_id = $1 AND u.id = $2::text AND u.is_deleted"""
# every change of an administrator takes it first
LOCK_ORG = "/* pipeshub:identity.org_lock_admin_changes */ SELECT 1 FROM identity.orgs o WHERE o.org_id = $1 AND NOT o.is_deleted FOR UPDATE"
# this release, before the first grant of a custom source (org_note_custom_source)
NOTE_SOURCE = "UPDATE identity.orgs o SET had_custom_source = true, updated_at = $2 WHERE o.org_id = $1"
REFUSED = psycopg.errors.CheckViolation


@pytest.fixture(scope="module")
def migrated(cluster):
    fresh_database(cluster, DB, VETTED)
    r = run_migrate(cluster.url(DB, MIGRATE))
    assert r.returncode == 0, r.stdout + r.stderr
    yield cluster
    with cluster.admin() as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        _drop_roles(admin)


@pytest.fixture
def held(migrated):
    """Two organisations without a custom source; in each a live person, one removed and one switched off, both on hold."""
    with connect(migrated, DB) as c:
        for table in ("users", "used_addresses", "orgs"):
            c.execute(f"DELETE FROM identity.{table}")
        for n, org in enumerate((A, B)):
            c.execute("INSERT INTO identity.orgs (org_id, slug, domain, contact_email, account_type, had_custom_source, created_at, updated_at) "
                      "VALUES (%s, %s, 'x.test', 'a@x.test', 'business', false, now(), now())", (org, f"older-{n}"))
            for who, deleted, off in (("live", False, False), ("gone", True, False), ("off", False, True)):
                hold = ("full", f"life-{who}") if deleted or off else (None, None)
                c.execute("INSERT INTO identity.users (org_id, id, slug, email, kind, is_deleted, is_disabled, push_hold, push_life, created_at, updated_at) "
                          "VALUES (%s, %s, %s, %s, 'human', %s, %s, %s, %s, now(), now())",
                          (org, person(org, who), f"{who}-{n}", mail(who), deleted, off, *hold))
    return migrated


def person(org: str, who: str) -> str:
    return (org[0] + who.encode().hex()).ljust(24, "0")


def mail(who: str) -> str:
    return f"{who}@x.test"


@contextmanager
def node(cluster, org: str):
    """The Node API's role, bound to one organisation. Raw: $1 is written as the API writes it."""
    with connect(cluster, DB) as c:
        c.cursor_factory = psycopg.RawCursor
        c.execute("SELECT set_config('app.org_id', $1, false)", (org,))
        c.execute("SET ROLE pipeshub_node")
        yield c


def restore(c, org: str, *who: str) -> int:
    return c.execute(RESTORE, (org, [mail(w) for w in who], datetime.now(timezone.utc), 1)).rowcount


def switch_on(c, org: str, *who: str) -> list:
    return c.execute(SWITCH, (org, [person(org, w) for w in who], False, datetime.now(timezone.utc))).fetchall()


def note_source(c, org: str) -> int:
    return c.execute(NOTE_SOURCE, (org, datetime.now(timezone.utc))).rowcount


def mark(cluster, org: str, had: bool | None) -> None:
    with connect(cluster, DB) as c:
        c.execute("UPDATE identity.orgs SET had_custom_source = %s WHERE org_id = %s", (had, org))


def state(cluster, org: str, who: str) -> tuple:
    """(in use, hold, life, closed life)"""
    with connect(cluster, DB) as c:
        return c.execute("SELECT NOT is_deleted AND NOT is_disabled, push_hold, push_life, push_closed_life FROM identity.users WHERE org_id = %s AND id = %s",
                         (org, person(org, who))).fetchone()


def hashed(org: str, address: str) -> str:
    """hashUsedAddress of the Node API"""
    return hmac.new(org.encode(), address.strip().lower().encode(), hashlib.sha256).hexdigest()


def used(cluster, org: str) -> list[str]:
    with connect(cluster, DB) as c:
        return [h for h, in c.execute("SELECT address_hash FROM identity.used_addresses WHERE org_id = %s", (org,))]


def remove(c, org: str, who: str) -> int:
    return c.execute(REMOVE, (org, person(org, who), datetime.now(timezone.utc))).rowcount


def switch_off(c, org: str, who: str) -> int:
    return c.execute(SWITCH, (org, [person(org, who)], True, datetime.now(timezone.utc))).rowcount


def move(c, org: str, who: str, to: str) -> int:
    return c.execute(MOVE, (org, person(org, who), mail(to), datetime.now(timezone.utc))).rowcount


def create(c, org: str, who: str, address: str, kind: str = "human") -> None:
    now = datetime.now(timezone.utc)
    c.execute(CREATE, (org, person(org, who), f"new-{who}", now, now, address, kind, "member"))


def away(who: str) -> tuple:
    return (False, "full", f"life-{who}", None)


def back(who: str) -> tuple:
    """In use, still on hold, and the life counts as closed."""
    return (True, "full", f"life-{who}", f"life-{who}")


def test_an_older_release_brings_people_back_where_no_custom_source_ever_was(held):
    with node(held, A) as c:
        assert restore(c, A, "gone", "live") == 1
        assert switch_on(c, A, "off") == [(person(A, "off"),)]
    assert state(held, A, "gone") == back("gone") and state(held, A, "off") == back("off")
    assert state(held, B, "gone") == away("gone")


def test_it_turns_the_accounts_of_a_domain_on(held):
    with node(held, A) as c:
        rows = c.execute(SWITCH_BY_DOMAIN, (A, "%@x.test", False, datetime.now(timezone.utc), None)).fetchall()
    assert (person(A, "off"),) in rows
    assert state(held, A, "off") == back("off")


@pytest.mark.parametrize("had", [True, None], ids=["had-one", "not-known"])
def test_it_is_refused_where_a_custom_source_was_or_may_have_been(held, had):
    mark(held, A, had)
    with node(held, A) as c:
        for bring_back, who in ((restore, "gone"), (switch_on, "off")):
            with pytest.raises(REFUSED, match="users_return_needs_closing"):
                bring_back(c, A, who)
            assert state(held, A, who) == away(who)


def test_only_the_mark_of_the_persons_own_organisation_counts(held):
    mark(held, B, True)
    with node(held, A) as c:
        assert restore(c, A, "gone") == 1
    with node(held, B) as c, pytest.raises(REFUSED):
        restore(c, B, "gone")
    # a role that row security does not limit reads the same row
    mark(held, A, True)
    mark(held, B, False)
    with connect(held, DB) as c, pytest.raises(REFUSED):
        c.execute("UPDATE identity.users SET is_disabled = false WHERE org_id = %s AND id = %s", (A, person(A, "off")))


def test_a_mark_that_is_missing_or_cannot_be_read_opens_nothing(held):
    with connect(held, DB) as c:
        c.execute("DELETE FROM identity.orgs WHERE org_id = %s", (A,))
    with node(held, A) as c, pytest.raises(REFUSED):
        restore(c, A, "gone")
    with node(held, B) as c:                                        # no organisation is bound: nobody is found
        c.execute("SELECT set_config('app.org_id', '', false)")
        assert restore(c, B, "gone") == 0
    with connect(held, DB) as c, c.transaction(force_rollback=True):
        c.execute("REVOKE ALL ON identity.orgs FROM pipeshub_node")
        c.execute("SELECT set_config('app.org_id', %s, true)", (B,))
        c.execute("SET LOCAL ROLE pipeshub_node")
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("UPDATE identity.users SET is_deleted = false WHERE org_id = %s AND id = %s", (B, person(B, "gone")))
    assert state(held, A, "gone") == away("gone") and state(held, B, "gone") == away("gone")


def test_a_write_that_knows_of_holds_has_to_close_the_life_itself(held):
    forgot = "UPDATE identity.users SET is_deleted = false, push_life = 'life-new' WHERE org_id = $1 AND id = $2"
    with node(held, A) as c, pytest.raises(REFUSED):                 # also without a custom source
        c.execute(forgot, (A, person(A, "gone")))
    mark(held, A, True)
    with node(held, A) as c:
        for sql in (forgot, "UPDATE identity.users SET is_deleted = false WHERE org_id = $1 AND id = $2"):
            with pytest.raises(REFUSED):
                c.execute(sql, (A, person(A, "gone")))
        c.execute("UPDATE identity.users SET push_closed_life = push_life WHERE org_id = $1 AND id = $2", (A, person(A, "gone")))
        assert restore(c, A, "gone") == 1
    assert state(held, A, "gone") == back("gone")


def test_a_refused_invite_leaves_none_of_its_people_back(held):
    """One statement for all addresses. The new accounts of the same invite are a statement of their own, sent before it."""
    with connect(held, DB) as c:
        c.execute("UPDATE identity.users SET is_disabled = false, is_deleted = true, push_hold = NULL, push_life = NULL WHERE org_id = %s AND id = %s", (A, person(A, "off")))
    mark(held, A, True)
    with node(held, A) as c, pytest.raises(REFUSED):
        restore(c, A, "off", "gone")
    assert state(held, A, "off") == (False, None, None, None) and state(held, A, "gone") == away("gone")


@pytest.mark.parametrize("leave, come_back", [(remove, restore), (switch_off, switch_on)], ids=["remove", "switch-off"])
@pytest.mark.parametrize("had", [False, True, None], ids=["never-had-one", "had-one", "not-known"])
def test_whoever_it_sends_away_is_on_hold_and_comes_back_only_where_nothing_is_to_be_closed(held, had, leave, come_back):
    mark(held, A, had)
    with node(held, A) as c:
        assert leave(c, A, "live") == 1
        in_use, hold, life, closed = state(held, A, "live")
        assert (in_use, hold, closed) == (False, "full", None) and life
        assert used(held, A) == [hashed(A, mail("live"))] and used(held, B) == []
        if had is False:
            assert come_back(c, A, "live")
            assert state(held, A, "live") == (True, "full", life, life)
        else:
            with pytest.raises(REFUSED):
                come_back(c, A, "live")
            assert state(held, A, "live") == (False, "full", life, None)
        leave(c, A, "live")
    if had is False:                                                 # away again: a new life, not closed yet
        assert state(held, A, "live")[2] not in (life, None)


@pytest.mark.parametrize("had", [False, True], ids=["never-had-one", "had-one"])
@pytest.mark.parametrize("hold", [None, "directory:s1:p1"])
def test_a_person_switched_off_without_a_full_hold_comes_back_on_hold(held, had, hold):
    """Off since before the upgrade, or by their directory: also then the graph is to be closed first."""
    mark(held, A, had)
    with connect(held, DB) as c:
        c.execute("UPDATE identity.users SET push_hold = %s, push_life = NULL WHERE id = %s", (hold, person(A, "off")))
    with node(held, A) as c:
        if had:
            with pytest.raises(REFUSED):
                switch_on(c, A, "off")
        else:
            assert switch_on(c, A, "off")
            in_use, now_hold, life, closed = state(held, A, "off")
            assert (in_use, now_hold) == (True, "full") and life == closed and life


def test_an_account_it_makes_waits_for_the_look_up_and_nobody_needs_an_administrator_for_that(held):
    with node(held, A) as c:
        create(c, A, "new", "new@x.test")
        c.execute("UPDATE identity.users SET push_hold = 'unchecked', push_life = NULL WHERE org_id = $1 AND id = $2", (A, person(A, "off")))
        assert switch_on(c, A, "off")                                # created switched off, on for the first time
    assert state(held, A, "new") == (True, "unchecked", None, None)
    in_use, hold, life, closed = state(held, A, "off")
    assert (in_use, hold) == (True, "unchecked") and life == closed and life


@pytest.mark.parametrize("before, after", [(None, "unchecked"), ("unchecked", "unchecked"), ("full", "full"), ("directory:s1:p1", "directory-moved:s1:p1"),
                                           ("directory-moved:s1:p1", "directory-moved:s1:p1")])
def test_a_move_remembers_the_address_and_never_lowers_a_hold(held, before, after):
    with connect(held, DB) as c:
        c.execute("UPDATE identity.users SET push_hold = %s WHERE id = %s", (before, person(A, "live")))
    with node(held, A) as c:
        assert move(c, A, "live", "elsewhere") == 1
    assert state(held, A, "live") == (True, after, None, None)
    assert used(held, A) == [hashed(A, mail("live"))]


def test_an_address_stays_remembered_when_it_erases_the_account(held):
    with node(held, A) as c:
        remove(c, A, "live")
        assert c.execute(ERASE, (A, person(A, "live"))).rowcount == 1
        create(c, A, "next", mail("live"))
    assert used(held, A) == [hashed(A, mail("live"))] and state(held, A, "next")[1] == "unchecked"


def before_the_upgrade(cluster, who: str) -> None:
    with connect(cluster, DB) as c:
        c.execute("UPDATE identity.users SET push_hold = NULL, push_life = NULL, push_closed_life = NULL WHERE id = %s", (person(A, who),))


def test_the_address_of_somebody_removed_before_the_upgrade_is_remembered_once_it_is_free(held):
    before_the_upgrade(held, "gone")
    with node(held, A) as c:
        assert c.execute(ERASE, (A, person(A, "gone"))).rowcount == 1
    assert used(held, A) == [hashed(A, mail("gone"))] and used(held, B) == []
    with connect(held, DB) as c:                                     # an organisation that is erased leaves nothing
        c.execute("UPDATE identity.users SET push_life = NULL WHERE org_id = %s", (B,))
        c.execute("DELETE FROM identity.users WHERE org_id = %s", (B,))
    assert used(held, B) == []


@pytest.mark.parametrize("had", [False, True, None], ids=["never-had-one", "had-one", "not-known"])
def test_somebody_removed_before_the_upgrade_comes_back_on_hold(held, had):
    before_the_upgrade(held, "gone")
    mark(held, A, had)
    with node(held, A) as c:
        if had is False:
            assert restore(c, A, "gone") == 1
            in_use, hold, life, closed = state(held, A, "gone")
            assert (in_use, hold) == (True, "full") and life == closed and life
        else:
            with pytest.raises(REFUSED):
                restore(c, A, "gone")


# The older copy tool (importOrgDocs, importUserDocs): a column its rows do not name takes the default, also when its follower replaces a row.
COPY_ORG = """/* pipeshub:import.rows */ INSERT INTO identity.orgs (account_type, contact_email, created_at, domain, org_id, slug, updated_at)
  SELECT account_type, contact_email, created_at, domain, org_id, slug, updated_at FROM jsonb_populate_recordset(NULL::identity.orgs, %s::jsonb) ON CONFLICT DO NOTHING"""
FOLLOW_USER = """/* pipeshub:import.rows */ WITH src AS (SELECT created_at, email, id, is_deleted, is_disabled, kind, org_id, role, slug, updated_at
    FROM jsonb_populate_recordset(NULL::identity.users, %s::jsonb)), up AS (
  INSERT INTO identity.users (created_at, email, id, is_deleted, is_disabled, kind, org_id, role, slug, updated_at)
  SELECT created_at, email, id, is_deleted, is_disabled, kind, org_id, role, slug, updated_at FROM src
  ON CONFLICT (org_id, id) DO UPDATE SET created_at = excluded.created_at, email = excluded.email, is_deleted = excluded.is_deleted,
    is_disabled = excluded.is_disabled, kind = excluded.kind, role = excluded.role, slug = excluded.slug, updated_at = excluded.updated_at,
    full_name = DEFAULT, push_hold = DEFAULT, push_life = DEFAULT, push_closed_life = DEFAULT RETURNING 1) SELECT count(*) FROM up"""


def copied(cluster, sql: str, row: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with connect(cluster, DB) as c, c.transaction():
        c.execute("SELECT set_config('app.org_id', %s, true)", (row["org_id"],))
        c.execute("SET LOCAL ROLE pipeshub_import")
        c.execute(sql, (json.dumps([{**row, "created_at": now, "updated_at": now}]),))


def test_the_mark_of_a_new_organisation_is_known_only_when_a_service_made_it(held):
    row = {"slug": "made", "domain": "x.test", "contact_email": "a@x.test", "account_type": "business"}
    copied(held, COPY_ORG, {**row, "org_id": "c" * 24})
    with node(held, "d" * 24) as c:
        c.execute("INSERT INTO identity.orgs (org_id, slug, domain, contact_email, account_type, created_at, updated_at) "
                  "VALUES ($1, 'by-node', 'x.test', 'a@x.test', 'business', now(), now())", ("d" * 24,))
    with connect(held, DB) as c:
        assert c.execute("SELECT org_id, had_custom_source FROM identity.orgs WHERE org_id = ANY(%s) ORDER BY 1", (["c" * 24, "d" * 24],)).fetchall() == [
            ("c" * 24, None), ("d" * 24, False)]


@pytest.mark.parametrize("who, bring_back", [("gone", restore), ("off", switch_on)])
def test_a_removal_that_an_older_copy_wrote_over_still_has_to_be_closed(held, who, bring_back):
    copied(held, FOLLOW_USER, {"org_id": A, "id": person(A, who), "slug": f"{who}-0", "email": mail(who), "kind": "human", "role": "member",
                               "is_deleted": who == "gone", "is_disabled": who == "off"})
    assert state(held, A, who) == (False, "unchecked", None, None)
    mark(held, A, True)
    with node(held, A) as c, pytest.raises(REFUSED):
        bring_back(c, A, who)


def test_service_accounts_and_other_changes_leave_holds_and_addresses_alone(held):
    with node(held, A) as c:
        create(c, A, "bot", "bot@x.test", "service")
        assert switch_off(c, A, "bot") == 1 and switch_on(c, A, "bot") and move(c, A, "bot", "bot2") == 1 and remove(c, A, "bot") == 1
        c.execute("UPDATE identity.users SET full_name = 'New Name' WHERE org_id = $1", (A,))
        c.execute("UPDATE identity.users SET is_deleted = false, is_disabled = false WHERE org_id = $1 AND id = $2", (A, person(A, "live")))
    assert used(held, A) == []
    assert state(held, A, "live") == (True, None, None, None) and state(held, A, "gone") == away("gone")


def test_a_write_of_this_release_is_left_as_it_is(held):
    suspend = """UPDATE identity.users u SET is_disabled = true, push_hold = 'full', push_life = 'life-own', updated_at = $3
          WHERE u.org_id = $1 AND u.id = $2::text AND NOT u.is_deleted AND NOT u.is_disabled AND u.kind <> 'service'"""
    with node(held, A) as c:
        assert c.execute(suspend, (A, person(A, "live"), datetime.now(timezone.utc))).rowcount == 1
        assert state(held, A, "live") == (False, "full", "life-own", None) and used(held, A) == []      # it notes the address itself
        c.execute("UPDATE identity.users SET push_closed_life = push_life WHERE org_id = $1 AND id = $2", (A, person(A, "live")))
        assert switch_on(c, A, "live")
    assert state(held, A, "live") == (True, "full", "life-own", "life-own")


def test_the_copy_role_writes_what_it_found(held):
    with connect(held, DB) as c, c.transaction():
        c.execute("SET LOCAL ROLE pipeshub_import")
        c.execute("UPDATE identity.users SET is_deleted = true, email = 'copied@x.test' WHERE id = %s", (person(A, "live"),))
    assert state(held, A, "live") == (False, None, None, None) and used(held, A) == []


class Later(threading.Thread):
    """Runs ``fn`` on a second connection; ``blocked`` returns once it waits for the first one."""

    def __init__(self, cluster, org, fn) -> None:
        super().__init__(daemon=True)
        self.cluster, self.org, self.fn = cluster, org, fn
        self.pid = self.result = self.error = None

    def run(self):
        try:
            with node(self.cluster, self.org) as c:
                self.pid = c.info.backend_pid
                self.result = self.fn(c)
        except psycopg.Error as e:
            self.error = e

    def blocked(self):
        self.start()
        until = time.monotonic() + 30
        with connect(self.cluster, DB) as c:
            while time.monotonic() < until:
                if self.pid and c.execute("SELECT cardinality(pg_blocking_pids(%s))", (self.pid,)).fetchone()[0]:
                    return self
                assert self.is_alive(), f"it did not wait: {self.result} {self.error}"
                time.sleep(0.02)
        raise AssertionError("it never waited")

    def done(self):
        self.join(30)
        assert not self.is_alive()
        return self


@pytest.mark.parametrize("bring_back, who", [(restore, "gone"), (switch_on, "off")], ids=["invite", "switch-on"])
def test_a_return_waits_for_a_source_that_is_being_noted_and_is_refused(held, bring_back, who):
    with node(held, A) as first:
        with first.transaction():
            assert note_source(first, A) == 1
            second = Later(held, A, lambda c: bring_back(c, A, who)).blocked()
    assert isinstance(second.done().error, REFUSED)
    assert state(held, A, who) == away(who)


@pytest.mark.parametrize("bring_back, who", [(restore, "gone"), (switch_on, "off")], ids=["invite", "switch-on"])
def test_a_source_waits_for_a_return_that_came_first_and_finds_the_person_on_hold(held, bring_back, who):
    with node(held, A) as first:
        with first.transaction():
            bring_back(first, A, who)
            second = Later(held, A, lambda c: note_source(c, A)).blocked()
    assert (second.done().result, second.error) == (1, None)
    assert state(held, A, who) == back(who)


def test_a_return_waits_for_a_change_of_administrators_and_goes_through(held):
    with node(held, A) as first:
        with first.transaction():
            first.execute(LOCK_ORG, (A,))
            second = Later(held, A, lambda c: restore(c, A, "gone")).blocked()
            first.execute("UPDATE identity.users SET role = 'admin' WHERE org_id = $1 AND id = $2", (A, person(A, "live")))
            assert switch_on(first, A, "off")                        # inside the lock itself
    assert (second.done().result, second.error) == (1, None)
    assert state(held, A, "gone") == back("gone") and state(held, A, "off") == back("off")


def test_both_at_the_same_account_end_in_one_deadlock_and_no_half_return(held):
    """The return holds the account and waits for the organisation, the other the reverse. The Node API sends a 40P01 again."""
    lost = []
    with node(held, A) as first:
        try:
            with first.transaction():
                first.execute(LOCK_ORG, (A,))
                second = Later(held, A, lambda c: restore(c, A, "gone")).blocked()
                restore(first, A, "gone")
        except psycopg.errors.DeadlockDetected as e:
            lost.append(e)
    if second.done().error:
        assert isinstance(second.error, psycopg.errors.DeadlockDetected)
        lost.append(second.error)
    assert len(lost) == 1
    assert state(held, A, "gone") == back("gone")
