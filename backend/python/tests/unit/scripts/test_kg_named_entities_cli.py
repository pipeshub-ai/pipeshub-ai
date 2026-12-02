"""CLI tests for app.scripts.kg_named_entities."""

from __future__ import annotations

import io
import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.modules.named_entities.consolidation import (
    NamedEntityMergeFailure,
    NamedEntityMergeResult,
    NamedEntityNode,
    OrgConsolidationResult,
    PairEvidence,
    UnmergeConflictError,
)
from app.modules.named_entities.org_linking import OrgLinkResult
from app.scripts.kg_named_entities import (
    EXIT_FAILED,
    EXIT_INVALID,
    EXIT_PARTIAL,
    build_parser,
    execute,
    run,
)

if TYPE_CHECKING:
    import pytest

ORG = "org-1"


def _consolidator() -> MagicMock:
    c = MagicMock()
    c.graph = MagicMock()
    left = NamedEntityNode(key="k1", org_id=ORG, kind="organization", name="Acme", norm_key="acme")
    right = NamedEntityNode(key="k2", org_id=ORG, kind="organization", name="Acme Traders", norm_key="acme traders")
    c.find_candidate_pairs = AsyncMock(return_value=[(left, right)])
    c.gather_evidence = AsyncMock(return_value=[
        PairEvidence(
            left=left,
            right=right,
            winner=right,
            loser=left,
            shared_records=({"recordId": "r1", "recordName": "Contract"},),
            shared_comentions=(),
        ),
    ])
    c.consolidate_org = AsyncMock(side_effect=lambda *a, dry_run, **kw: OrgConsolidationResult(
        candidates_checked=1,
        pairs_confirmed=1,
        merges_applied=0 if dry_run else 1,
        edges_moved=2,
        dry_run=dry_run,
        merges=(NamedEntityMergeResult("k2", "k1", 2, dry_run=dry_run),),
    ))
    c.merge = AsyncMock(side_effect=lambda org, winner, loser, dry_run: NamedEntityMergeResult(winner, loser, 3, dry_run=dry_run))
    c.unmerge = AsyncMock(side_effect=lambda org, loser, dry_run: NamedEntityMergeResult("k2", loser, 2, dry_run=dry_run))
    c.sweep_stray = AsyncMock(side_effect=lambda org, loser, dry_run: NamedEntityMergeResult("k2", loser, 1, dry_run=dry_run))
    return c


async def _run(argv: list[str], consolidator: MagicMock | None = None) -> tuple[int, list[dict], MagicMock]:
    c = consolidator or _consolidator()
    out = io.StringIO()
    code = await run(build_parser().parse_args(argv), c, out)
    return code, [json.loads(line) for line in out.getvalue().splitlines()], c


async def test_candidates_is_read_only() -> None:
    code, lines, c = await _run(["candidates", "--org", ORG])
    assert code == 0
    assert lines == [{
        "kind": "organization",
        "winner": "k2",
        "winner_name": "Acme Traders",
        "loser": "k1",
        "loser_name": "Acme",
        "shared_records": 1,
        "shared_comentions": 0,
    }]
    assert c.find_candidate_pairs.await_args.kwargs["persist_cursor"] is False
    c.merge.assert_not_awaited()


async def test_consolidate_defaults_to_dry_run_and_apply_writes() -> None:
    code, lines, c = await _run(["consolidate", "--org", ORG])
    assert code == 0 and lines[0]["dry_run"] is True
    assert c.consolidate_org.await_args.kwargs["dry_run"] is True

    code, lines, c = await _run(["consolidate", "--org", ORG, "--apply"])
    assert code == 0 and lines[0]["dry_run"] is False
    assert c.consolidate_org.await_args.kwargs["dry_run"] is False


async def test_merge_unmerge_and_sweep_stray_commands() -> None:
    code, lines, _ = await _run(["merge", "--org", ORG, "--winner", "w", "--loser", "l", "--apply"])
    assert code == 0 and lines[0] == {
        "action": "merge",
        "winner": "w",
        "loser": "l",
        "edges": 3,
        "dry_run": False,
        "index_refreshed": True,
        "org_links_reconciled": True,
    }
    code, lines, _ = await _run(["unmerge", "--org", ORG, "--loser", "l"])
    assert code == 0 and lines[0]["action"] == "unmerge" and lines[0]["dry_run"] is True
    assert lines[0]["org_links_reconciled"] is True
    code, lines, _ = await _run(["sweep-stray", "--org", ORG, "--loser", "l", "--apply"])
    assert code == 0 and lines[0]["action"] == "sweep-stray" and lines[0]["dry_run"] is False
    assert lines[0]["org_links_reconciled"] is True


