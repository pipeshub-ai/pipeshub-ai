"""The lock-time harness's own arithmetic (tests/upgrade_locks.py): hold intervals from pg_locks samples, probe stalls and the gate.
No PostgreSQL needed."""
from .upgrade_locks import AE, LOADS, SHARE, exit_code, gate, holds, window, worst_stall


def sample(t, **pids):
    """A sample at time t: pid -> (statement, [(oid, mode), ...]), as the sampler stores it (oid * 10 + mode)."""
    return t, {int(p[1:]): (stmt, tuple(oid * 10 + mode for oid, mode in locks)) for p, (stmt, locks) in pids.items()}


TABLES = {100: "graph.edges", 101: "graph.edges", 200: "identity.users"}     # 101 is an index of graph.edges


def test_a_hold_is_the_continuous_span_up_to_its_release():
    s = [sample(t, p1=("rev", [(100, AE)])) for t in (0.0, 1.0, 2.0)] + [sample(3.0, p1=("commit", []))]
    assert holds(s, TABLES) == [{"table": "graph.edges", "mode": "AccessExclusive", "hold_s": 2.0, "stmt": "rev"}]


def test_a_lock_taken_and_released_early_does_not_stretch_the_hold_to_commit():
    online = [sample(0.0, p1=("online", [(100, AE)])), sample(0.1, p1=("online", [(100, AE)]))]
    gap = [sample(t, p1=("other", [])) for t in (0.2, 3.0)]
    late = [sample(t, p1=("late", [(100, AE)])) for t in (5.0, 5.5, 6.0)]
    assert holds(online + gap + late, TABLES)[0]["hold_s"] == 1.0          # not 6.0, from the online step's lock


def test_holds_roll_indexes_up_per_mode_and_skip_relations_made_by_the_upgrade():
    s = [sample(0.0, p1=("idx", [(101, SHARE)])),
         sample(1.0, p1=("re-secure", [(101, SHARE), (100, AE), (200, AE), (999, AE)])),
         sample(4.0, p1=("re-secure", [(101, SHARE), (100, AE), (200, AE), (999, AE)])),
         sample(4.5, p1=("re-secure", [(100, AE)])),
         sample(5.0, p1=("done", []))]
    assert holds(s, TABLES) == [
        {"table": "graph.edges", "mode": "Share", "hold_s": 4.0, "stmt": "idx"},
        {"table": "graph.edges", "mode": "AccessExclusive", "hold_s": 3.5, "stmt": "re-secure"},
        {"table": "identity.users", "mode": "AccessExclusive", "hold_s": 3.0, "stmt": "re-secure"},
    ]                                                                       # oid 999 existed only after the upgrade began


def test_the_same_lock_in_two_sessions_is_two_holds():
    s = [sample(0.0, p1=("a", [(200, AE)])), sample(1.0, p1=("a", [(200, AE)])),
         sample(1.5, p2=("b", [(200, AE)])), sample(2.0, p2=("b", [(200, AE)])), sample(2.5)]
    assert holds(s, TABLES)[0]["hold_s"] == 1.0


def test_the_window_is_one_sessions_longest_continuous_writer_blocking_span():
    s = [sample(0.0, p1=("a", [(100, SHARE)])), sample(2.0, p1=("a", [(100, AE)])), sample(2.5, p1=("a", [])),
         sample(3.0, p1=("b", [(200, AE)])), sample(3.5, p1=("b", [(200, AE)]))]
    assert window(s) == 2.0
    many = [sample(t, p1=("x", [(o, AE) for o in range(n)])) for t, n in ((0.0, 5), (1.0, 20), (2.0, 25), (3.0, 5))]
    assert window(many, min_ae=20) == 1.0


def test_a_probe_stall_counts_only_ops_started_while_the_upgrade_ran():
    lat = [(0.0, 9.0), (9.6, 1.0), (10.0, 3.5), (20.0, 0.2), (31.0, 8.0)]       # (started, seconds)
    assert worst_stall(lat, t0=10.0, t1=30.0) == 3.5                             # 9.6 is inside the 0.5 s lead-in


def run(shape="realistic", load="none", rc=0, stall=0.5, errors=None, hold=1.0, n=0, wall=12.0, retries=0):
    probes = {} if load == "stopped" else {"edges_writer": {"max_s": stall, "errors": errors or {}}}     # the app stopped: no session
    return {"shape": shape, "load": load, "run": n, "rc": rc, "wall_s": wall, "probes": probes, "loads": {},
            "retry_lines": ["migrate: lock timeout, retrying (1; 358s of PG_MIGRATE_DDL_WAIT_S left)"] * retries,
            "holds": [{"table": "graph.edges", "mode": "AccessExclusive", "hold_s": hold, "stmt": "x"}]}


