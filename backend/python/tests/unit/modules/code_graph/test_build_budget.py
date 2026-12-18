"""BuildBudget: headroom is re-read per unit and the reservation is a ceiling."""
import pytest

from app.modules.code_graph.build_budget import (
    BuildBudget,
    CgroupMemory,
    UnitSizer,
    WaitingOnMemory,
)

MIB = 1 << 20


class Scripted:
    def __init__(self, *values):  # noqa: ANN204
        self.values, self.reads = list(values), 0

    def available(self):  # noqa: ANN201
        self.reads += 1
        return self.values[min(self.reads - 1, len(self.values) - 1)]


async def _nosleep(_):  # noqa: ANN202
    return None


@pytest.mark.asyncio
async def test_another_build_taking_memory_between_units_shrinks_the_next_unit() -> None:
    source = Scripted(4096 * MIB, 4096 * MIB, 1024 * MIB)      # admit, unit 1, then another process takes 3 GiB
    budget = BuildBudget(source=source, sleep=_nosleep)
    assert budget.admit(8192 * MIB) == 2048 * MIB
    assert await budget.unit_bytes() == 2048 * MIB
    assert await budget.unit_bytes() == 512 * MIB               # min(reservation, share x current headroom)


@pytest.mark.asyncio
async def test_the_reservation_is_a_ceiling_when_headroom_grows() -> None:
    budget = BuildBudget(source=Scripted(2048 * MIB, 64000 * MIB), sleep=_nosleep)
    reserved = budget.admit(10_000 * MIB)
    assert await budget.unit_bytes() == reserved


@pytest.mark.asyncio
async def test_below_the_floor_it_waits_then_gives_up_without_failing_the_repo() -> None:
    budget = BuildBudget(source=Scripted(4096 * MIB, 10 * MIB), sleep=_nosleep, wait_seconds=4, poll_seconds=2)
    budget.admit(1000 * MIB)
    with pytest.raises(WaitingOnMemory):
        await budget.unit_bytes()


def test_unknown_headroom_fails_closed() -> None:
    with pytest.raises(WaitingOnMemory):
        BuildBudget(source=Scripted(None)).admit(1)


def test_admission_refuses_when_free_memory_is_below_the_floor() -> None:
    with pytest.raises(WaitingOnMemory):
        BuildBudget(source=Scripted(100 * MIB)).admit(10_000 * MIB)


def test_units_are_sized_from_accounted_bytes_not_from_rss() -> None:
    sizer = UnitSizer()
    assert sizer.files_for(100 * MIB, default=64) == 64
    sizer.observe(100, 50 * MIB)
    assert sizer.files_for(100 * MIB) == 200


def test_the_cgroup_source_uses_limit_minus_usage_plus_reclaimable(monkeypatch) -> None:
    from app.modules.code_graph import build_budget as bb
    monkeypatch.setattr(CgroupMemory, "_usage", staticmethod(lambda: (6000 * MIB, 1000 * MIB)))
    monkeypatch.setattr(bb.cgroup, "memory_limit", lambda: (10_000 * MIB, "v2"))
    monkeypatch.delenv("PIPESHUB_MEMORY_BUDGET", raising=False)
    assert CgroupMemory().available() == 5000 * MIB
    monkeypatch.setenv("PIPESHUB_MEMORY_BUDGET", str(2000 * MIB))
    assert CgroupMemory().available() == 2000 * MIB


def test_with_no_limit_a_pod_request_then_the_os_are_used(monkeypatch) -> None:
    from app.modules.code_graph import build_budget as bb
    monkeypatch.setattr(CgroupMemory, "_usage", staticmethod(lambda: (1000 * MIB, 0)))
    monkeypatch.setattr(bb.cgroup, "memory_limit", lambda: (None, "none"))
    monkeypatch.delenv("PIPESHUB_MEMORY_BUDGET", raising=False)
    monkeypatch.setenv("PIPESHUB_MEMORY_REQUEST", str(4000 * MIB))
    assert CgroupMemory().available() == 3000 * MIB
    monkeypatch.delenv("PIPESHUB_MEMORY_REQUEST")
    monkeypatch.setattr(CgroupMemory, "_usage", staticmethod(lambda: (None, 0)))
    assert CgroupMemory().available() is None or CgroupMemory().available() > 0   # psutil answers, or unknown


