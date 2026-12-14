"""entry_points scans the repo it is asked about, whole, in the database.

It paged the connector's blocks in key order (a hash) and stopped at 5,000, so on a large connector it ranked a
random sample, and `repo` filtered that sample afterwards. Now the repo's readable, non-test code files are
chosen first and the database returns their uncalled functions and methods (``find_uncalled_blocks``).
"Uncalled" keeps its meaning: no inbound CALLS from a file the caller can read.
"""
import pytest

from app.agents.actions.code_graph import query as q
from app.agents.actions.code_graph.query import entry_points_impl

from .conftest import CONN, ORG, USER, QueryGraphProvider, _block

pytestmark = pytest.mark.asyncio

BIG = 5100  # more uncalled functions than the old scan read, in another repo, with keys that sort first


class Tracking(QueryGraphProvider):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.scoped: list[set[str] | None] = []
        self.pages = 0

    async def find_uncalled_blocks(self, org_id, connector_id, record_ids, *args,
                                   **kwargs) -> tuple[list[dict], str | None]:
        self.scoped.append(None if record_ids is None else set(record_ids))
        return await super().find_uncalled_blocks(org_id, connector_id, record_ids, *args, **kwargs)

    async def get_documents_paginated(self, collection, *args, **kwargs) -> list[dict]:
        if collection == q._BLOCKS:  # the records of the connector are read in pages; its blocks are never scanned client-side
            self.pages += 1
        return await super().get_documents_paginated(collection, *args, **kwargs)


def big_connector(**kwargs) -> Tracking:
    g = Tracking(**kwargs)
    g.record_groups["repo-big"] = {"_key": "repo-big", "orgId": ORG, "connectorId": CONN, "groupName": "acme/big"}
    for n in range(BIG):
        rid = f"rec-big{n // 100}"
        block = _block(f"a{n:05d}", rid, "", f"big_{n}", f"job_{n}")
        block.pop("filePath")
        block["recordGroupId"] = "repo-big"
        g.blocks[block["_key"]] = block
        g.code_files[rid] = f"big/jobs_{n // 100}.py"
        g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid}",
                          "recordGroupId": "repo-big"}
    return g


async def _entry(g: QueryGraphProvider, **kwargs) -> dict:
    return await entry_points_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, **kwargs)


def _names(out: dict) -> set[str]:
    return {p["qualified_name"] for p in out["entry_points"]}


async def test_a_repo_is_ranked_whole_whatever_else_its_connector_holds() -> None:
    out = await _entry(big_connector(), repo="acme/shop")
    assert "function:caller" in _names(out)
    assert out["total"] == len(out["entry_points"]) and out["truncated"] is False
    assert not out.get("scan_capped") and "note" not in out


async def test_the_scope_goes_into_the_query() -> None:
    g = big_connector()
    await _entry(g, repo="acme/shop")
    assert g.scoped and all(s == {"rec-a", "rec-b", "rec-c", "rec-d"} for s in g.scoped)
    assert g.pages == 0  # no client-side scan of the connector's blocks


async def test_unreadable_and_test_files_are_left_out_before_the_query() -> None:
    g = big_connector(deny_records=["rec-a"], file_roles={"rec-c": "test"})
    out = await _entry(g, repo="acme/shop")
    assert all(s <= {"rec-b", "rec-d"} for s in g.scoped)
    assert "function:caller" not in _names(out) and "function:renderPanel" not in _names(out)
    shown = await _entry(big_connector(file_roles={"rec-c": "test"}), repo="acme/shop", include_tests=True)
    assert "function:renderPanel" in _names(shown)


async def test_a_function_whose_only_caller_is_hidden_is_an_entry_point() -> None:
    """A caller in an unreadable file does not count: it neither hides the function nor shows itself."""
    g = big_connector(deny_records=["rec-a"])
    out = await _entry(g, repo="acme/shop")
    assert "function:target" in _names(out) and "src/a.py" not in repr(out)


async def test_a_readable_caller_still_makes_a_function_called() -> None:
    assert "function:target" not in _names(await _entry(big_connector(), repo="acme/shop"))


