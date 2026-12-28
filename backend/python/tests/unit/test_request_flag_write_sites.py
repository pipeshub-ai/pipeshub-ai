"""A tripwire for the two request flags of a connector, ``pendingResync`` and ``pendingFullSync``: booleans with many writers.

A request sets a flag. A clear decided on a run's behalf is a compare-and-set that expects the flag and the run; one that is not (a
person's Stop, the drain of parked rows, a connector that cannot run, a delete) stays blind and is listed as such. The test walks the syntax
tree of ``app/`` and lists every write of either flag with the function it is in, whether it sets or clears, and how it is written
(``cas``: ``update_node_fields_if_match`` with the flag in its expected fields; ``cas-without-flag``: the same call without it, a conditional
write on the row the caller read; ``blind``: ``update_node`` / ``batch_upsert_nodes``; ``built``: a dict built for another call). The flag's name
is found as the constant, its literal, a local alias of either, or ``getattr(<anything>, "<CONSTANT>")``.

A new write site, or a compare-and-set rewritten as a blind write when the flag is named in the call's own dict literal or comes from a
listed builder, changes the list and fails the test until it is listed here with the reason it is safe. It does not follow a dict that is first
bound to a variable and built elsewhere: a write of that shape is not seen. Adding a write of a request flag changes what a request means for every writer that reads it, so it
needs a design review, not only a line in this list."""
from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"
FLAGS = {"PENDING_RESYNC": "pendingResync", "PENDING_FULL_SYNC": "pendingFullSync"}
LITERALS = {v: k for k, v in FLAGS.items()}
_CAS = "update_node_fields_if_match"
# Functions that return a dict holding request flags: each call of one is a write site, and how its result is written is part of the key.
BUILDERS = {"_queued_fields"}


def _flag_of(node: ast.AST | None, aliases: dict[str, str]) -> str | None:
    """Which flag ``node`` names (``pendingResync`` or ``pendingFullSync``), or None."""
    if isinstance(node, ast.Attribute) and node.attr in FLAGS:
        return FLAGS[node.attr]
    if isinstance(node, ast.Name):
        return FLAGS.get(node.id) or aliases.get(node.id)
    if isinstance(node, ast.Constant) and node.value in LITERALS:
        return node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) > 1:
        named = node.args[1]
        if isinstance(named, ast.Constant) and named.value in FLAGS:
            return FLAGS[named.value]
        return _flag_of(named, aliases)
    return None


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Local names bound to a flag's name: ``k = FLAG``, ``k: str = FLAG``, ``a, b = FLAG, other``."""
    found: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    flag = _flag_of(n.value, found)
                    if flag:
                        found[target.id] = flag
                elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(n.value, (ast.Tuple, ast.List)):
                    for t, v in zip(target.elts, n.value.elts, strict=False):
                        flag = _flag_of(v, found)
                        if isinstance(t, ast.Name) and flag:
                            found[t.id] = flag
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
            flag = _flag_of(n.value, found)
            if flag:
                found[n.target.id] = flag
    return found