async def test_org_link_reconcile_failure_marks_partial_across_all_commands() -> None:
    c = _consolidator()
    c.consolidate_org = AsyncMock(return_value=OrgConsolidationResult(
        candidates_checked=1,
        pairs_confirmed=1,
        merges_applied=1,
        edges_moved=1,
        index_failures=0,
        org_link_failures=1,
        dry_run=False,
        merges=(NamedEntityMergeResult("w", "l", 1, dry_run=False, index_refreshed=True, org_links_reconciled=False),),
    ))
    c.merge = AsyncMock(return_value=NamedEntityMergeResult("w", "l", 1, dry_run=False, index_refreshed=True, org_links_reconciled=False))
    c.unmerge = AsyncMock(return_value=NamedEntityMergeResult("w", "l", 1, dry_run=False, index_refreshed=True, org_links_reconciled=False))
    c.sweep_stray = AsyncMock(return_value=NamedEntityMergeResult("w", "l", 1, dry_run=False, index_refreshed=True, org_links_reconciled=False))

    for argv in (
        ["consolidate", "--org", ORG, "--apply"],
        ["merge", "--org", ORG, "--winner", "w", "--loser", "l", "--apply"],
        ["unmerge", "--org", ORG, "--loser", "l", "--apply"],
        ["sweep-stray", "--org", ORG, "--loser", "l", "--apply"],
    ):
        code, lines, _ = await _run(argv, consolidator=c)
        assert code == EXIT_PARTIAL
        assert len(lines) == 1
        assert lines[0]["index_refreshed"] is True
        assert lines[0]["org_links_reconciled"] is False