async def test_the_query_failing_is_an_error_not_an_empty_answer() -> None:
    class Failing(QueryGraphProvider):
        async def find_uncalled_blocks(self, *args, **kwargs) -> tuple[list[dict], str | None]:
            raise RuntimeError("store down")

    with pytest.raises(RuntimeError):
        await _entry(Failing())


async def test_a_caller_who_can_read_nothing_gets_no_entry_points() -> None:
    g = big_connector(allow_user="someone-else")
    out = await _entry(g)
    assert out["entry_points"] == [] and out["total"] == 0 and g.scoped == []


async def test_without_repo_the_whole_connector_is_ranked() -> None:
    out = await _entry(big_connector(), limit=200)
    assert out["total"] == BIG + 3 and not out.get("scan_capped")  # + caller, run, renderPanel of acme/shop


async def test_only_a_real_limit_caps_the_scan_and_the_note_says_which(monkeypatch) -> None:
    monkeypatch.setattr(q, "_ENTRY_SCAN_LIMIT", 1000)
    out = await _entry(big_connector(), limit=10)
    assert out["scan_capped"] is True and out["truncated"] is True
    assert "1000" in out["note"] and "repo" in out["note"]
    small = await _entry(big_connector(), repo="acme/shop")
    assert not small.get("scan_capped")


async def test_the_result_marks_the_repos_it_read_for_graph_status() -> None:
    out = await _entry(big_connector(), repo="acme/shop")
    assert out.get("_graph_groups") == ["repo-1"]


# RP-8: every read entry_points makes is bounded by a declared number, and the bound is enforced.
class Counting(Tracking):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.page_sizes: list[int] = []
        self.unbounded_reads = 0

    async def get_nodes_by_filters(self, collection, *args, **kwargs) -> list[dict]:
        if collection == q._RECORDS:
            self.unbounded_reads += 1
        return await super().get_nodes_by_filters(collection, *args, **kwargs)

    async def get_documents_paginated(self, collection, *args, **kwargs) -> list[dict]:
        rows = await super().get_documents_paginated(collection, *args, **kwargs)
        if collection == q._RECORDS:
            self.page_sizes.append(len(rows))
        return rows

    async def find_uncalled_blocks(self, org_id, connector_id, record_ids, *args, **kwargs) -> tuple[list[dict], str | None]:
        self.uncounted_sizes = [*getattr(self, "uncounted_sizes", []), len(kwargs.get("uncounted_caller_records") or [])]
        return await super().find_uncalled_blocks(org_id, connector_id, record_ids, *args, **kwargs)


def many_files(n: int) -> Counting:
    g = Counting()
    for i in range(n):
        rid = f"rec-m{i:04d}"
        block = _block(f"m{i:04d}", rid, "", f"job_{i}", f"job_{i}")
        block.pop("filePath")
        g.blocks[block["_key"]] = block
        g.code_files[rid] = f"m/job_{i}.py"
        g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid}"}
    return g


async def test_the_connectors_records_are_read_in_declared_pages_never_whole(monkeypatch) -> None:
    monkeypatch.setattr(q, "_ENTRY_PAGE", 7)
    g = many_files(30)
    base = (await _entry(Counting()))["total"]
    out = await _entry(g)
    assert g.unbounded_reads == 0
    assert g.page_sizes and max(g.page_sizes) <= 7 and len(g.page_sizes) >= 30 // 7
    assert not out.get("scan_capped") and out["total"] == base + 30  # all 30 files were scoped and ranked
    assert all(len(s) <= 7 for s in g.scoped if s is not None)  # and the database was asked about them 7 at a time


async def test_a_connector_past_the_record_limit_is_ranked_in_part_and_says_so(monkeypatch) -> None:
    monkeypatch.setattr(q, "_ENTRY_PAGE", 7)
    monkeypatch.setattr(q, "_ENTRY_RECORD_LIMIT", 20)
    g = many_files(30)
    base = (await _entry(Counting()))["total"]
    out = await _entry(g)
    assert out["scan_capped"] is True and out["truncated"] is True and "first 20 files" in out["note"]
    assert "uncalled symbols" not in out["note"]  # only the record limit applied: the note must not blame the symbol limit
    assert out["total"] < base + 30  # only the first 20 records, in key order, were scoped
    assert max(g.page_sizes) <= 7  # every record is still read, a page at a time, to know whom the caller cannot read


