"""Weight-only int8 for an OpenVINO model: int8 weights, float compute.

Each large weight of a ``MatMul`` (and each embedding table of a ``Gather``) is stored as unsigned 8-bit with one
scale and zero point per output row, and rebuilt to float right before it is used. OpenVINO's CPU plugin recognises
that pattern (u8 -> f16 -> subtract zero point -> multiply scale -> f32) and runs the layer on the compressed
weights. It is the same representation NNCF's ``INT8_ASYM`` weight compression writes, done here without NNCF and
its dependencies. Activations stay float, so vectors move very little: the parity gate (cosine against the float
model) is what decides whether a model may run this way.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import openvino as ov

# Smaller weights (biases, norms, the tiny heads) are left as they are: compressing them saves nothing.
MIN_ELEMENTS = 4_096
_LEVELS = 255


def quantize_rows(weight: np.ndarray, axis: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``weight`` as (u8 values, u8 zero points, f16 scales), one zero point and scale per slice along ``axis``."""
    w = weight.astype(np.float32, copy=False)
    low = np.minimum(w.min(axis=axis, keepdims=True), 0.0)
    high = np.maximum(w.max(axis=axis, keepdims=True), 0.0)
    scale = (high - low) / _LEVELS
    scale = np.where(scale == 0.0, 1.0, scale)
    # Rounded with the float32 scale and stored with the float16 one, as NNCF does: rounding with the float16 scale
    # moves 0.7 % of the values by one step and cost 0.004 of cosine on short multilingual text.
    zero = np.clip(np.round(-low / scale), 0, _LEVELS)
    values = np.clip(np.round(w / scale) + zero, 0, _LEVELS).astype(np.uint8)
    return values, zero.astype(np.uint8), scale.astype(np.float16)


def compress_weights_int8(model: ov.Model) -> int:
    """Rewrite ``model``'s large ``MatMul`` and ``Gather`` weights in place as int8; returns how many were rewritten."""
    import openvino as ov
    import openvino.opset13 as ops

    rewritten = 0
    for op in model.get_ordered_ops():
        kind = op.get_type_name()
        if kind == "MatMul":
            port = 1
            # The reduction runs over the input features: the last axis when the weight is transposed.
            axis = 1 if op.get_attributes().get("transpose_b") else 0
        elif kind == "Gather":
            port, axis = 0, 1
        else:
            continue
        source = op.input_value(port).get_node()
        if source.get_type_name() == "Convert" and source.input_value(0).get_node().get_type_name() == "Constant":
            # An fp16 constant converted to fp32 by the frontend.
            source = source.input_value(0).get_node()
        if source.get_type_name() != "Constant":
            continue
        weight = source.get_data()
        if weight.ndim != 2 or weight.size < MIN_ELEMENTS or weight.dtype.kind != "f":
            continue
        values, zero, scale = quantize_rows(weight, axis)
        decompressed = ops.multiply(
            ops.subtract(
                ops.convert(ops.constant(values, ov.Type.u8), ov.Type.f16),
                ops.convert(ops.constant(zero, ov.Type.u8), ov.Type.f16),
            ),
            ops.constant(scale, ov.Type.f16),
        )
        op.input(port).replace_source_output(ops.convert(decompressed, ov.Type.f32).output(0))
        rewritten += 1
    model.validate_nodes_and_infer_types()
    return rewritten