def _writes(tree: ast.AST) -> list[tuple[str, str, str, str]]:
    """(flag, function, set|clear|remove, cas|cas-without-flag|blind|built) for every write of a request flag in ``tree``, one per site.

    Sites: a dict key, ``dict(flag=...)``, ``d[flag] = ...``, ``d.setdefault(flag, ...)``, ``dict.fromkeys([flag, ...], ...)``,
    ``dict([(flag, ...)])``, and the two ways a flag travels without being named at the write: a call of a builder that returns one
    (``BUILDERS``, reported as ``builder:<name>`` with how its result is written), and a call of ``queue_behind_run`` that may ask for a full
    sync (``full_sync`` anything but a constant False, reported as ``pendingFullSync`` ``via:queue_behind_run``)."""
    aliases = _aliases(tree)
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    def function_of(node: ast.AST) -> str:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name
        return "<module>"

    def call_name(call: ast.Call) -> str:
        return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")

    def mechanism(container: ast.AST, flag: str) -> str:
        call = parents.get(container)
        while call is not None and not isinstance(call, ast.Call):
            if isinstance(call, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                return "built"
            call = parents.get(call)
        if call is None:
            return "built"
        name = call_name(call)
        if name == _CAS:
            expected = call.args[3] if len(call.args) > 3 else next((k.value for k in call.keywords if k.arg == "expected"), None)
            has_flag = isinstance(expected, ast.Dict) and any(_flag_of(k, aliases) == flag for k in expected.keys)
            return "cas" if has_flag else "cas-without-flag"
        if name in {"update_node", "batch_upsert_nodes"}:
            return "blind"
        return "built"

    def kind(value: ast.AST | None) -> str:
        if isinstance(value, ast.Constant) and value.value is False:
            return "clear"
        if isinstance(value, ast.Constant) and value.value is None:
            return "remove"
        return "set"

    found: list[tuple[str, str, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                flag = _flag_of(key, aliases)
                if flag:
                    # the dict that is the expected fields of a compare-and-set is a read, not a write
                    call = parents.get(node)
                    if isinstance(call, ast.Call) and call_name(call) == _CAS and (
                        (len(call.args) > 3 and call.args[3] is node) or any(k.arg == "expected" and k.value is node for k in call.keywords)
                    ):
                        continue
                    found.append((flag, function_of(node), kind(value), mechanism(node, flag)))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _flag_of(node.slice, aliases):
            value = parents.get(node)
            found.append((_flag_of(node.slice, aliases) or "", function_of(node), kind(getattr(value, "value", None)), mechanism(node, "")))
        elif isinstance(node, ast.keyword) and node.arg in LITERALS:
            found.append((node.arg, function_of(node), kind(node.value), mechanism(node, node.arg)))
        elif isinstance(node, ast.Call):
            name = call_name(node)
            if name == "setdefault" and node.args and _flag_of(node.args[0], aliases):
                found.append((_flag_of(node.args[0], aliases) or "", function_of(node), kind(node.args[1] if len(node.args) > 1 else None), mechanism(node, "")))
            elif name == "fromkeys" and node.args and isinstance(node.args[0], (ast.List, ast.Tuple, ast.Set)):
                value = node.args[1] if len(node.args) > 1 else None
                found.extend((flag, function_of(node), kind(value), mechanism(node, flag)) for e in node.args[0].elts if (flag := _flag_of(e, aliases)))
            elif name == "dict" and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
                pairs = [p for p in node.args[0].elts if isinstance(p, (ast.Tuple, ast.List)) and len(p.elts) == 2]
                found.extend((flag, function_of(node), kind(p.elts[1]), mechanism(node, flag)) for p in pairs if (flag := _flag_of(p.elts[0], aliases)))
            elif name in BUILDERS:
                found.append((f"builder:{name}", function_of(node), "set", mechanism(node, "")))
            elif name == "queue_behind_run":
                full = next((k.value for k in node.keywords if k.arg == "full_sync"), None)
                if full is not None and not (isinstance(full, ast.Constant) and full.value is False):
                    found.append(("pendingFullSync", function_of(node), "set", "via:queue_behind_run"))
    return sorted(found)


# (file under app/, flag, function, set|clear|remove, mechanism): (how many sites, the reason it is safe). A count that rises or falls is a change.
ALLOWED: dict[tuple[str, str, str, str, str], tuple[int, str]] = {
    ('connectors/api/router.py', 'pendingFullSync', '_owe_full_sync', 'set', 'built'): (
        1,
        "a person's filter or config change that owes a full sync: a request",
    ),
    ('connectors/api/router.py', 'pendingFullSync', 'update_connector_instance_config', 'set', 'built'): (
        1,
        'a config change that owes a full sync: a request',
    ),
    ('connectors/api/router.py', 'pendingFullSync', 'update_connector_instance_filters_sync_config', 'set', 'built'): (
        1,
        'a filter change that owes a full sync: a request',
    ),
    ('connectors/core/base/connector/connector_service.py', 'pendingResync', '_request_sync', 'set', 'blind'): (
        1,
        'a connector asks to be synced again: a request',
    ),
    ('connectors/core/base/data_processor/data_source_entities_processor.py', 'pendingFullSync', 'owe_full_sync', 'set', 'blind'): (
        1,
        'a request, only ever set: for a licence change at the start of an incremental run, and for an address that passed to another '
        'account. Only the start of a full sync clears it, so the second caller asks before its change is saved (a crash in between '
        'still owes it) and again after (a full sync that started in between may have read the earlier state)',
    ),
    ('connectors/core/base/data_processor/link_catchup.py', 'pendingFullSync', '_close', 'set', 'cas-without-flag'): (
        1,
        'a link catch-up owes a full sync, a conditional write on the row it read',
    ),
    ('connectors/core/sync/licence_lift.py', 'pendingFullSync', '_owed_full_sync', 'set', 'built'): (
        3,
        'a licence lift owes a full sync: a request',
    ),
    ('connectors/core/sync/licence_lift.py', 'pendingResync', '_owed_full_sync', 'set', 'built'): (
        1,
        'a licence lift owes a full sync: a request',
    ),
    ('connectors/core/sync/resume_claim.py', 'builder:_queued_fields', '_queue_rounds', 'set', 'cas-without-flag'): (
        1,
        'the QUEUED fields of queue_behind_run (pendingResync, and pendingFullSync for a requested full sync or a dead full sync, as repair_stale_sync leaves it) are written only as a compare-and-set on the row as read. A blind write of them, or a call from any other function, is a new request writer',
    ),
    ('connectors/core/sync/resume_claim.py', 'pendingFullSync', '_queued_fields', 'set', 'built'): (
        1,
        'queue_behind_run: a requested full sync, and a dead FULL_SYNCING run, whose prep removed the sync points and so owes a full sync (as repair_stale_sync leaves it). Written only inside the compare-and-set of queue_behind_run on the row as read',
    ),
    ('connectors/core/sync/resume_claim.py', 'pendingResync', '_queued_fields', 'set', 'built'): (
        1,
        'queue_behind_run: the request that could not start, written only inside a compare-and-set on the row as read',
    ),
    ('connectors/core/sync/resume_claim.py', 'pendingResync', 'owe_catch_up_on_live_run', 'set', 'cas-without-flag'): (
        1,
        'the catch-up a live run owes, a compare-and-set on that run (its status, start and stop mark): a set, so the flag is not an expected field',
    ),
    ('connectors/core/sync/sync_dispatcher.py', 'pendingResync', 'submit_or_owe', 'set', 'blind'): (
        1,
        'a change at the source (a webhook, a push) that came while a sync runs: a request',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingFullSync', '_finalize', 'set', 'built'): (
        1,
        'a run cut short owes a full sync',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingFullSync', 'repair_stale_sync', 'set', 'built'): (
        1,
        'the repair of an interrupted full sync owes it again',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingFullSync', 'write_app_status', 'clear', 'built'): (
        1,
        "the run's start status write: a full sync's own start clears what it serves",
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingFullSync', 'write_app_status', 'set', 'built'): (
        1,
        "a run's status write carries a full sync it still owes",
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', '_drain_once', 'clear', 'cas-without-flag'): (
        1,
        "the drain clears a queued row's flag after publishing it, a conditional write on the row it read",
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', '_finalize', 'set', 'built'): (
        1,
        'a run cut short by shutdown still owes its request',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', '_read_org_queue', 'clear', 'blind'): (
        1,
        'a queued connector that cannot run is owed nothing',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', '_reissue_pending_resync', 'clear', 'cas-without-flag'): (
        1,
        'cleared only after an accepted publish, a conditional write on the row it read',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', '_store_idle', 'set', 'cas-without-flag'): (
        1,
        'a finished run hands back the request it could not serve, a conditional write on its run',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', 'record_stop', 'clear', 'built'): (
        1,
        "a person's Stop cancels what was asked before it, in one compare-and-set with the stop mark",
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', 'repair_stale_sync', 'set', 'built'): (
        1,
        'the repair of an interrupted run owes it a resume, a compare-and-set on the run as read',
    ),
    ('connectors/core/sync/sync_runner.py', 'pendingResync', 'write_app_status', 'clear', 'built'): (
        1,
        "the run's start status write clears the request it serves",
    ),
    ('connectors/services/event_service.py', 'pendingFullSync', '_mark_queued', 'set', 'via:queue_behind_run'): (
        1,
        "the event handler passes the request's own fullSync to the helper, which writes pendingFullSync only on a row that is not running or is dead. No other caller may ask for one",
    ),
    ('connectors/services/event_service.py', 'pendingFullSync', '_persist_pending_resync', 'set', 'built'): (
        1,
        'a declined start records the request',
    ),
    ('connectors/services/event_service.py', 'pendingResync', '_drop_queued_intent', 'clear', 'built'): (
        1,
        'a connector that cannot run is owed nothing',
    ),
    ('connectors/services/event_service.py', 'pendingResync', '_handle_delete', 'clear', 'blind'): (
        1,
        'the connector is being deleted',
    ),
    ('connectors/services/event_service.py', 'pendingResync', '_persist_pending_resync', 'set', 'built'): (
        1,
        'a declined start records the request',
    ),
    ('connectors/sources/box/connector.py', 'pendingFullSync', '_settle_owner_edges', 'set', 'blind'): (
        1,
        'the connector owes a full sync after settling owner edges: a request',
    ),
    ('connectors_main.py', 'pendingFullSync', '_reset_org_stale_sync_state', 'set', 'built'): (
        1,
        'the start-up sweep owes an interrupted full sync its resume',
    ),
    ('connectors_main.py', 'pendingResync', '_reset_org_stale_sync_state', 'set', 'built'): (
        1,
        'the start-up sweep owes an interrupted run its resume',
    ),
    ('services/messaging/kafka/handlers/entity.py', 'pendingResync', '_handle_app_disabled', 'clear', 'blind'): (
        1,
        'a connector turned off while queued is owed nothing',
    ),
}


def _collect() -> list[tuple[str, str, str, str, str]]:
    """Every write site in ``app/``, one entry per site (a function with two writes appears twice)."""
    out: list[tuple[str, str, str, str, str]] = []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if not any(f in text for f in (*FLAGS, *LITERALS, *BUILDERS, "queue_behind_run")):
            continue
        rel = str(path.relative_to(APP))
        if rel == "schema/arango/documents.py" or rel.endswith("constants.py"):
            continue
        for flag, function, kind, how in _writes(ast.parse(text)):
            out.append((rel, flag, function, kind, how))
    return sorted(out)


def test_every_write_of_a_request_flag_is_listed_with_its_reason() -> None:
    found = sorted(_collect())
    listed = sorted(key for key, (count, _reason) in ALLOWED.items() for _ in range(count))
    assert found == listed, (
        "a write of pendingResync or pendingFullSync was added, removed, or changed from a compare-and-set to a blind write. A new write of a "
        "request flag changes what a request means for every writer and reader of it: it needs a design review (a one-way decision), then an "
        f"entry here with the reason it is safe. found {found}"
    )


def test_the_blind_queue_writers_are_not_listed() -> None:
    """The three writers that overwrote a run's row with QUEUED are gone: a blind set of a flag next to ``status: QUEUED`` is not allowed back."""
    for (_file, _flag, function, kind, how) in ALLOWED:
        assert not (function in {"_mark_queued", "_queue_failed_start", "start_sync_with_outcome"} and kind == "set" and how in {"blind", "built"}), function


# --- the walker itself: every shape a per-file line count misses -----------------------------------------------------------------
def test_the_walker_sees_a_keyword_form() -> None:
    assert _writes(ast.parse("async def f(g):\n    await g.update_node('c', 'apps', dict(pendingResync=False))\n")) == [("pendingResync", "f", "clear", "built")]


def test_the_walker_tells_the_two_flags_apart() -> None:
    src = "async def f(g):\n    await g.update_node('c', 'apps', {'pendingFullSync': True})\n"
    assert _writes(ast.parse(src)) == [("pendingFullSync", "f", "set", "blind")]


def test_the_walker_sees_a_write_on_a_line_that_also_reads() -> None:
    src = "async def f(g, app):\n    await g.update_node('c', 'apps', {**app, 'pendingResync': app.get('x')})\n"
    assert _writes(ast.parse(src)) == [("pendingResync", "f", "set", "blind")]


def test_the_walker_tells_a_compare_and_set_from_a_blind_clear_in_the_same_function() -> None:
    cas = "async def f(g):\n    await g.update_node_fields_if_match('c', 'apps', {PENDING_RESYNC: False}, {PENDING_RESYNC: True})\n"
    blind = "async def f(g):\n    await g.update_node('c', 'apps', {PENDING_RESYNC: False})\n"
    without_flag = "async def f(g):\n    await g.update_node_fields_if_match('c', 'apps', {PENDING_RESYNC: False}, {'status': 'IDLE'})\n"
    assert _writes(ast.parse(cas)) == [("pendingResync", "f", "clear", "cas")]
    assert _writes(ast.parse(blind)) == [("pendingResync", "f", "clear", "blind")]
    assert _writes(ast.parse(without_flag)) == [("pendingResync", "f", "clear", "cas-without-flag")]


def test_the_walker_sees_a_key_reached_through_an_alias_or_getattr() -> None:
    alias = "async def f(g):\n    _k = ConnectorStateKeys.PENDING_FULL_SYNC\n    await g.update_node('c', 'apps', {_k: False})\n"
    via_getattr = "async def f(g):\n    await g.update_node('c', 'apps', {getattr(ConnectorStateKeys, 'PENDING_RESYNC'): False})\n"
    assert _writes(ast.parse(alias)) == [("pendingFullSync", "f", "clear", "blind")]
    assert _writes(ast.parse(via_getattr)) == [("pendingResync", "f", "clear", "blind")]


def test_the_walker_sees_a_subscript_store() -> None:
    assert _writes(ast.parse("def f(u):\n    u[PENDING_RESYNC] = True\n")) == [("pendingResync", "f", "set", "built")]


def test_the_walker_sees_setdefault_fromkeys_and_dict_of_pairs() -> None:
    assert _writes(ast.parse("def f(u):\n    u.setdefault(PENDING_RESYNC, True)\n")) == [("pendingResync", "f", "set", "built")]
    assert _writes(ast.parse("def f(g):\n    return dict.fromkeys(['pendingResync', 'x'], True)\n")) == [("pendingResync", "f", "set", "built")]
    assert _writes(ast.parse("def f(g):\n    return dict([('pendingFullSync', True)])\n")) == [("pendingFullSync", "f", "set", "built")]


def test_the_walker_sees_an_annotated_or_unpacked_alias() -> None:
    annotated = "async def f(g):\n    k: str = 'pendingFullSync'\n    await g.update_node('c', 'apps', {k: True})\n"
    unpacked = "async def f(g):\n    a, b = 'pendingResync', 'x'\n    await g.update_node('c', 'apps', {a: True})\n"
    assert _writes(ast.parse(annotated)) == [("pendingFullSync", "f", "set", "blind")]
    assert _writes(ast.parse(unpacked)) == [("pendingResync", "f", "set", "blind")]


def test_the_walker_tells_a_removal_from_a_set() -> None:
    assert _writes(ast.parse("def f(u):\n    return {PENDING_RESYNC: None}\n")) == [("pendingResync", "f", "remove", "built")]


def test_the_walker_sees_a_flag_carried_by_the_builder_and_how_it_is_written() -> None:
    cas = "async def f(g):\n    await g.update_node_fields_if_match('c', 'apps', _queued_fields(d), {'status': 'x'})\n"
    blind = "async def f(g):\n    await g.update_node('c', 'apps', _queued_fields(d))\n"
    assert _writes(ast.parse(cas)) == [("builder:_queued_fields", "f", "set", "cas-without-flag")]
    assert _writes(ast.parse(blind)) == [("builder:_queued_fields", "f", "set", "blind")]


def test_the_walker_sees_a_call_that_may_ask_for_a_full_sync() -> None:
    asks = "async def f(g, full):\n    await queue_behind_run(g, 'c', full_sync=full)\n"
    always = "async def f(g):\n    await queue_behind_run(g, 'c', full_sync=True)\n"
    never = "async def f(g):\n    await queue_behind_run(g, 'c', full_sync=False)\n    await queue_behind_run(g, 'c')\n"
    assert _writes(ast.parse(asks)) == [("pendingFullSync", "f", "set", "via:queue_behind_run")]
    assert _writes(ast.parse(always)) == [("pendingFullSync", "f", "set", "via:queue_behind_run")]
    assert _writes(ast.parse(never)) == []


def test_two_writes_in_one_function_are_two_sites() -> None:
    src = "async def f(g):\n    await g.update_node('c', 'apps', {PENDING_RESYNC: True})\n    await g.update_node('d', 'apps', {PENDING_RESYNC: True})\n"
    assert _writes(ast.parse(src)) == [("pendingResync", "f", "set", "blind")] * 2
