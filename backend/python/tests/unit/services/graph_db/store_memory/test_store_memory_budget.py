"""the store's memory budget is a pure function of the container and the operator's sizes."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.support.store_memory import budget as b
from tests.support.store_memory.budget import (
    BudgetError,
    ContainerMemory,
    Overrides,
    derive,
)

MIB = 1024 * 1024
limits = st.integers(min_value=256, max_value=512 * 1024)  # MiB: 256Mi .. 512Gi


def box(mib: int) -> ContainerMemory:
    return ContainerMemory(mib * MIB, "test")


@settings(max_examples=300, deadline=None)
@given(limits)
def test_the_parts_never_exceed_the_limit_and_the_heap_is_usable(limit: int) -> None:
    try:
        got = derive(box(limit))
    except BudgetError:
        assert limit < b.smallest_limit()
        return
    assert got.heap_max + got.page_cache + got.reserve + got.direct <= limit
    assert got.heap_max >= b.HEAP_FLOOR
    assert got.heap_max <= b.HEAP_CEILING
    assert got.page_cache >= b.PAGE_CACHE_FLOOR
    assert got.heap_initial == got.heap_max  # pre-touched: a too-big heap fails at boot, not at hour three
    assert got.tx_pool <= got.heap_max
    assert 0 < got.tx_cap <= got.tx_pool // b.TX_CAP_DIVISOR  # one statement cannot take the whole pool
    assert not got.warnings


@settings(max_examples=300, deadline=None)
@given(limits, st.integers(min_value=0, max_value=4096))
def test_more_memory_never_shrinks_a_part(limit: int, extra: int) -> None:
    if limit < b.smallest_limit():
        return
    small, big = derive(box(limit)), derive(box(limit + extra))
    assert small.heap_max <= big.heap_max and small.page_cache <= big.page_cache and small.tx_pool <= big.tx_pool


def test_the_smallest_limit_is_exact() -> None:
    l_min = b.smallest_limit()
    assert derive(box(l_min)).heap_max >= b.HEAP_FLOOR
    assert derive(box(l_min)).heap_max == b.HEAP_FLOOR  # tight: the boundary, not a loose bound
    with pytest.raises(BudgetError, match=str(l_min)):
        derive(box(l_min - 1))


def test_known_sizes() -> None:
    got = derive(box(6 * 1024))
    assert (got.heap_max, got.page_cache, got.direct, got.reserve, got.tx_pool) == (2146, 2146, 307, 1545, 643)
    big = derive(box(512 * 1024))
    assert big.heap_max == b.HEAP_CEILING


# The overrides matrix.
@pytest.mark.parametrize("limit", [6 * 1024, 6 * 1024, 8 * 1024, 64 * 1024])
def test_overrides(limit: int) -> None:
    base = derive(box(limit))
    avail = limit - base.reserve - base.direct
    heap_only = derive(box(limit), Overrides(heap_max=1800))
    assert (heap_only.heap_max, heap_only.page_cache) == (1800, avail - 1800)
    cache_only = derive(box(limit), Overrides(page_cache=300))
    assert cache_only.page_cache == 300 and cache_only.heap_max == min(avail - 300, b.HEAP_CEILING)
    both = derive(box(limit), Overrides(heap_max=1800, page_cache=200))
    assert (both.heap_max, both.page_cache, both.warnings) == (1800, 200, ())
    direct = derive(box(limit), Overrides(direct=256))
    assert direct.direct == 256 and direct.heap_max + direct.page_cache + direct.reserve + direct.direct <= limit
    initial = derive(box(limit), Overrides(heap_initial=512))
    assert initial.heap_initial == 512 and initial.heap_max == base.heap_max


def test_both_sizes_set_past_the_limit_warn_and_are_kept() -> None:
    got = derive(box(6 * 1024), Overrides(heap_max=3500, page_cache=3500))
    assert (got.heap_max, got.page_cache) == (3500, 3500)
    assert got.warnings and "exceed" in got.warnings[0]


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        (Overrides(heap_max=5900), "page cache would be"),
        (Overrides(page_cache=3500), "heap would be"),
        (Overrides(heap_initial=4096), "initial heap"),
    ],
)
def test_overrides_that_leave_nothing_fail(overrides: Overrides, match: str) -> None:
    with pytest.raises(BudgetError, match=match):
        derive(box(6 * 1024), overrides)


def test_a_heap_the_operator_pinned_below_the_floor_is_theirs() -> None:
    got = derive(box(6 * 1024), Overrides(heap_max=900))
    assert got.heap_max == 900 and any("below the" in w for w in got.warnings)


# Unlimited containers.
def test_unlimited_on_kubernetes_refuses() -> None:
    with pytest.raises(BudgetError, match="no memory limit"):
        derive(ContainerMemory(None, "x", kubernetes=True, host_bytes=64 * 1024 * MIB))


def test_unlimited_elsewhere_takes_a_share_of_the_host() -> None:
    host = ContainerMemory(None, "x", host_bytes=32 * 1024 * MIB)
    assert derive(host).limit == 8 * 1024  # the default share is 25%
    assert derive(host, share_percent=50).limit == 16 * 1024
    with pytest.raises(BudgetError, match="host memory is unknown"):
        derive(ContainerMemory(None, "x"))
    with pytest.raises(BudgetError, match="too small"):
        derive(ContainerMemory(None, "x", host_bytes=4 * 1024 * MIB))  # 25% of 4Gi is 1Gi


@pytest.mark.parametrize(("text", "mib"), [("2GiB", 2048), ("512MiB", 512), ("2gb", 2048), ("1536MB", 1536), ("010g", 10240), ("1048576KiB", 1024), ("2G", 2048), ("1536m", 1536), ("512M", 512), ("1048576k", 1024), ("2147483648", 2048), ("2147483648B", 2048), ("1t", 1024 * 1024), ("1.5g", 1536), ("0.5GiB", 512), ("2.25M", 2), ("1.5t", 1572864), ("1024.5k", 1), ("0.000001t", 1)])
def test_parse_size(text: str, mib: int) -> None:
    assert b.parse_size_mib(text) == mib


@pytest.mark.parametrize("text", ["", "lots", "-1g", "0", "10", "1.5", "1.1234567g", ".5g", "1.g", "3e9", "3E+9", "18014398509481985g", "99999999999999999999", "2G\n", " 2g", "2gi", "٣g"])
def test_parse_size_rejects(text: str) -> None:
    with pytest.raises(BudgetError):
        b.parse_size_mib(text)


@pytest.mark.parametrize(("text", "percent"), [("0.25", 25), ("1", 100), ("0.5", 50), ("0.015", 2)])
def test_share(text: str, percent: int) -> None:
    assert b.parse_share_percent(text) == percent


@pytest.mark.parametrize("text", ["0", "1.5", "x", "-0.2", "0.001", "0.5abc", "inf", "nan", "1e-1", "", "0.", " 0.5"])
def test_share_rejects(text: str) -> None:
    with pytest.raises(BudgetError):
        b.parse_share_percent(text)


def test_the_operators_transaction_pool_and_cap_are_kept() -> None:
    got = derive(box(6144), Overrides(tx_pool=300, tx_cap=50))
    assert (got.tx_pool, got.tx_cap) == (300, 50)
    assert derive(box(6144), Overrides(tx_pool=300)).tx_cap == 300 // b.TX_CAP_DIVISOR


@pytest.mark.parametrize("text", ["0", "0b", "0m", "0.0g", "000"])
def test_zero_is_a_size_only_where_neo4j_takes_it_as_no_limit(text: str) -> None:
    assert b.parse_size_mib(text, allow_zero=True) == 0
    with pytest.raises(BudgetError):
        b.parse_size_mib(text)


def test_a_size_below_a_mebibyte_is_not_zero() -> None:
    with pytest.raises(BudgetError):
        b.parse_size_mib("0.5m", allow_zero=True)
    with pytest.raises(BudgetError):
        b.parse_size_mib("512k", allow_zero=True)


def test_pinning_the_heap_below_the_derived_minimum_warns_instead_of_refusing() -> None:
    """A laptop `.env` that lowered the limit as the old guidance advised, with the heap and page cache it set, still starts."""
    small = ContainerMemory(3072 * MIB, "x")
    got = derive(small, Overrides(heap_max=1024, page_cache=512))
    assert (got.heap_max, got.page_cache) == (1024, 512)
    assert any("below the" in w for w in got.warnings)
    with pytest.raises(BudgetError, match="too small"):
        derive(small)  # nothing pinned: refused, as before
    with pytest.raises(BudgetError, match="page cache would be"):
        derive(small, Overrides(heap_max=3000))  # a pin that leaves no page cache is still refused