async def test_exactly_the_record_limit_is_not_capped(monkeypatch) -> None:
    records = len(many_files(20).records)
    monkeypatch.setattr(q, "_ENTRY_RECORD_LIMIT", records)
    out = await _entry(many_files(20))
    assert not out.get("scan_capped")


async def test_a_caller_in_an_unreadable_file_past_the_record_limit_hides_nothing(monkeypatch) -> None:
    """The limit ranks a prefix; it must not make the list of unreadable callers a prefix too. A function called only from a
    file the caller cannot read, which sits past the limit in key order, is an entry point for the caller."""
    monkeypatch.setattr(q, "_ENTRY_PAGE", 7)
    monkeypatch.setattr(q, "_ENTRY_RECORD_LIMIT", 20)
    g = Counting(deny_records=["rec-zz-secret"])
    for rid, name in (("rec-b0", "target"), ("rec-zz-secret", "secret_caller")):
        block = _block(f"k-{rid}", rid, "", name, name)
        block.pop("filePath")
        g.blocks[block["_key"]] = block
        g.code_files[rid] = f"m/{rid}.py"
        g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid}"}
    g.edges.append({"_from": "blocks/k-rec-zz-secret", "_to": "blocks/k-rec-b0", "relationshipType": "CALLS"})
    for i in range(30):  # enough records between them to put the secret file past the limit
        g.records[f"rec-c{i:02d}"] = {"_key": f"rec-c{i:02d}", "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-c{i}"}
    out = await _entry(g)
    assert out["scan_capped"] is True
    assert "function:target" in _names(out)  # not hidden by a caller the user cannot read


async def test_the_whole_list_of_unreadable_keys_reaches_the_provider_which_counts_it_in_chunks(monkeypatch) -> None:
    """Nothing is dropped from the list (a dropped key lets an unreadable caller hide an entry point); the provider bounds its statements."""
    monkeypatch.setattr(q, "_ENTRY_PAGE", 7)
    g = many_files(40)
    g.deny_records = {f"rec-m{i:04d}" for i in range(0, 40, 2)}  # 20 files the caller cannot read
    await _entry(g)
    assert g.uncounted_sizes and max(g.uncounted_sizes) == 20


async def test_a_repo_whose_records_sort_past_the_record_limit_is_still_ranked_whole(monkeypatch) -> None:
    """Record keys are random, so another repository's records fill the first ``_ENTRY_RECORD_LIMIT`` of a large connector. The limit counts
    the records of the repo asked for, not the connector's: the repo is ranked whole and the answer is not marked capped."""
    monkeypatch.setattr(q, "_ENTRY_PAGE", 7)
    monkeypatch.setattr(q, "_ENTRY_RECORD_LIMIT", 20)
    g = Counting()
    g.record_groups["grp-a"] = {"_key": "grp-a", "orgId": ORG, "connectorId": CONN, "groupName": "acme/a"}
    g.record_groups["grp-b"] = {"_key": "grp-b", "orgId": ORG, "connectorId": CONN, "groupName": "acme/b"}
    for prefix, group, count in (("rec-a", "grp-a", 30), ("rec-z", "grp-b", 5)):  # repo a sorts first and holds more than the limit
        for i in range(count):
            rid = f"{prefix}{i:02d}"
            block = _block(f"k-{rid}", rid, "", f"{prefix}_fn{i}", f"{prefix}_fn{i}")
            block.pop("filePath")
            g.blocks[block["_key"]] = block
            g.code_files[rid] = f"{prefix}/f{i}.py"
            g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-{rid}", "recordGroupId": group}
    b = await _entry(g, repo="acme/b", limit=50)
    assert not b.get("scan_capped") and b["truncated"] is False
    assert {n for n in _names(b) if "rec-z" in n or n.startswith("function:rec-z")} == {f"function:rec-z_fn{i}" for i in range(5)}
    a = await _entry(g, repo="acme/a", limit=50)
    assert a["scan_capped"] is True and "first 20 files" in a["note"] and "pass `repo`" not in a["note"]