def green(shape="realistic", **kw):
    return [run(shape, load, n=i, **kw) for load in LOADS for i in range(10)]


def verdicts(rules, shape="realistic"):
    return {r["rule"]: r["ok"] for r in rules if r["shape"] == shape}


def swap(bad, shape="realistic"):
    """Ten green runs of every load, with one of bad's load replaced by bad."""
    rs = green(shape)
    rs.remove(next(r for r in rs if r["load"] == bad["load"]))
    return [*rs, bad]


def failed(rules):
    return [r["rule"] for r in rules if not r["ok"]]


def test_ten_green_runs_per_load_pass_and_only_the_upgrade_rules_block():
    rules = gate(green())
    assert rules and all(r["ok"] for r in rules)
    assert {r["group"] for r in rules if r["blocking"]} == {"upgrade"}
    assert {r["group"] for r in rules if not r["blocking"]} == {"online readiness"}
    assert exit_code(rules, report_only=False) == 0


def test_an_upgrade_rule_breach_blocks():
    cases = [("exits 0", run(load="stopped", rc=7)), ("exits 0", run(load="rowlock", rc=4)),
             ("retry with the app stopped", run(load="stopped", retries=1)), ("wall time", run(load="stopped", wall=60.5))]
    for word, bad in cases:
        rules = gate(swap(bad))
        assert len(failed(rules)) == 1 and word in failed(rules)[0], (word, failed(rules))
        assert exit_code(rules, report_only=False) == 1
        assert exit_code(rules, report_only=True) == 0


def test_an_online_readiness_breach_is_reported_and_blocks_only_with_online():
    cases = [("stall", run(stall=3.2)), ("error", run(errors={"40P01": 1})), ("hold", run(hold=3.01)),
             ("retry beside", run(load="rowlock", retries=2))]
    for word, bad in cases:
        rules = gate(swap(bad))
        assert len(failed(rules)) == 1 and word in failed(rules)[0], (word, failed(rules))
        assert not any(r["blocking"] for r in rules if not r["ok"])
        assert exit_code(rules, report_only=False) == 0
        assert exit_code(gate(swap(bad), online=True), report_only=False) == 1


def test_the_wall_ceiling_reads_only_the_app_stopped_runs_and_holds_at_60_s():
    assert not failed(gate(swap(run(load="rowlock", wall=83.0))))      # a held row lock makes the upgrade wait: not downtime
    assert not failed(gate(swap(run(load="stopped", wall=60.0))))


def test_without_app_stopped_runs_the_stop_first_rules_fail():
    rules = gate([r for r in green() if r["load"] != "stopped"])
    assert len(failed(rules)) == 3 and all(r["blocking"] for r in rules if not r["ok"])


def test_a_deadlock_lost_by_a_load_session_fails_like_a_probes():
    bad = run()
    bad["loads"] = {"batch10k": {"max_s": 0.1, "errors": {"40P01": 1}}}
    assert not verdicts(gate(swap(bad)))["no application session error (40P01 included)"]


def test_fewer_than_ten_runs_of_any_load_is_not_a_pass():
    rules = gate([r for r in green() if not (r["load"] == "rowlock" and r["run"] == 9)])
    assert failed(rules) == ["migrate exits 0 in 10 of 10 runs of every load"]
    assert not verdicts(gate([r for r in green() if r["load"] != "batch10k"]))["migrate exits 0 in 10 of 10 runs of every load"]


def test_the_64_leaf_shape_is_reported_and_blocks_only_with_online():
    rules = gate(green() + green("leaves64", stall=5.0))
    assert not verdicts(rules, "leaves64")["no probe stall over 3.0 s"]
    assert not any(r["blocking"] for r in rules if r["shape"] == "leaves64")
    assert exit_code(rules, report_only=False) == 0
    assert exit_code(gate(green() + green("leaves64", stall=5.0), online=True), report_only=False) == 1
    assert list(dict.fromkeys(r["shape"] for r in gate(green("leaves64") + green()))) == ["realistic", "leaves64"]   # blocking first


def test_the_million_row_shape_never_blocks():
    for online in (False, True):
        rules = gate(green() + green("rows1m", wall=61.0, stall=5.0), online=online)
        assert not verdicts(rules, "rows1m")["migrate wall time at most 60 s with the app stopped"]
        assert exit_code(rules, report_only=False) == 0
