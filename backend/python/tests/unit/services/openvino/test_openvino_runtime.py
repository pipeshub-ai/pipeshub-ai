"""Int8 weights for OpenVINO without NNCF, and moving a model's transformer onto OpenVINO."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
import openvino as ov
import openvino.opset13 as ops
import pytest
import torch

from app.services.openvino.encoder import OpenVinoUnavailable, attach_openvino
from app.services.openvino.weights import (
    MIN_ELEMENTS,
    compress_weights_int8,
    quantize_rows,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_quantized_rows_round_trip_within_one_step() -> None:
    # Half a step for the value, half a step for the rounded zero point, and the float16 scale's own rounding.
    rng = np.random.default_rng(0)
    weight = rng.normal(size=(64, 96)).astype(np.float32)
    weight[3] = 0.0
    values, zero, scale = quantize_rows(weight, axis=1)
    rebuilt = (values.astype(np.float32) - zero.astype(np.float32)) * scale.astype(np.float32)
    assert values.dtype == np.uint8 and zero.shape == scale.shape == (64, 1)
    assert np.all(np.abs(rebuilt - weight) <= 1.2 * scale.astype(np.float32))
    assert np.all(rebuilt[3] == 0.0)


def _model(weight: np.ndarray, table: np.ndarray, small: np.ndarray) -> ov.Model:
    ids = ops.parameter([-1], ov.Type.i64, name="ids")
    x = ops.parameter([-1, weight.shape[1]], ov.Type.f32, name="x")
    dense = ops.matmul(x, ops.constant(weight), transpose_a=False, transpose_b=True)
    tiny = ops.matmul(x, ops.constant(small), transpose_a=False, transpose_b=True)
    looked_up = ops.gather(ops.constant(table), ids, ops.constant(np.int64(0)))
    return ov.Model([dense.output(0), tiny.output(0), looked_up.output(0)], [x, ids], "tiny")


def test_large_weights_become_int8_and_the_outputs_barely_move() -> None:
    rng = np.random.default_rng(1)
    weight = rng.normal(size=(128, 64)).astype(np.float32)
    table = rng.normal(size=(200, 32)).astype(np.float32)
    small = rng.normal(size=(4, 64)).astype(np.float32)
    assert weight.size >= MIN_ELEMENTS and table.size >= MIN_ELEMENTS and small.size < MIN_ELEMENTS
    inputs = {"x": rng.normal(size=(5, 64)).astype(np.float32), "ids": np.array([0, 7, 199], dtype=np.int64)}
    core = ov.Core()
    reference = core.compile_model(_model(weight, table, small), "CPU")(inputs)

    model = _model(weight, table, small)
    assert compress_weights_int8(model) == 2
    kinds = [op.get_output_element_type(0) for op in model.get_ops() if op.get_type_name() == "Constant"]
    assert ov.Type.u8 in kinds
    compressed = core.compile_model(model, "CPU")(inputs)

    for ref_out, got_out in zip(reference.values(), compressed.values(), strict=True):
        ref, got = np.asarray(ref_out), np.asarray(got_out)
        cosine = (ref * got).sum() / (np.linalg.norm(ref) * np.linalg.norm(got))
        assert cosine > 0.999


class _Transformer(torch.nn.Module):
    module_output_name = "token_embeddings"

    def __init__(self) -> None:
        super().__init__()
        self.auto_model = torch.nn.Linear(4, 4)

    def forward(self, features: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("torch ran")


def _hidden_states_model() -> ov.Model:
    """[batch, seq] ids -> [batch, seq, 2] floats: the id and the mask, so the test can see the inputs arrived."""
    ids = ops.parameter([-1, -1], ov.Type.i64, name="input_ids")
    mask = ops.parameter([-1, -1], ov.Type.i64, name="attention_mask")
    stacked = ops.concat(
        [ops.unsqueeze(ops.convert(ids, ov.Type.f32), ops.constant(np.int64(2))),
         ops.unsqueeze(ops.convert(mask, ov.Type.f32), ops.constant(np.int64(2)))],
        axis=2,
    )
    return ov.Model([stacked.output(0)], [ids, mask], "hidden")


def test_the_transformer_runs_on_openvino_and_its_torch_weights_are_released(tmp_path: Path) -> None:
    transformer = _Transformer()
    model = [transformer]

    def build(module: Any, name: str, cache_root: Path, *, prebuilt: Path | None = None) -> tuple[ov.Model, Path]:  # noqa: ANN401
        assert module is transformer and name == "org/model"
        return _hidden_states_model(), cache_root / "m.xml"

    attachment = attach_openvino(model, "org/model", tmp_path, threads=2, build=build)
    features = {"input_ids": torch.tensor([[5, 6, 0]]), "attention_mask": torch.tensor([[1, 1, 0]]), "token_type_ids": torch.zeros(1, 3)}
    out = transformer.forward(features)

    assert attachment.runtime == "openvino-int8w" and attachment.threads == 2
    assert out["token_embeddings"].shape == (1, 3, 2)
    assert out["token_embeddings"][0, :, 0].tolist() == [5.0, 6.0, 0.0]
    assert out["token_embeddings"][0, :, 1].tolist() == [1.0, 1.0, 0.0]
    assert all(p.numel() == 0 for p in transformer.auto_model.parameters())


def test_a_model_that_cannot_be_built_is_left_on_torch(tmp_path: Path) -> None:
    transformer = _Transformer()
    original = transformer.forward

    def broken(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise RuntimeError("conversion failed")

    with pytest.raises(OpenVinoUnavailable):
        attach_openvino([transformer], "org/model", tmp_path, threads=2, build=broken)
    assert transformer.forward == original
    assert all(p.numel() > 0 for p in transformer.auto_model.parameters())
