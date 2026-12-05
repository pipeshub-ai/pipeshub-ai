# pyright: ignore-file

"""
S3 on the simulator – who opens what
====================================

The S3 connector writes no per-object permissions (``_create_s3_permissions`` returns none): who may open its records
is who may use the connector, and what exists is what its key may list. Fifteen people are probed: the admin who
creates the connector, two people given it by name, three members of a team given it, a member of a team that is
not, and eight other members (sim_world.py).

  TC-S3SIM-ACC-001  Not shared: only its creator opens the records; given to two people and a team, exactly those
                    open them; shared with everyone, all fifteen; taken back, those lose them again. (Where the stack
                    does not manage who may use a connector, every member opens a team connector's records.)
  TC-S3SIM-ACC-002  What the key may read: a bucket whose policy denies the key s3:ListBucket is listed but has no
                    records; objects whose s3:GetObject is denied still have records (they are listed), and opening
                    their content is refused without an error page
  TC-S3SIM-ACC-003  A bucket policy that starts denying the key s3:ListBucket removes the bucket's records on the
                    next full sync (strict xfail: they are kept)
"""

import pytest
from connectors.s3.sim_world import PEOPLE, S3World, base_layout, succeeded

EVERYONE = ["admin", *PEOPLE]
REVOKED_KEPT = (
    "a bucket the key can no longer list keeps every record, after a full sync too: its 403 AccessDenied 'proves "
    "nothing' (app/connectors/sources/s3/base_connector.py:977-989 marks the listing failed, :808-819 then skips "
    "remove_records_not_listed and makes the full sync's coverage incomplete)"
)


@pytest.mark.integration
@pytest.mark.s3_sim
@pytest.mark.asyncio(loop_scope="session")
class TestS3SimAccess:

    async def test_tc_s3sim_acc_001_who_the_connector_is_given_to(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        if not w.managed:
            await w.assert_matches_source("team connector, every member", probe=EVERYONE)
            return
        await w.assert_matches_source("not shared: its creator only", probe=EVERYONE)
        w.grant(users=["granted-1", "granted-2"], teams=["team-a"])
        await w.assert_matches_source("given to two people and team-a", probe=EVERYONE)
        w.share_with_everyone(True)
        await w.assert_matches_source("shared with everyone", probe=EVERYONE)
        w.share_with_everyone(False)
        w.revoke(users=["granted-2"], teams=["team-a"])
        await w.assert_matches_source("everyone off, granted-2 and team-a taken back", probe=EVERYONE)
        # A sync after the changes keeps them: the connector's runs do not re-open it to anyone.
        assert succeeded(await w.sync(full=True))
        await w.assert_matches_source("after a full sync", probe=EVERYONE)

    async def test_tc_s3sim_acc_002_what_the_key_may_read(self, s3_world: S3World) -> None:
        w = s3_world
        layout = base_layout()
        layout["docs"] += ["restricted/salaries.csv", "restricted/2026/plan.md"]
        layout["vault"] = ["secret.txt", "deep/er/secret.md"]
        w.load(layout)
        w.make_key()
        w.deny_key("vault", ["s3:ListBucket"])
        w.deny_key("docs", ["s3:GetObject"], "/restricted/*")
        assert succeeded(await w.start())
        oracle = {b["name"]: b for b in w.oracle()["buckets"]}
        assert oracle[w.b("vault")]["listable"] is False
        assert sorted(oracle[w.b("docs")]["unreadable_keys"]) == ["restricted/2026/plan.md", "restricted/salaries.csv"]
        await w.assert_matches_source("a bucket denied, a folder unreadable")
        assert not [r for r in await w.records() if r["externalRecordId"].startswith(w.b("vault"))]
        denied = await w.record_of("docs", "restricted/salaries.csv")
        resp = w.stream(denied["id"])
        assert 400 <= resp.status_code < 500, (
            f"opening an object S3 refuses to the key: HTTP {resp.status_code} {resp.text[:300]}")
        allowed = await w.record_of("docs", "guides/setup.md")
        resp = w.stream(allowed["id"])
        assert resp.status_code == 200 and resp.content.startswith(f"{w.b('docs')}/guides/setup.md".encode()), (
            f"streaming a readable object: HTTP {resp.status_code} {resp.content[:200]!r}")

    @pytest.mark.xfail(strict=True, reason=REVOKED_KEPT)
    async def test_tc_s3sim_acc_003_bucket_access_revoked(self, s3_world: S3World) -> None:
        w = s3_world
        assert succeeded(await w.start(base_layout()))
        await w.assert_matches_source("before the bucket policy")
        w.deny_key("media", ["s3:ListBucket"])
        await w.sync()
        await w.sync(full=True)
        await w.assert_matches_source("after media's policy denied the key and a full sync")
