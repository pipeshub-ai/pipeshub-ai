"""What the gateway charges for holding a compiled pattern (G-148): a function of the pattern, calibrated on memory.

The estimate (``harness_core.gateway.pattern_cost``) replaces a measurement of the process's resident size, which
read zero after a churn of evictions (the allocator reuses freed pages) and read another thread's allocations as
the pattern's. These tests pin that it is deterministic and that it never falls below what the engine really holds:
the unit costs are measured here, in a fresh process each, and compared with the table in the module.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from harness_core.gateway import rust_patterns
from harness_core.gateway.pattern_cost import estimate_bytes

_MIB = 2**20
_HAS_PROC = Path("/proc/self/status").exists()

# What a fresh process holds, in bytes per copy of the atom, for 16 distinct patterns that match once: measured on
# CPython 3.12 with pydantic-core 2.50 (the script below re-measures it, and a new engine that holds more fails).
_MEASURE = r"""
import sys
from pydantic_core import SchemaValidator, core_schema, ValidationError
def rss():
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS"):
            return int(line.split()[1]) * 1024
template, count = sys.argv[1], int(sys.argv[2])
SchemaValidator(core_schema.str_schema(pattern="warm"))
before = rss()
kept = [
    SchemaValidator(core_schema.str_schema(pattern="^k%d$|" % i + template.replace("N", sys.argv[3])))
    for i in range(count)
]
for validator in kept:
    for _ in range(3):
        try:
            validator.validate_python("ab1 .-" * 40)
        except ValidationError:
            pass
print((rss() - before) / count)
"""

# (template, repeat that holds about 2-8 MiB, how many times dearer the estimate may be than what is held)
_ATOMS = [
    ("a{N}", 40000, 3.0),
    (".{N}", 3000, 3.0),
    (r"\w{N}", 100, 3.0),
    (r"\d{N}", 1000, 3.0),
    (r"\s{N}", 7000, 3.0),
    (r"\p{L}{N}", 100, 3.0),
    (r"\p{Greek}{N}", 3000, 25.0),  # a small property, charged as the dearest
    ("[a-z]{N}", 50000, 3.0),
    ("[A-Za-z0-9]{N}", 40000, 3.0),
    (r"[\w.-]{N}", 100, 3.0),
    ("[^a]{N}", 3000, 3.0),
    ("(?i)a{N}", 40000, 3.0),
    ("(?i)[a-z]{N}", 10000, 3.0),
    (r"\W{N}", 100, 3.0),
    (r"(\pL|\d){N}", 100, 3.0),
    (r"\w{1,N}", 100, 3.0),
    (r".{1,N}", 3000, 3.0),
]


@pytest.mark.skipif(not _HAS_PROC, reason="reads /proc")
@pytest.mark.parametrize(("template", "repeat", "slack"), _ATOMS)
def test_the_estimate_is_never_below_what_the_engine_holds(
    template: str, repeat: int, slack: float
) -> None:
    held = float(
        subprocess.run(
            [sys.executable, "-I", "-c", _MEASURE, template, "16", str(repeat)],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        ).stdout
    )
    pattern = "^k0$|" + template.replace("N", str(repeat))
    estimated = estimate_bytes(pattern)
    assert estimated >= held * 0.95, (
        f"{pattern!r} holds {held / _MIB:.2f} MiB, estimated {estimated / _MIB:.2f}"
    )
    assert estimated <= held * slack, (
        f"{pattern!r} holds {held / _MIB:.2f} MiB, estimated {estimated / _MIB:.2f}"
    )


def test_the_estimate_depends_on_the_pattern_alone() -> None:
    pattern = r"^[\w.-]{1,64}$|x(?i:y){3}"
    assert len({estimate_bytes(pattern) for _ in range(5)}) == 1
    assert rust_patterns.weight_mib(pattern) == rust_patterns.weight_mib(pattern)


@pytest.mark.parametrize(
    ("pattern", "at_least", "at_most"),
    [
        (
            r"^\w{1,128}$",
            8 * _MIB,
            13 * _MIB,
        ),  # a counted repeat holds that many copies
        (r"^\w{1,64}$|^\w{1,64}$", 8 * _MIB, 13 * _MIB),  # alternatives add up
        (
            r"^(?:\w{8}){8}$",
            4 * _MIB,
            13 * _MIB,
        ),  # a group is multiplied by its own repeat
        (r"^(?:\w{1,16}){1,16}$", 16 * _MIB, 40 * _MIB),  # repeats nest
        (r"(?i)^[a-z]{100}$", 40_000, 100_000),  # case folding makes a class dearer
        (r"^[^a]{3000}$", 4 * _MIB, 7 * _MIB),  # negation is the whole of Unicode
        (r"^\p{L}{20}$", 1 * _MIB, 3 * _MIB),
        (r"^a$", 0, 20_000),  # a plain pattern is the engine's own bookkeeping
        (r"^c3[a-z]+$", 0, 20_000),
        (r"^(?:/[a-z0-9._-]{1,255}){1,32}$", 0, 2 * _MIB),
    ],
)
def test_what_a_construct_adds(pattern: str, at_least: int, at_most: int) -> None:
    assert at_least <= estimate_bytes(pattern) <= at_most


@pytest.mark.parametrize(
    "pattern",
    [
        "",
        "(",
        ")",
        "((((((",
        "))))",
        "[",
        "[a",
        "[]",
        "[^]",
        r"\\",
        "\\",
        r"\p",
        r"\p{",
        r"\p{L",
        "a{",
        "a{1",
        "a{1,",
        "a{,5}",
        "a{x}",
        "a{99999999999999999999999999}",
        "a{" + "9" * 5000 + "}",
        "a{" + "0" * 5000 + "1}",
        "(?",
        "(?i",
        "(?i:",
        "(?P<",
        "(?P<n",
        "(?<=a",
        "|||",
        "*",
        "+?",
        "(" * 5000 + "a" + ")" * 5000,
        "[[:alpha:]",
        "é{3}",
        "(?i)éü",
    ],
)
def test_the_estimate_never_raises_on_what_no_engine_accepted(pattern: str) -> None:
    assert isinstance(estimate_bytes(pattern), int)
    assert rust_patterns.weight_mib(pattern) >= rust_patterns._MIN_ENTRY_MIB  # pyright: ignore[reportPrivateUsage]


def test_a_weight_is_clamped_to_what_one_entry_may_hold() -> None:
    maximum = rust_patterns._MAX_ENTRY_MIB  # pyright: ignore[reportPrivateUsage]
    assert rust_patterns.weight_mib(r"\w{1,100000}") == maximum
    assert rust_patterns.weight_mib("a") == rust_patterns._MIN_ENTRY_MIB  # pyright: ignore[reportPrivateUsage]


def test_the_estimate_is_linear_not_exponential_in_the_nesting_of_groups() -> None:
    """Counted repeats of repeats multiply, but the estimate itself is a single pass over the pattern."""
    nested = "(" * 400 + "a{2}" + "){2}" * 400
    assert estimate_bytes(nested) > 0
