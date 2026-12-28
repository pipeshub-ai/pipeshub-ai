"""The step cap binds: it sets the decode loop's private bound, so a library that renames it must fail here."""
from __future__ import annotations

from tests.table_model import support
from tests.table_model.test_table_structure_parity import boxes


def first_table():  # noqa: ANN201
    page_no, box, words, plan = next(b for b in boxes() if b[3].reason == "none")
    return page_no, box, words, plan


def test_a_cap_of_ten_steps_is_a_cap_hit_with_no_grid(supervisor) -> None:
    page_no, box, words, plan = first_table()
    spec, png = support.product_request(str(support.FIXTURES / "tables.pdf"), page_no, words, box, 10)
    result = support.run_async(supervisor.run_table({k: v for k, v in spec.items() if k != "image"}, png))
    assert result["status"] == "cap_hit" and result["steps"] <= 10 + 1 and "cells" not in result


def test_the_planned_cap_lets_the_same_table_finish(supervisor) -> None:
    page_no, box, words, plan = first_table()
    spec, png = support.product_request(str(support.FIXTURES / "tables.pdf"), page_no, words, box, plan.cap)
    result = support.run_async(supervisor.run_table({k: v for k, v in spec.items() if k != "image"}, png))
    assert result["status"] == "ok" and result["steps"] <= plan.cap


def test_the_decode_loop_reads_the_attribute_the_service_sets(harness) -> None:
    assert hasattr(harness.model, "_max_pred_len")
    from importlib.metadata import version

    assert version("docling-ibm-models") == "4.0.4"


def test_cells_carry_the_models_own_header_tags(supervisor, harness) -> None:
    """The child passes each cell's tags through: the same values as the library call, booleans or null, and the fixture
    table has a header the model tags, so a child that nulls every tag fails here."""
    page_no, box, words, plan = first_table()
    pdf = str(support.FIXTURES / "tables.pdf")
    spec, png = support.product_request(pdf, page_no, words, box, plan.cap)
    result = support.run_async(supervisor.run_table({k: v for k, v in spec.items() if k != "image"}, png))
    got = {(c["r0"], c["r1"], c["c0"], c["c1"]): (c["column_header"], c["row_header"]) for c in result["cells"]}
    want = harness.header_tags(pdf, page_no, words, box, plan.cap)
    assert want is not None and set(got) == set(want)
    assert all(type(v) is bool or v is None for pair in got.values() for v in pair)
    assert got == {span: tuple(v if type(v) is bool else None for v in pair) for span, pair in want.items()}
    assert any(v is True for pair in got.values() for v in pair)


def test_the_loaded_model_is_the_measured_one(supervisor) -> None:
    """The identity the service reports matches the constants the shadow run compares with, configuration included."""
    from app.modules.parsers.pdf import table_hybrid as th
    from app.services.docling.table_structure_schema import config_hash

    page_no, box, words, plan = first_table()
    spec, png = support.product_request(str(support.FIXTURES / "tables.pdf"), page_no, words, box, plan.cap)
    support.run_async(supervisor.run_table({k: v for k, v in spec.items() if k != "image"}, png))
    info = supervisor.model_info
    assert info is not None and (info.weights_sha256, info.model_config_sha256) == (th.MODEL_WEIGHTS_SHA256, th.MODEL_CONFIG_SHA256)
    assert info.config_sha256 == config_hash(
        th.MODEL_LIBRARY_VERSION, th.MODEL_MODE, th.MODEL_WEIGHTS_SHA256, th.MODEL_REVISION, th.TOKEN_DEFINITION, th.MODEL_CONFIG_SHA256,
    )
