"""the container entrypoint wrapper (POSIX sh) derives exactly what the typed budget does, from the same cgroup files."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.support.store_memory import budget as b
from tests.support.store_memory.budget import (
    BudgetError,
    ContainerMemory,
    Overrides,
    derive,
)
from tests.support.store_memory.container import cpus as probe_cpus
from tests.support.store_memory.container import probe

WRAPPER = next(p for p in Path(__file__).resolve().parents if (p / "deployment/docker-compose/neo4j/memory-entrypoint.sh").exists()) / "deployment/docker-compose/neo4j/memory-entrypoint.sh"
MIB = 1024 * 1024


def run_wrapper(root: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full = {"PATH": os.environ["PATH"], "PIPESHUB_NEO4J_MEMORY_DRY_RUN": "1", "PIPESHUB_CGROUP_ROOT": str(root), "PIPESHUB_MEMINFO": str(root / "meminfo"),
            "PIPESHUB_PROC_CGROUP": str(root / "proc_cgroup"), "PIPESHUB_NPROC": "8"}
    full.update(env or {})
    return subprocess.run(["/bin/sh", str(WRAPPER)], env=full, capture_output=True, text=True, check=False)


def settings_of(proc: subprocess.CompletedProcess[str]) -> dict[str, str]:
    return dict(line.split("=", 1) for line in proc.stdout.splitlines())


def write(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / "meminfo").write_text("MemTotal:       33554432 kB\n", encoding="utf-8")
    if not (root / "proc_cgroup").exists():
        (root / "proc_cgroup").write_text("0::/\n", encoding="utf-8")  # a private cgroup namespace: the container's group is the mount's root
    return root


def reference(root: Path, overrides: Overrides = Overrides(), env: dict[str, str] | None = None) -> b.Budget:
    return derive(probe(root, env or {}, root / "meminfo", root / "proc_cgroup"), overrides)


def test_the_wrapper_is_executable_and_posix_clean() -> None:
    assert os.access(WRAPPER, os.X_OK)
    assert subprocess.run(["/bin/sh", "-n", str(WRAPPER)], check=False).returncode == 0


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.integers(min_value=256, max_value=512 * 1024), st.integers(min_value=0, max_value=MIB - 1))
def test_same_budget_as_the_typed_module_for_any_limit(tmp_path_factory: pytest.TempPathFactory, limit: int, slack: int) -> None:
    root = write(tmp_path_factory.mktemp("cg"), {"memory.max": str(limit * MIB + slack)})
    proc = run_wrapper(root)
    try:
        want = reference(root)
    except BudgetError as err:
        assert proc.returncode == 1 and str(b.smallest_limit()) in proc.stderr and "too small" in str(err)
        return
    got = settings_of(proc)
    assert proc.returncode == 0, proc.stderr
    assert (int(got["limit"]), int(got["reserve"]), int(got["direct"]), int(got["heap_initial"]), int(got["heap_max"]), int(got["page_cache"]), int(got["tx_pool"])) == (
        want.limit, want.reserve, want.direct, want.heap_initial, want.heap_max, want.page_cache, want.tx_pool)
    assert got["l_min"] == str(b.smallest_limit())


OVERRIDE_CASES = [
    ({"NEO4J_server_memory_heap_max__size": "1800M"}, Overrides(heap_max=1800)),
    ({"NEO4J_dbms_memory_heap_max__size": "1750m"}, Overrides(heap_max=1750)),
    ({"NEO4J_server_memory_pagecache_size": "300m"}, Overrides(page_cache=300)),
    ({"NEO4J_server_memory_heap_max__size": "1800m", "NEO4J_server_memory_pagecache_size": "200m"}, Overrides(heap_max=1800, page_cache=200)),
    ({"NEO4J_server_memory_heap_initial__size": "512m"}, Overrides(heap_initial=512)),
    ({"NEO4J_server_jvm_additional": "-XX:MaxDirectMemorySize=256m"}, Overrides(direct=256)),
    ({"NEO4J_server_jvm_additional": "-XX:MaxDirectMemorySize=128m"}, Overrides(direct=128)),
    ({"NEO4J_server_memory_heap_max__size": ""}, Overrides()),
]


@pytest.mark.parametrize(("env", "overrides"), OVERRIDE_CASES)
@pytest.mark.parametrize("limit", [6144, 6144, 8192])
def test_overrides_match_the_typed_module(tmp_path: Path, env: dict[str, str], overrides: Overrides, limit: int) -> None:
    root = write(tmp_path, {"memory.max": str(limit * MIB)})
    proc = run_wrapper(root, env)
    want = reference(root, overrides)
    got = settings_of(proc)
    assert proc.returncode == 0, proc.stderr
    assert (int(got["heap_initial"]), int(got["heap_max"]), int(got["page_cache"]), int(got["direct"])) == (want.heap_initial, want.heap_max, want.page_cache, want.direct)


def test_an_operator_java_option_is_kept_and_the_derived_one_added(tmp_path: Path) -> None:
    got = settings_of(run_wrapper(write(tmp_path, {"memory.max": str(6144 * MIB)}), {"NEO4J_server_jvm_additional": "-Dfoo=bar"}))
    assert got["jvm_flags"] == "-XX:MaxDirectMemorySize=307m -XX:+ExitOnOutOfMemoryError " + " ".join(b.jvm_flags(8))


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"NEO4J_server_memory_heap_max__size": "5900m"}, "page cache would be"),
        ({"NEO4J_server_memory_heap_max__size": "lots"}, "cannot read the memory size"),
        ({"NEO4J_server_memory_heap_initial__size": "4g"}, "initial heap"),
    ],
)
def test_bad_overrides_stop_the_container_with_the_reason(tmp_path: Path, env: dict[str, str], message: str) -> None:
    proc = run_wrapper(write(tmp_path, {"memory.max": str(6144 * MIB)}), env)
    assert proc.returncode == 1 and message in proc.stderr and not proc.stdout


# Every probe case the typed module has.
def test_v1_limit_and_hierarchical_limit(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory/memory.limit_in_bytes": "9223372036854771712", "memory/memory.stat": f"cache 0\nhierarchical_memory_limit {6144 * MIB}\n"})
    assert settings_of(run_wrapper(root))["limit"] == "6144" == str(reference(root).limit)
    root2 = write(tmp_path / "b", {"memory/memory.limit_in_bytes": str(6144 * MIB)})
    assert settings_of(run_wrapper(root2))["limit"] == "6144"


def test_unlimited_uses_a_share_of_the_host_and_says_so(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": "max"})
    proc = run_wrapper(root)
    assert settings_of(proc)["limit"] == "8192" == str(reference(root).limit)  # 25% of 32 GiB
    assert "using 25% of the host" in proc.stderr
    assert settings_of(run_wrapper(root, {"NEO4J_MEMORY_SHARE": "0.5"}))["limit"] == "16384"
    bad = run_wrapper(root, {"NEO4J_MEMORY_SHARE": "2"})
    assert bad.returncode == 1 and "NEO4J_MEMORY_SHARE" in bad.stderr


def test_unlimited_on_kubernetes_refuses_to_start(tmp_path: Path) -> None:
    proc = run_wrapper(write(tmp_path, {"memory.max": "max"}), {"KUBERNETES_SERVICE_HOST": "10.0.0.1"})
    assert proc.returncode == 1 and "no memory limit" in proc.stderr and not proc.stdout


def test_a_limit_on_kubernetes_is_used(tmp_path: Path) -> None:
    got = settings_of(run_wrapper(write(tmp_path, {"memory.max": str(6144 * MIB)}), {"KUBERNETES_SERVICE_HOST": "10.0.0.1"}))
    assert got["limit"] == "6144"


def test_without_the_dry_run_the_stock_entrypoint_gets_the_settings(tmp_path: Path) -> None:
    fake = tmp_path / "startup"
    fake.mkdir()
    # A copy of the wrapper that execs a stand-in for /startup/docker-entrypoint.sh and shows what it receives.
    stub = fake / "docker-entrypoint.sh"
    stub.write_text("#!/bin/sh\nenv | grep -E '^(NEO4J_|JAVA_OPTS)' | sort\necho \"jvm=$NEO4J_server_jvm_additional\"\necho \"args=$*\"\n", encoding="utf-8")
    stub.chmod(0o755)
    copy = tmp_path / "memory-entrypoint.sh"
    copy.write_text(WRAPPER.read_text(encoding="utf-8").replace("/startup/docker-entrypoint.sh", str(stub)), encoding="utf-8")
    root = write(tmp_path / "cg", {"memory.max": str(6144 * MIB)})
    # PIPESHUB_NPROC pins the CPU count: the native reserve (and so the page cache below) is 20 MiB smaller on four CPUs than on eight.
    env = {"PATH": os.environ["PATH"], "PIPESHUB_CGROUP_ROOT": str(root), "PIPESHUB_PROC_CGROUP": str(root / "proc_cgroup"), "PIPESHUB_NPROC": "8", "NEO4J_dbms_memory_heap_max__size": "1750m", "NEO4J_AUTH": "neo4j/x"}
    out = subprocess.run(["/bin/sh", str(copy), "neo4j"], env=env, capture_output=True, text=True, check=True).stdout
    assert "NEO4J_server_memory_heap_max__size=1750m" in out
    assert "NEO4J_dbms_memory_heap_max__size" not in out  # the Neo4j 4 name never reaches the image next to the 5 name
    assert "NEO4J_server_memory_pagecache_size=2542m" in out  # 6144 - R - D - 1750 (the operator's heap stays)
    assert "NEO4J_dbms_memory_transaction_total_max=525m" in out
    assert "JAVA_OPTS" not in out.replace("jvm=", "")  # JAVA_OPTS would replace Neo4j's own JVM options, heap included
    assert "NEO4J_server_jvm_additional=-XX:MaxDirectMemorySize=307m" in out and "server.jvm.additional=-XX:+ExitOnOutOfMemoryError" in out
    assert "NEO4J_AUTH=neo4j/x" in out and "args=neo4j" in out


# ---- the same container seen through a host cgroup namespace, an operator's transaction settings, and absurd inputs ----------
def overrides_from(env: dict[str, str]) -> Overrides:
    """What the wrapper reads from the environment, for the typed reference."""
    def size(*names: str, allow_zero: bool = False) -> int | None:
        for name in names:
            if env.get(name):
                return b.parse_size_mib(env[name], allow_zero=allow_zero)
        return None

    direct = code = meta = par = conc = comp = None
    tiered = True
    for word in env.get("NEO4J_server_jvm_additional", "").split():
        token = word.removeprefix("server.jvm.additional=")
        value = token.split("=", 1)[1] if "=" in token else ""
        if token.startswith("-XX:MaxDirectMemorySize="):
            direct = b.parse_jvm_size_mib(value)
        elif token.startswith("-XX:ReservedCodeCacheSize="):
            code = b.parse_jvm_size_mib(value)
        elif token.startswith("-XX:MaxMetaspaceSize="):
            meta = b.parse_jvm_size_mib(value)
        elif token.startswith("-XX:ParallelGCThreads="):
            par = int(value)
        elif token.startswith("-XX:ConcGCThreads="):
            conc = int(value)
        elif token == "-XX:-TieredCompilation":
            tiered = False
        elif token.startswith("-XX:CICompilerCount="):
            comp = int(value)
    return Overrides(
        gc_threads=par, conc_gc_threads=conc, compiler_threads=comp, tiered_compilation=tiered, code_cache=code, metaspace=meta,
        heap_initial=size("NEO4J_server_memory_heap_initial__size", "NEO4J_dbms_memory_heap_initial__size"),
        heap_max=size("NEO4J_server_memory_heap_max__size", "NEO4J_dbms_memory_heap_max__size"),
        page_cache=size("NEO4J_server_memory_pagecache_size", "NEO4J_dbms_memory_pagecache_size"),
        direct=direct,
        tx_pool=size("NEO4J_dbms_memory_transaction_total_max", allow_zero=True),
        tx_cap=size("NEO4J_db_memory_transaction_max", allow_zero=True),
    )


def assert_same(root: Path, env: dict[str, str], note: str) -> None:
    """The wrapper and the typed reference either both refuse or both derive the same sizes."""
    proc = run_wrapper(root, env)
    try:
        memory = probe(root, env, root / "meminfo", root / "proc_cgroup")
        # The host share is read only for a container with no limit outside Kubernetes: a finite limit ignores a bad share.
        uses_share = memory.determined and memory.limit_bytes is None and not memory.kubernetes
        share = b.parse_share_percent(env["NEO4J_MEMORY_SHARE"]) if uses_share and env.get("NEO4J_MEMORY_SHARE") else b.DEFAULT_MEMORY_SHARE_PERCENT
        want = derive(memory, overrides_from(env), share_percent=share)
    except BudgetError:
        assert proc.returncode == 1 and not proc.stdout, f"{note}: the wrapper accepted what the reference refuses: {proc.stdout!r}"
        return
    assert proc.returncode == 0, f"{note}: the wrapper refused what the reference derives: {proc.stderr!r}"
    got = settings_of(proc)
    assert (int(got["limit"]), int(got["reserve"]), int(got["direct"]), int(got["heap_initial"]), int(got["heap_max"]), int(got["page_cache"]),
            int(got["tx_pool"]), int(got["tx_cap"])) == (want.limit, want.reserve, want.direct, want.heap_initial, want.heap_max,
                                                            want.page_cache, want.tx_pool, want.tx_cap), note


def test_a_host_cgroup_namespace_gives_the_same_limit_as_a_private_one(tmp_path: Path) -> None:
    host = write(tmp_path / "h", {"cgroup.controllers": "memory\n", "system.slice/docker-x.scope/memory.max": str(6144 * MIB), "proc_cgroup": "0::/system.slice/docker-x.scope\n"})
    private = write(tmp_path / "p", {"memory.max": str(6144 * MIB)})
    assert settings_of(run_wrapper(host)) == settings_of(run_wrapper(private))
    assert settings_of(run_wrapper(host))["limit"] == "6144"


def test_a_host_cgroup_namespace_with_an_unreadable_group_refuses_unless_both_sizes_are_given(tmp_path: Path) -> None:
    root = write(tmp_path, {"cgroup.controllers": "memory\n", "proc_cgroup": "0::/system.slice/docker-x.scope\n"})
    proc = run_wrapper(root)
    assert proc.returncode == 1 and "cannot tell this container's memory limit" in proc.stderr and not proc.stdout
    sized = {"NEO4J_server_memory_heap_max__size": "1750m", "NEO4J_server_memory_pagecache_size": "1g"}
    assert run_wrapper(root, sized).returncode == 0
    assert_same(root, sized, "both sizes, limit unknown")
    assert_same(root, {}, "limit unknown")


def test_the_operators_transaction_pool_and_cap_are_kept_and_the_default_cap_is_derived(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    default = settings_of(run_wrapper(root))
    assert int(default["tx_cap"]) == int(default["tx_pool"]) // b.TX_CAP_DIVISOR
    kept = settings_of(run_wrapper(root, {"NEO4J_dbms_memory_transaction_total_max": "300m"}))
    assert kept["tx_pool"] == "300" and kept["tx_cap"] == str(300 // b.TX_CAP_DIVISOR)
    both = settings_of(run_wrapper(root, {"NEO4J_dbms_memory_transaction_total_max": "300m", "NEO4J_db_memory_transaction_max": "50m"}))
    assert (both["tx_pool"], both["tx_cap"]) == ("300", "50")


ABSURD_SIZES = ["18014398509481985g", "99999999999999999999", "9223372036854775807", "1000000000000t", "2GiB", "2gb", "1536MiB", "2GB", "1e3", "0.5g",
                "-1g", "", " 2g", "2g ", "2 g", "0", "1", "1023", "1k", "2t", "010g", "2gi", "2kk", "3e9", "0x10", "٣g", "2G\n"]
ABSURD_SHARES = ["0.25", "1", "0", "0.5abc", "inf", "nan", "1.5", ".5", "0.015", "1e-1", "-0.2", "", " 0.5", "0.", "1.0", "01"]
ABSURD_LIMITS = [str(6144 * MIB), "max", str(2**62), str(2**62 - 1), str(2**63), "9223372036854771712", "99999999999999999999999", "garbage", "-1", "", "0", str(10**30)]


@pytest.mark.parametrize("limit", ABSURD_LIMITS)
def test_absurd_cgroup_limits_agree(tmp_path: Path, limit: str) -> None:
    assert_same(write(tmp_path, {"memory.max": limit}), {}, f"memory.max={limit!r}")
    assert_same(write(tmp_path / "v1", {"memory/memory.limit_in_bytes": limit, "memory/memory.stat": f"hierarchical_memory_limit {limit}\n"}), {}, f"v1 {limit!r}")


@pytest.mark.parametrize("size", ABSURD_SIZES)
@pytest.mark.parametrize("name", ["NEO4J_server_memory_heap_max__size", "NEO4J_server_memory_pagecache_size", "NEO4J_server_memory_heap_initial__size",
                                  "NEO4J_dbms_memory_transaction_total_max", "NEO4J_db_memory_transaction_max"])
def test_absurd_sizes_agree(tmp_path: Path, name: str, size: str) -> None:
    assert_same(write(tmp_path, {"memory.max": str(8192 * MIB)}), {name: size}, f"{name}={size!r}")


@pytest.mark.parametrize("size", ["18014398509481985g", "1234567890123m", "1.1234567g", "2.0000001GiB"])
def test_a_grep_that_ignores_repetition_bounds_still_refuses_a_size_too_long(tmp_path: Path, size: str) -> None:
    """BSD grep (macOS) ignores the {1,12} and {1,6} bounds of SIZE_PATTERN inside its optional unit group; 2^54+1 g then wraps to
    1024 MiB. A stand-in grep that drops every bound makes Linux behave the same, so this fails on any host when the wrapper relies
    on the pattern alone."""
    import shutil

    real = shutil.which("grep")
    assert real
    lax = tmp_path / "bin"
    lax.mkdir()
    (lax / "grep").write_text(
        f'#!/bin/sh\nif [ "$1" = -E ]; then p=$(printf %s "$2" | sed "s/{{[0-9,]*}}/+/g"); shift 2; exec {real} -E "$p" "$@"; fi\nexec {real} "$@"\n',
        encoding="utf-8")
    (lax / "grep").chmod(0o755)
    root = write(tmp_path / "cg", {"memory.max": str(8192 * MIB)})
    path = f"{lax}:{os.environ['PATH']}"
    assert run_wrapper(root, {"PATH": path, "NEO4J_server_memory_heap_max__size": "2g"}).returncode == 0
    proc = run_wrapper(root, {"PATH": path, "NEO4J_server_memory_heap_max__size": size})
    assert proc.returncode == 1 and "cannot read the memory size" in proc.stderr and not proc.stdout, proc.stdout


@pytest.mark.parametrize("share", ABSURD_SHARES)
def test_absurd_shares_agree(tmp_path: Path, share: str) -> None:
    assert_same(write(tmp_path, {"memory.max": "max"}), {"NEO4J_MEMORY_SHARE": share}, f"share {share!r}")


def test_a_seeded_fuzz_of_everything_at_once_agrees(tmp_path: Path) -> None:
    import random

    rnd = random.Random(20261127)
    sizes = ["512m", "1g", "2g", "2GiB", "768M", "1536m", "3g", "4096", "64m", "100k", *ABSURD_SIZES]
    names = ["NEO4J_server_memory_heap_max__size", "NEO4J_dbms_memory_heap_max__size", "NEO4J_server_memory_pagecache_size",
             "NEO4J_server_memory_heap_initial__size", "NEO4J_dbms_memory_transaction_total_max", "NEO4J_db_memory_transaction_max"]
    for i in range(250):
        root = tmp_path / f"c{i}"
        files = {"memory.max": rnd.choice([str(rnd.choice([1024, 2048, 6144, 6144, 8192, 65536]) * MIB), *ABSURD_LIMITS])}
        env = {name: rnd.choice(sizes) for name in rnd.sample(names, rnd.randint(0, 3))}
        if rnd.random() < 0.3:
            env["NEO4J_server_jvm_additional"] = f"-XX:MaxDirectMemorySize={rnd.choice(sizes)} -Dx=y"
        if rnd.random() < 0.3:
            env["NEO4J_MEMORY_SHARE"] = rnd.choice(ABSURD_SHARES)
        if rnd.random() < 0.2:
            env["KUBERNETES_SERVICE_HOST"] = "10.0.0.1"
        assert_same(write(root, files), env, f"case {i}: {files} {env}")


def test_a_group_that_does_not_resolve_fails_closed_in_both(tmp_path: Path) -> None:
    root = write(tmp_path, {"cgroup.controllers": "memory\n", "system.slice/memory.max": "max", "proc_cgroup": "0::/system.slice/nope.scope\n"})
    proc = run_wrapper(root)
    assert proc.returncode == 1 and "cannot tell this container's memory limit" in proc.stderr and "25% of the host" not in proc.stderr
    assert_same(root, {}, "unresolved leaf")


def test_the_smaller_of_two_finite_limits_wins_in_the_wrapper_too(tmp_path: Path) -> None:
    """Unequal limits, both finite and above the smallest size: v2 host namespace leaf 6g / parent 5g, and v1 either way round."""
    host = write(tmp_path / "h", {"cgroup.controllers": "memory\n", "a/b/memory.max": str(6000 * MIB), "a/memory.max": str(5000 * MIB), "proc_cgroup": "0::/a/b\n"})
    assert settings_of(run_wrapper(host))["limit"] == "5000"
    assert_same(host, {}, "v2 host chain")
    for limit, hier, want in ((6000, 5000, "5000"), (5000, 6000, "5000")):
        v1 = write(tmp_path / f"v1-{limit}", {"memory/memory.limit_in_bytes": str(limit * MIB), "memory/memory.stat": f"hierarchical_memory_limit {hier * MIB}\n"})
        assert settings_of(run_wrapper(v1))["limit"] == want
        assert_same(v1, {}, f"v1 {limit}/{hier}")


def test_cgroup_v1_with_the_hosts_hierarchy_visible_reads_the_containers_own_group(tmp_path: Path) -> None:
    """The mount root is the host's (no limit); the container is /docker/abc below it. Sizing from the host would be wrong."""
    root = write(tmp_path, {"memory/memory.limit_in_bytes": str(2**63 - 4096), "memory/docker/abc/memory.limit_in_bytes": str(5000 * MIB),
                            "proc_cgroup": "12:memory:/docker/abc\n3:cpu:/docker/abc\n"})
    assert settings_of(run_wrapper(root))["limit"] == "5000"
    assert_same(root, {}, "v1 host hierarchy")


