"""CG13: a binding world through the partitioned and pre-pass builds equals the whole build (plan change 9)."""
import pytest

from . import partition_worlds as pw


def gen_bindings(rng):  # noqa: ANN201
    f = {
        "java/com/ex/Calc.java": "package com.ex;\nclass Calc {\n  native int add(int a, int b);\n  int twice(int x) { return add(x, x); }\n}\n",
        "jni/calc.c": "int Java_com_ex_Calc_add(void *e, void *s, int a, int b) { return a + b; }\n",
        "src/impl.hpp": "int mul(int a, int b);\n",
        "src/impl.cpp": '#include "impl.hpp"\nint mul(int a, int b) { return a * b; }\n',
        "src/bind.cpp": ('#include <pybind11/pybind11.h>\n#include "impl.hpp"\nint add(int a, int b) { return a + b; }\n'
                         'PYBIND11_MODULE(example, m) {\n  m.def("add", &add);\n  m.def("mul", &mul);\n}\n'),
        "example.pyi": "def add(a: int, b: int) -> int: ...\ndef mul(a: int, b: int) -> int: ...\n",
    }
    for i in range(rng.randint(2, 5)):
        f[f"pkg/run{i}.py"] = f"import example\n\ndef run{i}():\n    return example.add(1, 2) + example.mul(2, 3)\n"
    return f


def gen_bindings_nopyi(rng):  # noqa: ANN201
    f = gen_bindings(rng)
    del f["example.pyi"]
    return f


@pytest.fixture(autouse=True)
def _world(monkeypatch) -> None:
    monkeypatch.setitem(pw.GENERATORS, "bindings", gen_bindings)
    monkeypatch.setitem(pw.LANG, ".pyi", "python")
    monkeypatch.setitem(pw.GENERATORS, "bindings_nopyi", gen_bindings_nopyi)


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["bindings", "bindings_nopyi"])
@pytest.mark.parametrize("seed", [1, 2])
@pytest.mark.parametrize("stale", [False, True])
async def test_partitioned(world, seed, stale) -> None:
    problems = await pw.one(world, seed, [1, 2, 7], stale=stale)
    assert not problems, "\n".join(problems)


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [(1, 1), (2, 7), (7, 1), (3, 2)])
@pytest.mark.parametrize("world", ["bindings", "bindings_nopyi"])
@pytest.mark.parametrize("seed", [1, 2])
async def test_prepass(world, seed, sizes) -> None:
    problems = await pw.prepass_problems(world, seed, *sizes)
    assert not problems, "\n".join(problems)


@pytest.mark.asyncio
async def test_whole_build_has_bindings() -> None:
    import random
    g = pw.FakeGraphProvider()
    await pw.project(g, gen_bindings(random.Random(1)))
    rows = await pw.whole_build(g)
    assert {r for (_a, _b, r), v in rows.items() if v[1] == "binding"} == {"BINDS"}
    g = pw.FakeGraphProvider()
    await pw.project(g, gen_bindings_nopyi(random.Random(1)))
    rows = await pw.whole_build(g)
    assert sum(1 for (_a, _b, r), v in rows.items() if v[1] == "binding" and r == "CALLS") >= 4
    assert sum(1 for (_a, _b, r), v in rows.items() if r == "BINDS") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [(1, 1), (3, 2)])
@pytest.mark.parametrize("world", ["bindings", "bindings_nopyi"])
async def test_spilled_prepass(world, sizes, tmp_path) -> None:
    problems = await pw.prepass_problems(world, 1, *sizes, spill_dir=str(tmp_path))
    assert not problems, "\n".join(problems)