def test_the_refusal_states_the_rule_it_applied() -> None:
    """A build takes `share` of the free memory and needs the floor: 98 MB free is refused because half of it is under 64 MiB, and
    the message says so (it used to name 98 MB against 64 MiB, which reads as if 98 MB were enough)."""
    free = 98_566_144
    with pytest.raises(WaitingOnMemory) as refused:
        BuildBudget(source=Scripted(free)).admit(10 * MIB)
    text = str(refused.value)
    assert str(free) in text and "50%" in text and str(free // 2) in text and str(64 * MIB) in text and str(128 * MIB) in text


def test_admission_at_exactly_twice_the_floor_runs() -> None:
    assert BuildBudget(source=Scripted(128 * MIB)).admit(10 * MIB) == 64 * MIB
    with pytest.raises(WaitingOnMemory):
        BuildBudget(source=Scripted(128 * MIB - 1)).admit(10 * MIB)


def test_two_builds_of_one_process_never_reserve_the_same_bytes() -> None:
    """A second build is admitted against what the first's reservation leaves, not against the host's free memory (which the first has
    not touched yet): three builds started together used to take half of the headroom each."""
    source = Scripted(1000 * MIB)
    first, second, third = (BuildBudget(source=source, floor_bytes=64 * MIB) for _ in range(3))
    try:
        assert first.admit(10_000 * MIB) == 500 * MIB
        assert second.admit(10_000 * MIB) == 250 * MIB            # half of what is left
        assert third.admit(10_000 * MIB) == 125 * MIB
        assert first.reservation + second.reservation + third.reservation <= 1000 * MIB
        first.release()
        assert BuildBudget(source=source, floor_bytes=64 * MIB).admit(10_000 * MIB) > 0
    finally:
        for b in (first, second, third):
            b.release()


def test_a_build_that_ends_gives_its_reservation_back_and_one_that_waits_holds_none() -> None:
    from app.modules.code_graph import build_budget
    source = Scripted(200 * MIB)
    held, waiting = BuildBudget(source=source), BuildBudget(source=source)
    try:
        assert held.admit(10_000 * MIB) == 100 * MIB
        with pytest.raises(WaitingOnMemory):
            waiting.admit(10_000 * MIB)                            # 100 MiB left, half of it under the floor
        assert id(waiting) not in build_budget._LEDGER
        held.release()
        assert BuildBudget(source=source).admit(10_000 * MIB) == 100 * MIB
    finally:
        held.release()


def test_a_cgroup_at_its_limit_is_zero_headroom_not_a_reason_to_ask_the_node(monkeypatch) -> None:
    from app.modules.code_graph import build_budget as bb
    monkeypatch.setattr(CgroupMemory, "_usage", staticmethod(lambda: (10_000 * MIB, 0)))
    monkeypatch.setattr(bb.cgroup, "memory_limit", lambda: (10_000 * MIB, "v2"))
    monkeypatch.setattr(CgroupMemory, "_os_available", staticmethod(lambda: 50_000 * MIB))
    monkeypatch.delenv("PIPESHUB_MEMORY_BUDGET", raising=False)
    assert CgroupMemory().available() == 0


@pytest.fixture(autouse=True)
def _no_real_ancestors(monkeypatch, request) -> None:
    if "ancestor" not in request.node.name:
        monkeypatch.setattr(CgroupMemory, "_limit_headrooms", staticmethod(lambda _kind: []))


def test_a_limit_with_unreadable_usage_is_no_known_headroom_not_the_nodes(monkeypatch) -> None:
    from app.modules.code_graph import build_budget as bb
    monkeypatch.setattr(CgroupMemory, "_usage", staticmethod(lambda: (None, 0)))
    monkeypatch.setattr(bb.cgroup, "memory_limit", lambda: (512 * MIB, "v2"))
    monkeypatch.setattr(CgroupMemory, "_os_available", staticmethod(lambda: 8000 * MIB))
    monkeypatch.delenv("PIPESHUB_MEMORY_BUDGET", raising=False)
    assert CgroupMemory().available() == 0


def test_the_ancestors_own_usage_is_set_against_the_ancestors_limit(tmp_path, monkeypatch) -> None:
    """A 2 GiB parent using 1984 MiB with a member using 128 MiB: 64 MiB of headroom, not the member's own."""
    from app.modules.code_graph import build_budget as bb
    parent, member = tmp_path / "parent", tmp_path / "parent" / "member"
    member.mkdir(parents=True)
    (parent / "memory.max").write_text(str(2048 * MIB))
    (parent / "memory.current").write_text(str(1984 * MIB))
    (parent / "memory.stat").write_text("inactive_file 0\n")
    (member / "memory.max").write_text("max")
    monkeypatch.setattr(bb.cgroup, "CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(bb.cgroup, "resolve_path", lambda *_a: member / "memory.max")
    assert CgroupMemory._limit_headrooms("v2") == [64 * MIB]


def test_each_finite_limit_of_an_ancestor_is_set_against_the_usage_of_the_cgroup_that_carries_it(tmp_path, monkeypatch) -> None:
    """A 4 GiB member using 900 MiB under a 1 GiB parent using 1000 MiB with 600 MiB of it reclaimable: the parent has 624 MiB, the member
    3196. The smallest limit (the parent's 1 GiB) set against the member's own usage would say 124 MiB."""
    from app.modules.code_graph import build_budget as bb
    parent, member = tmp_path / "parent", tmp_path / "parent" / "member"
    member.mkdir(parents=True)
    (parent / "memory.max").write_text(str(1024 * MIB))
    (parent / "memory.current").write_text(str(1000 * MIB))
    (parent / "memory.stat").write_text(f"inactive_file {600 * MIB}\n")
    (member / "memory.max").write_text(str(4096 * MIB))
    (member / "memory.current").write_text(str(900 * MIB))
    (member / "memory.stat").write_text("inactive_file 0\n")
    monkeypatch.setattr(bb.cgroup, "CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(bb.cgroup, "resolve_path", lambda *_a: member / "memory.max")
    monkeypatch.setattr(bb.cgroup, "memory_limit", lambda: (1024 * MIB, "v2"))
    monkeypatch.setattr(CgroupMemory, "_usage", staticmethod(lambda: (900 * MIB, 0)))
    monkeypatch.delenv("PIPESHUB_MEMORY_BUDGET", raising=False)
    assert CgroupMemory().available() == 624 * MIB


def test_a_configured_cap_is_not_headroom_when_nothing_is_measured(monkeypatch) -> None:
    monkeypatch.setattr(CgroupMemory, "_cgroup_available", lambda self: None)
    monkeypatch.setattr(CgroupMemory, "_os_available", staticmethod(lambda: None))
    monkeypatch.setenv("PIPESHUB_MEMORY_BUDGET", str(1024 * MIB))
    assert CgroupMemory().available() is None
    monkeypatch.setattr(CgroupMemory, "_os_available", staticmethod(lambda: 4096 * MIB))
    assert CgroupMemory().available() == 1024 * MIB, "the cap still limits a measurement"
