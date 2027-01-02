"""A repo named by a record group id is expanded to that repo's groups only: another repo that ends in the same name segment is not a
candidate and its child groups are not read (``_repo_groups``)."""
import pytest

from app.agents.actions.code_graph import ops

pytestmark = pytest.mark.asyncio

ORG, CONN = "org-1", "conn-1"


class Groups:
    def __init__(self, n: int) -> None:
        self.tops = [{"_key": f"top{i}", "orgId": ORG, "connectorId": CONN, "externalGroupId": f"ext{i}", "groupName": f"owner{i}/common", "repoKey": "common"}
                     for i in range(n)]
        self.child_reads = 0

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, raise_on_error=False) -> list[dict]:
        if "parentExternalGroupId" in filters:
            self.child_reads += 1
            return [{"_key": "code-" + filters["parentExternalGroupId"]}]
        return list(self.tops)

    async def get_nodes_by_field_in(self, collection, field_name, field_values, return_fields=None, raise_on_error=False) -> list[dict]:
        return [t for t in self.tops if t.get(field_name) in field_values]


async def test_a_group_id_reads_the_children_of_its_own_repo_only() -> None:
    g = Groups(100)
    groups = await ops._repo_groups(g, ORG, "top7", CONN)
    assert groups == ["code-ext7", "top7"] and g.child_reads == 1, (groups, g.child_reads)


async def test_a_name_still_reaches_every_repo_that_ends_in_it() -> None:
    g = Groups(3)
    groups = await ops._repo_groups(g, ORG, "common", CONN)
    assert groups == sorted(["common", *(f"top{i}" for i in range(3)), *(f"code-ext{i}" for i in range(3))]) and g.child_reads == 3


async def test_an_owner_and_name_reads_that_repo_only() -> None:
    """`owner3/common` is not `owner1/common`: the other repos with the same last segment are not candidates, so they cannot use up a scan."""
    g = Groups(5)
    groups = await ops._repo_groups(g, ORG, "owner3/common", CONN)
    assert groups == ["code-ext3", "owner3/common", "top3"] and g.child_reads == 1, (groups, g.child_reads)