def test_java_opts_is_refused_because_it_replaces_neo4js_own_jvm_options(tmp_path: Path) -> None:
    """JAVA_OPTS makes Neo4j's bootloader drop -Xms, -Xmx and the server.jvm.additional defaults: the derived heap never reaches the JVM."""
    proc = run_wrapper(write(tmp_path, {"memory.max": str(6144 * MIB)}), {"JAVA_OPTS": "-Dfoo=bar"})
    assert proc.returncode == 1 and "JAVA_OPTS" in proc.stderr and "NEO4J_server_jvm_additional" in proc.stderr and not proc.stdout


def test_an_operators_jvm_flags_come_first_and_ours_are_added_one_setting_each(tmp_path: Path) -> None:
    got = settings_of(run_wrapper(write(tmp_path, {"memory.max": str(6144 * MIB)}), {"NEO4J_server_jvm_additional": "-XX:+ExitOnOutOfMemoryError"}))
    assert got["jvm_flags"] == "-XX:MaxDirectMemorySize=307m " + " ".join(b.jvm_flags(8))  # theirs already has the exit flag: not added twice


def cpu_root(tmp_path: Path, cpu_max: str | None, memory: int = 8192) -> Path:
    files = {"memory.max": str(memory * MIB)}
    if cpu_max is not None:
        files["cpu.max"] = cpu_max + "\n"
    return write(tmp_path, files)