async def test_link_orgs_invokes_reconcile(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_reconcile = AsyncMock(return_value=OrgLinkResult(entities_checked=4, links_written=2, dry_run=True))
    monkeypatch.setattr("app.scripts.kg_named_entities.reconcile_named_entity_org_links", mock_reconcile)
    code, lines, _ = await _run(["link-orgs", "--org", ORG])
    assert code == 0
    assert lines == [{"action": "link-orgs", "entities_checked": 4, "links": 2, "dry_run": True}]


async def test_execute_returns_exit_codes_and_disconnects() -> None:
    graph = MagicMock(ensure_schema=AsyncMock(return_value=False), disconnect=AsyncMock())
    out, err = io.StringIO(), io.StringIO()
    code = await execute(
        build_parser().parse_args(["consolidate", "--org", ORG, "--apply"]),
        graph,
        lambda store: _consolidator(),
        AsyncMock(return_value=None),
        logging.getLogger("cli-test"),
        out,
        err,
    )
    assert code == EXIT_FAILED
    assert "schema setup did not complete" in err.getvalue()
    assert "nothing was written" not in err.getvalue()
    graph.disconnect.assert_awaited_once()

    # Applying mutations must fail closed BEFORE touching the graph if opening a vector store errors.
    uncalled = _consolidator()
    err_store = io.StringIO()
    graph.ensure_schema = AsyncMock(return_value=True)
    code_store_err = await execute(
        build_parser().parse_args(["consolidate", "--org", ORG, "--apply"]),
        graph,
        lambda store: uncalled,
        AsyncMock(side_effect=RuntimeError("qdrant unavailable")),
        logging.getLogger("cli-test"),
        io.StringIO(),
        err_store,
    )
    assert code_store_err == EXIT_FAILED
    uncalled.consolidate_org.assert_not_awaited()
    assert "entity vector store unavailable" in err_store.getvalue()

    code_merge_err = await execute(
        build_parser().parse_args(["merge", "--org", ORG, "--winner", "w", "--loser", "l", "--apply"]),
        graph,
        lambda store: uncalled,
        AsyncMock(side_effect=RuntimeError("qdrant unavailable")),
        logging.getLogger("cli-test"),
        io.StringIO(),
        io.StringIO(),
    )
    assert code_merge_err == EXIT_FAILED
    uncalled.merge.assert_not_awaited()

    # Dry-run continues cleanly even when the entity store fails to open (intentionally non-mutating).
    dry_consolidator = _consolidator()
    code_dry = await execute(
        build_parser().parse_args(["consolidate", "--org", ORG]),
        graph,
        lambda store: dry_consolidator,
        AsyncMock(side_effect=RuntimeError("qdrant unavailable")),
        logging.getLogger("cli-test"),
        io.StringIO(),
        io.StringIO(),
    )
    assert code_dry == 0
    dry_consolidator.consolidate_org.assert_awaited_once()

    c = _consolidator()
    c.merge = AsyncMock(side_effect=ValueError("invalid pair"))
    graph.ensure_schema = AsyncMock(return_value=True)
    code_invalid = await execute(
        build_parser().parse_args(["merge", "--org", ORG, "--winner", "w", "--loser", "l"]),
        graph,
        lambda store: c,
        AsyncMock(return_value=None),
        logging.getLogger("cli-test"),
        io.StringIO(),
        io.StringIO(),
    )
    assert code_invalid == EXIT_INVALID

    c_partial = _consolidator()
    c_partial.merge = AsyncMock(return_value=NamedEntityMergeResult("w", "l", 1, dry_run=False, index_refreshed=False))
    code_partial = await execute(
        build_parser().parse_args(["merge", "--org", ORG, "--winner", "w", "--loser", "l", "--apply"]),
        graph,
        lambda store: c_partial,
        AsyncMock(return_value=None),
        logging.getLogger("cli-test"),
        io.StringIO(),
        io.StringIO(),
    )
    assert code_partial == EXIT_PARTIAL


async def test_main_wires_config_service_into_consolidator(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import patch

    from app.scripts import kg_named_entities

    cfg = MagicMock()
    graph = MagicMock()
    graph.disconnect = AsyncMock()
    store = MagicMock()
    container = MagicMock()
    container.logger.return_value = logging.getLogger("cli-main-test")
    container.graph_provider = AsyncMock(return_value=graph)
    container.config_service.return_value = cfg
    container.entity_vector_store = AsyncMock(return_value=store)

    created: dict[str, object] = {}
    orig_consolidator = kg_named_entities.NamedEntityConsolidator

    def capture_consolidator(**kwargs: object) -> object:
        created.update(kwargs)
        return orig_consolidator(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(kg_named_entities, "NamedEntityConsolidator", capture_consolidator)
    fake_cls = MagicMock()
    fake_cls.init.return_value = container
    with (
        patch("app.containers.indexing.IndexingAppContainer", fake_cls),
        patch.object(kg_named_entities, "execute", AsyncMock(side_effect=lambda _a, _g, make, *_r: (make(store), 0)[1])) as exec_mock,
    ):
        rc = await kg_named_entities._main(["candidates", "--org", ORG])
    assert rc == 0
    exec_mock.assert_awaited_once()
    assert created["config_service"] is cfg


async def test_consolidate_emits_and_counts_failed_merges() -> None:
    c = _consolidator()
    c.consolidate_org = AsyncMock(return_value=OrgConsolidationResult(
        candidates_checked=1,
        pairs_confirmed=1,
        merges_applied=0,
        edges_moved=0,
        dry_run=False,
        merges=(),
        failed_merges=(NamedEntityMergeFailure("w1", "l1", "RuntimeError", partial_commit=True),),
    ))
    code, lines, _ = await _run(["consolidate", "--org", ORG, "--apply"], consolidator=c)
    assert code == EXIT_PARTIAL
    assert lines == [{
        "action": "merge_failed",
        "winner": "w1",
        "loser": "l1",
        "error_type": "RuntimeError",
        "partial_commit": True,
    }]


async def test_unmerge_distinguishes_invalid_args_from_post_checkpoint_conflict() -> None:
    graph = MagicMock()
    graph.ensure_schema = AsyncMock(return_value=True)
    graph.disconnect = AsyncMock()

    c_invalid = _consolidator()
    c_invalid.unmerge = AsyncMock(side_effect=ValueError("named entity 'e1' is not merged"))
    err_invalid = io.StringIO()
    code_invalid = await execute(
        build_parser().parse_args(["unmerge", "--org", ORG, "--loser", "e1", "--apply"]),
        graph,
        lambda store: c_invalid,
        AsyncMock(return_value=None),
        logging.getLogger("cli-test"),
        io.StringIO(),
        err_invalid,
    )
    assert code_invalid == EXIT_INVALID

    c_conflict = _consolidator()
    c_conflict.unmerge = AsyncMock(side_effect=UnmergeConflictError("cannot safely reconstruct mention edge"))
    err_conflict = io.StringIO()
    code_conflict = await execute(
        build_parser().parse_args(["unmerge", "--org", ORG, "--loser", "e1", "--apply"]),
        graph,
        lambda store: c_conflict,
        AsyncMock(return_value=None),
        logging.getLogger("cli-test"),
        io.StringIO(),
        err_conflict,
    )
    assert code_conflict == EXIT_FAILED
    payload = json.loads(err_conflict.getvalue().strip())
    assert payload["action"] == "unmerge"
    assert payload["loser"] == "e1"
    assert payload["status"] == "partial"
    assert payload["pending"] is True