@pytest.mark.parametrize("nproc", [1, 2, 4, 8, 16, 32, 96, 128])
@pytest.mark.parametrize("cpu_max", [None, "max 100000", "50000 100000", "100000 100000", "250000 100000", "300000 100000", "1600000 100000", "12800000 100000"])
def test_the_native_reserve_follows_the_cpus_the_container_may_use(tmp_path: Path, nproc: int, cpu_max: str | None) -> None:
    """wrapper and typed module agree on the CPU count (quota rounded up, at most nproc) and on every size and flag it changes."""
    root = cpu_root(tmp_path, cpu_max)
    got = settings_of(run_wrapper(root, {"PIPESHUB_NPROC": str(nproc)}))
    quota = None if cpu_max is None or cpu_max.startswith("max") else -(-int(cpu_max.split()[0]) // 100000)


    cpus = probe_cpus(root, root / "proc_cgroup", nproc)
    assert cpus == max(1, min(nproc, quota or nproc))
    want = derive(probe(root, {}, root / "meminfo", root / "proc_cgroup"), cpus=cpus)
    assert int(got["cpus"]) == cpus
    assert (int(got["reserve"]), int(got["heap_max"]), int(got["page_cache"])) == (want.reserve, want.heap_max, want.page_cache)
    assert got["jvm_flags"].split()[2:] == list(b.jvm_flags(cpus))
    assert got["l_min"] == str(b.smallest_limit(cpus))


def test_beyond_eight_cpus_nothing_more_is_reserved() -> None:
    """The thread caps are what make the reserve a sum of maxima: 8, 32, 96 and 128 CPUs cost the same."""
    assert len({b.native_memory(4096, c) for c in (8, 32, 96, 128, 4096)}) == 1
    assert b.native_memory(4096, 1) < b.native_memory(4096, 8)
    assert b.smallest_limit(1) < b.smallest_limit(8) == b.smallest_limit(128)


def test_every_native_term_is_held_by_a_jvm_flag() -> None:
    flags = " ".join(b.jvm_flags(128))
    for term in ("ReservedCodeCacheSize=192m", "MaxMetaspaceSize=256m", "ParallelGCThreads=8", "ConcGCThreads=2", "CICompilerCount=4"):
        assert term in flags
    assert (b.CODE_CACHE, b.METASPACE) == (192, 256)


def test_cpu_quota_in_the_hosts_namespace_takes_the_smallest_of_the_chain(tmp_path: Path) -> None:
    root = write(tmp_path, {"cgroup.controllers": "cpu memory\n", "a/memory.max": str(8192 * MIB) + "\n", "a/cpu.max": "400000 100000\n",
                            "a/b/memory.max": str(8192 * MIB) + "\n", "a/b/cpu.max": "200000 100000\n", "proc_cgroup": "0::/a/b\n"})


    assert probe_cpus(root, root / "proc_cgroup", 64) == 2
    assert settings_of(run_wrapper(root, {"PIPESHUB_NPROC": "64"}))["cpus"] == "2"


def test_cpu_quota_v1(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory/memory.limit_in_bytes": str(8192 * MIB) + "\n", "cpu/cpu.cfs_quota_us": "300000\n", "cpu/cpu.cfs_period_us": "100000\n"})


    assert probe_cpus(root, root / "proc_cgroup", 64) == 3
    assert settings_of(run_wrapper(root, {"PIPESHUB_NPROC": "64"}))["cpus"] == "3"


@pytest.mark.parametrize("value", ["-Xmx64g", "-Dfoo=bar -Xms1g", "server.jvm.additional=-Xmx2g", "-XX:+Foo\n-Xmx1g"])
def test_a_heap_flag_in_the_additional_jvm_options_is_refused_because_neo4j_overrides_it(tmp_path: Path, value: str) -> None:
    """Neo4j appends its own -Xmx/-Xms last, so the operator's would be ignored without a word."""
    proc = run_wrapper(write(tmp_path, {"memory.max": str(6144 * MIB)}), {"NEO4J_server_jvm_additional": value})
    assert proc.returncode == 1 and "NEO4J_server_memory_heap_max__size" in proc.stderr and not proc.stdout


def test_a_glob_in_the_additional_jvm_options_is_not_expanded(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    (tmp_path / "-XX:MaxDirectMemorySize=64m").write_text("x")  # what an expanded glob would pick up
    proc = subprocess.run(["/bin/sh", str(WRAPPER)], cwd=tmp_path, capture_output=True, text=True, check=False, env={
        "PATH": os.environ["PATH"], "PIPESHUB_NEO4J_MEMORY_DRY_RUN": "1", "PIPESHUB_CGROUP_ROOT": str(root), "PIPESHUB_MEMINFO": str(root / "meminfo"),
        "PIPESHUB_PROC_CGROUP": str(root / "proc_cgroup"), "PIPESHUB_NPROC": "8", "NEO4J_server_jvm_additional": "-XX:MaxDirect*"})
    assert proc.returncode == 0 and settings_of(proc)["direct"] == "307"  # derived (5 % of 6144), not the 64 of a file the glob matched


OPERATOR_FLAGS = [
    "-XX:ParallelGCThreads=16", "-XX:ParallelGCThreads=2", "-XX:ConcGCThreads=6", "-XX:CICompilerCount=12",
    "-XX:ReservedCodeCacheSize=480m", "-XX:ReservedCodeCacheSize=96m", "-XX:MaxMetaspaceSize=512m",
    "-XX:ParallelGCThreads=16 -XX:ReservedCodeCacheSize=480m -XX:MaxMetaspaceSize=512m",
]


@pytest.mark.parametrize("flags", OPERATOR_FLAGS)
@pytest.mark.parametrize("limit", [6000, 8192])
def test_an_operators_own_cap_is_kept_and_the_reserve_is_computed_from_it(tmp_path: Path, flags: str, limit: int) -> None:
    """the wrapper used to skip its own flag when the operator set one and still budget its own (smaller) maximum."""
    root = write(tmp_path, {"memory.max": str(limit * MIB)})
    env = {"NEO4J_server_jvm_additional": flags}
    proc = run_wrapper(root, env)
    want = derive(probe(root, env, root / "meminfo", root / "proc_cgroup"), overrides_from(env))
    got = settings_of(proc)
    assert proc.returncode == 0, proc.stderr
    assert (int(got["reserve"]), int(got["heap_max"]), int(got["page_cache"])) == (want.reserve, want.heap_max, want.page_cache)
    for token in flags.split():
        assert token.split("=")[0] not in got["jvm_flags"]  # kept as theirs, not added a second time
    assert got["l_min"] == str(b.smallest_limit(8, overrides_from(env)))


def test_a_bigger_operator_cap_raises_the_reserve() -> None:
    assert derive(ContainerMemory(8192 * MIB_BYTES, "t"), Overrides(code_cache=480)).reserve > derive(ContainerMemory(8192 * MIB_BYTES, "t")).reserve


MIB_BYTES = 1024 * 1024


@pytest.mark.parametrize("value", ["-XX:MaxHeapSize=2g", "-XX:InitialHeapSize=1g", "-XX:MaxRAMPercentage=50", "-XX:ParallelGCThreads=0", "-XX:ParallelGCThreads=lots", "-XX:CICompilerCount=-1"])
def test_flags_that_cannot_work_are_refused(tmp_path: Path, value: str) -> None:
    proc = run_wrapper(write(tmp_path, {"memory.max": str(6200 * MIB)}), {"NEO4J_server_jvm_additional": value})
    assert proc.returncode == 1 and not proc.stdout, value


def test_a_heap_flag_after_a_newline_is_refused_not_missed(tmp_path: Path) -> None:
    proc = run_wrapper(write(tmp_path, {"memory.max": str(6200 * MIB)}), {"NEO4J_server_jvm_additional": "-Dx=y\nserver.jvm.additional=-Xmx1g"})
    assert proc.returncode == 1 and "-Xmx" in proc.stderr


# ---- sizes Neo4j accepts that the wrapper used to refuse: decimals, zero as "no limit", and pins below the derived minimum ---------
@pytest.mark.parametrize("limit", [3072, 4096, 8192])
@pytest.mark.parametrize(
    "env",
    [
        {"NEO4J_server_memory_heap_max__size": "1.5g", "NEO4J_server_memory_pagecache_size": "0.5g"},
        {"NEO4J_server_memory_heap_max__size": "1.25GiB", "NEO4J_server_memory_pagecache_size": "512m"},
        {"NEO4J_server_memory_heap_max__size": "1g", "NEO4J_server_memory_pagecache_size": "512m"},
        {"NEO4J_server_memory_heap_max__size": "1.999999g", "NEO4J_server_memory_heap_initial__size": "1.5g"},
        {"NEO4J_dbms_memory_transaction_total_max": "0"},
        {"NEO4J_dbms_memory_transaction_total_max": "0B", "NEO4J_db_memory_transaction_max": "0"},
        {"NEO4J_db_memory_transaction_max": "0.0g"},
        {"NEO4J_dbms_memory_transaction_total_max": "1.5g"},
        {"NEO4J_server_memory_heap_max__size": "0"},  # a heap of zero is not a size
        {"NEO4J_server_memory_pagecache_size": "0.5"},
        {"NEO4J_server_memory_heap_max__size": "1.1234567g"},
        {"NEO4J_server_memory_heap_max__size": ".5g"},
    ],
)
def test_decimal_sizes_zero_and_small_pins_agree_with_the_reference(tmp_path: Path, limit: int, env: dict[str, str]) -> None:
    root = write(tmp_path, {"memory.max": str(limit * MIB)})
    assert_same(root, env, f"{limit} MiB {env}")


def test_a_small_machine_that_set_both_sizes_starts_with_a_warning(tmp_path: Path) -> None:
    """The old guidance lowered NEO4J_MEMORY_LIMIT and pinned the heap and page cache; the wrapper refused it as too small."""
    root = write(tmp_path, {"memory.max": str(3072 * MIB)})
    proc = run_wrapper(root, {"NEO4J_server_memory_heap_max__size": "1G", "NEO4J_server_memory_pagecache_size": "512m"})
    assert proc.returncode == 0, proc.stderr
    got = settings_of(proc)
    assert (got["heap_max"], got["page_cache"]) == ("1024", "512")
    assert "WARNING" in proc.stderr and "below" in proc.stderr
    refused = run_wrapper(root)  # nothing pinned: the container is too small and says so
    assert refused.returncode == 1 and "too small" in refused.stderr


def test_zero_transaction_memory_is_no_limit_and_a_heap_of_zero_is_refused(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    got = settings_of(run_wrapper(root, {"NEO4J_dbms_memory_transaction_total_max": "0"}))
    assert (got["tx_pool"], got["tx_cap"]) == ("0", "0")
    assert run_wrapper(root, {"NEO4J_server_memory_heap_max__size": "0"}).returncode == 1


@pytest.mark.parametrize("pin", ["-XX:ReservedCodeCacheSize=1000t", "-XX:MaxMetaspaceSize=999999999999t", "-XX:ReservedCodeCacheSize=2000000g"])
def test_an_impossible_native_memory_pin_is_refused_at_once(tmp_path: Path, pin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The search for the smallest limit started at the heap floor and walked every candidate up to the pin (a billion for 1000t)."""
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    proc = subprocess.run(["/bin/sh", str(WRAPPER)], env={"PATH": os.environ["PATH"], "PIPESHUB_NEO4J_MEMORY_DRY_RUN": "1", "PIPESHUB_CGROUP_ROOT": str(root),
                          "PIPESHUB_PROC_CGROUP": str(root / "proc_cgroup"), "PIPESHUB_NPROC": "8", "NEO4J_server_jvm_additional": pin},
                          capture_output=True, text=True, check=False, timeout=60)  # a hang guard: the search used to run for minutes
    assert proc.returncode == 1 and not proc.stdout
    calls = 0
    original = b._derive_default

    def counting(*args: object, **kwargs: object) -> tuple[int, int, int, int]:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(b, "_derive_default", counting)
    with pytest.raises(BudgetError):
        derive(probe(root, {}, root / "meminfo", root / "proc_cgroup"), overrides_from({"NEO4J_server_jvm_additional": pin}))
    assert calls < 1000, calls  # the search starts near the answer; it used to count every candidate up to the pin


def test_the_smallest_limit_search_still_finds_the_exact_minimum_at_every_cpu_count() -> None:
    """The lower bound the search starts at must never exceed the answer: compare with a plain walk from the heap floor."""
    for cpus in (1, 2, 4, 8, 16, 64):
        for overrides in (Overrides(), Overrides(code_cache=64), Overrides(metaspace=1024, gc_threads=2), Overrides(code_cache=4096, compiler_threads=1)):
            limit = b.HEAP_FLOOR
            while b._derive_default(limit, cpus, overrides)[0] < b.HEAP_FLOOR:
                limit += 1
            assert b.smallest_limit(cpus, overrides) == limit, (cpus, overrides)


@pytest.mark.parametrize(
    ("limit", "env", "starts"),
    [
        (3072, {"NEO4J_server_memory_pagecache_size": "512m"}, True),  # heap 1323 MiB: the pin, not the default split, decides
        (3900, {"NEO4J_server_jvm_additional": "-XX:MaxDirectMemorySize=64m"}, True),
        (3072, {"NEO4J_server_memory_pagecache_size": "2000m"}, False),  # leaves too little heap: still refused
        (3072, {}, False),  # nothing pinned and below the minimum: refused
    ],
)
def test_a_pin_that_changes_the_split_is_judged_by_the_split(tmp_path: Path, limit: int, env: dict[str, str], starts: bool) -> None:
    root = write(tmp_path, {"memory.max": str(limit * MIB)})
    assert_same(root, env, f"{limit} {env}")
    assert (run_wrapper(root, env).returncode == 0) is starts


def test_only_a_one_turns_the_dry_run_on(tmp_path: Path) -> None:
    """Any other value (0, false, empty) must not make the container exit before starting Neo4j."""
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    assert run_wrapper(root, {"PIPESHUB_NEO4J_MEMORY_DRY_RUN": "1"}).stdout
    stub = tmp_path / "stock-entrypoint.sh"
    stub.write_text("#!/bin/sh\necho STOCK_ENTRYPOINT_RAN\n", encoding="utf-8")
    stub.chmod(0o755)
    copy = tmp_path / "memory-entrypoint.sh"
    copy.write_text(WRAPPER.read_text(encoding="utf-8").replace("/startup/docker-entrypoint.sh", str(stub)), encoding="utf-8")
    for off in ("0", "false", ""):
        env = {"PATH": os.environ["PATH"], "PIPESHUB_CGROUP_ROOT": str(root), "PIPESHUB_MEMINFO": str(root / "meminfo"), "PIPESHUB_PROC_CGROUP": str(root / "proc_cgroup"),
               "PIPESHUB_NPROC": "8", "PIPESHUB_NEO4J_MEMORY_DRY_RUN": off}
        proc = subprocess.run(["/bin/sh", str(copy), "neo4j"], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0 and "STOCK_ENTRYPOINT_RAN" in proc.stdout and "heap_max=" not in proc.stdout, (off, proc.stdout, proc.stderr)


def test_a_process_in_a_child_group_is_held_by_the_childs_limit(tmp_path: Path) -> None:
    """The mount root says 8 GiB, /proc/self/cgroup says 0::/app, and app/memory.max says 4 GiB: Linux enforces 4 GiB."""
    root = write(tmp_path, {"memory.max": str(8192 * MIB), "app/memory.max": str(4096 * MIB), "app/inner/memory.max": "max", "proc_cgroup": "0::/app/inner\n"})
    assert settings_of(run_wrapper(root))["limit"] == "4096" == str(reference(root).limit)
    looser = write(tmp_path / "b", {"memory.max": str(4096 * MIB), "app/memory.max": str(8192 * MIB), "proc_cgroup": "0::/app\n"})
    assert settings_of(run_wrapper(looser))["limit"] == "4096" == str(reference(looser).limit)
    at_root = write(tmp_path / "c", {"memory.max": str(6144 * MIB), "proc_cgroup": "0::/\n"})
    assert settings_of(run_wrapper(at_root))["limit"] == "6144" == str(reference(at_root).limit)
    unresolved = write(tmp_path / "d", {"memory.max": str(6144 * MIB), "proc_cgroup": "0::/nowhere\n"})  # does not resolve, and the mount root has a limit of its own: the mount is the container's group, the root's limit applies
    assert settings_of(run_wrapper(unresolved))["limit"] == "6144" == str(reference(unresolved).limit)


@pytest.mark.parametrize("share", ["1.001", "1.5", "2", "1.", "-1", "0", "0.0", "abc"])
def test_a_host_share_above_one_is_refused_before_rounding(tmp_path: Path, share: str) -> None:
    root = write(tmp_path, {"memory.max": "max"})
    proc = run_wrapper(root, {"NEO4J_MEMORY_SHARE": share})
    assert proc.returncode == 1 and "NEO4J_MEMORY_SHARE" in proc.stderr, share
    with pytest.raises(BudgetError):
        b.parse_share_percent(share)
    for fine, percent in (("1", 100), ("1.0", 100), ("0.5", 50), (".25", 25)):
        assert b.parse_share_percent(fine) == percent
        assert run_wrapper(root, {"NEO4J_MEMORY_SHARE": fine}).returncode == 0, fine


def test_a_share_is_ignored_when_the_container_has_a_limit(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    assert_same(root, {"NEO4J_MEMORY_SHARE": "2"}, "finite limit, share 2")
    assert run_wrapper(root, {"NEO4J_MEMORY_SHARE": "2"}).returncode == 0


@pytest.mark.parametrize("pool", ["5m", "9m", "1m"])
def test_a_global_transaction_pool_below_ten_mib_is_refused_but_zero_is_not(tmp_path: Path, pool: str) -> None:
    """Neo4j 5.26 refuses a nonzero dbms.memory.transaction.total.max below 10 MiB at start."""
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    assert_same(root, {"NEO4J_dbms_memory_transaction_total_max": pool}, pool)
    assert run_wrapper(root, {"NEO4J_dbms_memory_transaction_total_max": pool}).returncode == 1
    assert run_wrapper(root, {"NEO4J_dbms_memory_transaction_total_max": "10m"}).returncode == 0
    assert run_wrapper(root, {"NEO4J_dbms_memory_transaction_total_max": "0"}).returncode == 0


@pytest.mark.parametrize(
    "flag",
    ["-XX:MaxDirectMemorySize=1.5g", "-XX:ReservedCodeCacheSize=192.5m", "-XX:MaxMetaspaceSize=0.5g", "-XX:MaxDirectMemorySize=1GiB", "-XX:MaxDirectMemorySize=2gb"],
)
def test_a_jvm_size_is_in_the_jvms_syntax_not_neo4js(tmp_path: Path, flag: str) -> None:
    """The flag is forwarded unchanged and HotSpot reads whole numbers with k, m or g: budgeting 1.5g as 1536 MiB would then stop the JVM."""
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    assert_same(root, {"NEO4J_server_jvm_additional": flag}, flag)
    assert run_wrapper(root, {"NEO4J_server_jvm_additional": flag}).returncode == 1
    assert run_wrapper(root, {"NEO4J_server_jvm_additional": "-XX:MaxDirectMemorySize=256m"}).returncode == 0


@pytest.mark.parametrize(
    ("extra", "starts"),
    [
        ("-Dlabel=-Xmx1g", True),  # a property whose VALUE looks like a heap flag
        ("-Dnote=-XX:MaxDirectMemorySize=2g", True),
        ("-Xmx1g", False),
        ("server.jvm.additional=-Xmx1g", False),
        ("-XX:MaxRAMPercentage=50", False),
    ],
)
def test_jvm_options_are_matched_by_their_start(tmp_path: Path, extra: str, starts: bool) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    proc = run_wrapper(root, {"NEO4J_server_jvm_additional": extra})
    assert (proc.returncode == 0) is starts, proc.stderr
    if starts:
        # the derived direct-memory flag is still added: the property did not set it
        assert "-XX:MaxDirectMemorySize=307m" in settings_of(proc)["jvm_flags"]


def test_a_pinned_page_cache_below_the_floor_warns(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    proc = run_wrapper(root, {"NEO4J_server_memory_pagecache_size": "32m"})
    assert proc.returncode == 0 and "WARNING" in proc.stderr and settings_of(proc)["page_cache"] == "32"
    assert_same(root, {"NEO4J_server_memory_pagecache_size": "32m"}, "pinned small cache")
    assert run_wrapper(root, {"NEO4J_server_memory_heap_max__size": "6000m"}).returncode == 1  # a derived cache below the floor is still refused


def test_a_child_groups_cpu_quota_counts_in_both_cgroup_versions(tmp_path: Path) -> None:
    v2 = write(tmp_path, {"memory.max": str(6144 * MIB), "cpu.max": "max 100000", "app/cpu.max": "200000 100000", "proc_cgroup": "0::/app\n"})
    assert settings_of(run_wrapper(v2, {"PIPESHUB_NPROC": "8"}))["cpus"] == "2" == str(probe_cpus(v2, v2 / "proc_cgroup", 8))
    v1 = write(tmp_path / "v1", {"memory/memory.limit_in_bytes": str(6144 * MIB), "cpu/cpu.cfs_quota_us": "-1", "cpu/cpu.cfs_period_us": "100000",
                                 "cpu/docker/abc/cpu.cfs_quota_us": "200000", "cpu/docker/abc/cpu.cfs_period_us": "100000",
                                 "proc_cgroup": "4:cpu,cpuacct:/docker/abc\n3:memory:/docker/abc\n"})
    assert settings_of(run_wrapper(v1, {"PIPESHUB_NPROC": "8"}))["cpus"] == "2" == str(probe_cpus(v1, v1 / "proc_cgroup", 8))
    root_only = write(tmp_path / "r", {"memory.max": str(6144 * MIB), "cpu.max": "300000 100000", "proc_cgroup": "0::/\n"})
    assert settings_of(run_wrapper(root_only, {"PIPESHUB_NPROC": "8"}))["cpus"] == "3" == str(probe_cpus(root_only, root_only / "proc_cgroup", 8))


def test_the_reference_probe_does_not_trust_an_ancestor_when_the_leaf_limit_is_unreadable(tmp_path: Path) -> None:
    """A leaf memory.max that exists but cannot be read is an unknown limit, whatever the parent says."""
    root = tmp_path / "cg"
    (root / "a" / "b").mkdir(parents=True)
    (root / "cgroup.controllers").write_text("memory\n")
    (root / "a" / "memory.max").write_text("max\n")  # an ancestor that says "no limit"
    (root / "a" / "b" / "memory.max").mkdir()  # the leaf's limit exists but cannot be read
    (root / "proc_cgroup").write_text("0::/a/b\n")
    (root / "meminfo").write_text("MemTotal:       33554432 kB\n")
    assert probe(root, {}, root / "meminfo", root / "proc_cgroup").determined is False


def test_a_group_without_its_own_limit_inherits_its_ancestors(tmp_path: Path) -> None:
    """/app/memory.max is 4 GiB and /app/inner has no memory.max: a process in /app/inner is held by 4 GiB, on a private mount (root 8 GiB)
    and on a host mount alike. A path that does not resolve is still unknown."""
    private = write(tmp_path, {"memory.max": str(8192 * MIB), "app/memory.max": str(4096 * MIB), "app/inner/.keep": "", "proc_cgroup": "0::/app/inner\n"})
    assert settings_of(run_wrapper(private))["limit"] == "4096" == str(reference(private).limit)
    host = tmp_path / "host"
    (host / "app" / "inner").mkdir(parents=True)
    (host / "cgroup.controllers").write_text("memory\n")
    (host / "app" / "memory.max").write_text(str(4096 * MIB))
    (host / "proc_cgroup").write_text("0::/app/inner\n")
    (host / "meminfo").write_text("MemTotal:       33554432 kB\n")
    assert settings_of(run_wrapper(host))["limit"] == "4096" == str(reference(host).limit)
    (host / "proc_cgroup").write_text("0::/nowhere\n")  # does not resolve: unknown, fail closed
    assert run_wrapper(host).returncode == 1
    assert reference_unknown(host)


def reference_unknown(root: Path) -> bool:
    return probe(root, {}, root / "meminfo", root / "proc_cgroup").determined is False


@pytest.mark.parametrize(
    ("limit", "env"),
    [
        (2048, {"NEO4J_server_memory_heap_max__size": "3G", "NEO4J_server_memory_pagecache_size": "512m"}),  # restarted 8 times in 60 s
        (4096, {"NEO4J_server_memory_heap_max__size": "8G", "NEO4J_server_memory_pagecache_size": "1G"}),
        (3072, {"NEO4J_server_memory_heap_max__size": "2800m", "NEO4J_server_memory_pagecache_size": "64m"}),
        (6144, {"NEO4J_server_memory_heap_initial__size": "5g", "NEO4J_server_memory_heap_max__size": "5g", "NEO4J_server_memory_pagecache_size": "64m"}),
    ],
)
def test_a_pinned_heap_the_container_cannot_hold_is_refused_not_warned(tmp_path: Path, limit: int, env: dict[str, str]) -> None:
    """The heap is pre-touched at start. Initial heap + native + direct above the limit means the container is killed as it starts, every time."""
    root = write(tmp_path, {"memory.max": str(limit * MIB)})
    assert_same(root, env, f"{limit} {env}")
    proc = run_wrapper(root, env)
    assert proc.returncode == 1 and "killed as it starts" in proc.stderr and not proc.stdout, proc.stderr


@pytest.mark.parametrize(
    ("limit", "env"),
    [
        (3072, {"NEO4J_server_memory_heap_max__size": "1G", "NEO4J_server_memory_pagecache_size": "512m"}),  # below the floor, but it fits
        (3072, {"NEO4J_server_memory_heap_max__size": "1000m"}),
        (4096, {"NEO4J_server_memory_heap_max__size": "2g", "NEO4J_server_memory_pagecache_size": "1g"}),  # the old default split at its old limit
    ],
)
def test_a_pinned_heap_that_fits_still_starts_and_is_not_blamed_for_the_minimum(tmp_path: Path, limit: int, env: dict[str, str]) -> None:
    root = write(tmp_path, {"memory.max": str(limit * MIB)})
    assert_same(root, env, f"{limit} {env}")
    proc = run_wrapper(root, env)
    assert proc.returncode == 0, proc.stderr
    assert "needs to derive" not in proc.stderr and "the wrapper needs" not in proc.stderr  # no "below the minimum" for a split that is valid


@pytest.mark.parametrize("heap", ["3m", "16m", "33m"])
def test_a_pool_derived_from_a_tiny_heap_is_refused_instead_of_becoming_no_limit(tmp_path: Path, heap: str) -> None:
    """30 % of a pinned heap under 4 MiB is 0, which Neo4j reads as "no limit"; under 34 MiB it is below Neo4j's own 10 MiB minimum."""
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    env = {"NEO4J_server_memory_heap_max__size": heap}
    assert_same(root, env, heap)
    assert run_wrapper(root, env).returncode == 1
    pinned_zero = {**env, "NEO4J_dbms_memory_transaction_total_max": "0"}  # an explicit 0 is the operator's choice
    assert_same(root, pinned_zero, f"{heap} with a pinned 0 pool")


@pytest.mark.parametrize(("text", "percent"), [("0.1449", 14), ("0.145", 15), ("0.155", 16), (".145", 15), ("1", 100), ("0.995", 100)])
def test_a_host_share_rounds_half_up_from_its_digits(tmp_path: Path, text: str, percent: int) -> None:
    """float(0.145) * 100 is 14.499999999999998: the share was rounded down a whole percent (328 MiB on a 32 GiB host)."""
    assert b.parse_share_percent(text) == percent
    root = write(tmp_path, {"memory.max": "max"})
    assert settings_of(run_wrapper(root, {"NEO4J_MEMORY_SHARE": text}))["limit"] == str(32768 * percent // 100)


def test_a_child_limit_file_that_cannot_be_read_is_an_unknown_limit(tmp_path: Path) -> None:
    root = write(tmp_path, {"memory.max": str(8192 * MIB), "proc_cgroup": "0::/app\n"})
    (root / "app").mkdir()
    (root / "app" / "memory.max").mkdir()  # there, and not readable as a file
    assert probe(root, {}, root / "meminfo", root / "proc_cgroup").determined is False
    proc = run_wrapper(root)
    assert proc.returncode == 1 and "cannot tell this container's memory limit" in proc.stderr


def test_the_v2_probe_needs_the_memory_controller(tmp_path: Path) -> None:
    """cgroup2 mounted without the memory controller (it belongs to a v1 hierarchy): the v1 probe must run, not an empty v2 one."""
    root = write(tmp_path, {"cgroup.controllers": "cpu\n", "memory/memory.limit_in_bytes": str(6144 * MIB), "proc_cgroup": "0::/\n"})
    assert settings_of(run_wrapper(root))["limit"] == "6144" == str(reference(root).limit)


@pytest.mark.parametrize(
    ("flags", "starts"),
    [("-XX:CICompilerCount=1", False), ("-XX:CICompilerCount=1 -XX:-TieredCompilation", True), ("-XX:CICompilerCount=2", True)],
)
def test_one_compiler_thread_needs_tiered_compilation_off(tmp_path: Path, flags: str, starts: bool) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    env = {"NEO4J_server_jvm_additional": flags}
    assert_same(root, env, flags)
    assert (run_wrapper(root, env).returncode == 0) is starts


@pytest.mark.parametrize("separator", [" ", "\t", "\n"])
def test_a_flag_the_operator_pinned_is_found_whatever_separates_the_options(tmp_path: Path, separator: str) -> None:
    root = write(tmp_path, {"memory.max": str(6144 * MIB)})
    got = settings_of(run_wrapper(root, {"NEO4J_server_jvm_additional": f"-Dfoo=bar{separator}-XX:-ExitOnOutOfMemoryError"}))
    assert "-XX:+ExitOnOutOfMemoryError" not in got["jvm_flags"], got["jvm_flags"]  # the opposite flag is not appended after their opt-out


def test_an_unreadable_ancestor_limit_on_a_host_mount_is_unknown_not_skipped(tmp_path: Path) -> None:
    host = tmp_path / "host"
    (host / "a" / "b").mkdir(parents=True)
    (host / "cgroup.controllers").write_text("memory\n")
    (host / "a" / "b" / "memory.max").write_text(str(6000 * MIB))
    (host / "a" / "memory.max").mkdir()  # the ancestor's limit exists and cannot be read
    (host / "proc_cgroup").write_text("0::/a/b\n")
    (host / "meminfo").write_text("MemTotal:       33554432 kB\n")
    assert run_wrapper(host).returncode == 1 and reference_unknown(host)
