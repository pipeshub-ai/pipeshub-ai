"""Run the transformer of a sentence-transformers model on OpenVINO, with int8 weights.

Only the transformer (module 0) moves: tokenisation, pooling, normalisation and any scoring head stay the
sentence-transformers modules they were, so an embedding model and a cross-encoder give the same kind of output
as before, from the same code. The OpenVINO model is built once from the model's own weights (or taken from a
file the model's repository ships), compressed to int8 weights, and kept on disk next to the model cache, keyed
by the model, its weights and the compression version, so a restart reuses it and a new revision rebuilds it.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.services.openvino.weights import compress_weights_int8

if TYPE_CHECKING:
    from collections.abc import Callable

# Bump when the conversion or the compression changes: built models are keyed on it.
OPENVINO_BUILD_VERSION = "1"
RUNTIME_NAME = "openvino-int8w"
_INPUTS = ("input_ids", "attention_mask")


class OpenVinoUnavailable(Exception):
    """OpenVINO is not installed, or the model could not be built or compiled for it."""


@dataclass(frozen=True)
class OpenVinoAttachment:
    """What now runs the model's transformer."""

    runtime: str
    model_path: Path
    threads: int


def _sha(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:16]


def _weights_digest(module: Any) -> str:  # noqa: ANN401
    """A cheap identity of the weights: the name, shape and a sample of every parameter."""
    import torch

    digest = hashlib.sha256()
    with torch.no_grad():
        for name, param in module.named_parameters():
            flat = param.detach().reshape(-1)
            sample = flat[:: max(1, flat.numel() // 64)][:64].to(torch.float32).numpy().tobytes()
            digest.update(name.encode())
            digest.update(str(tuple(param.shape)).encode())
            digest.update(sample)
    return digest.hexdigest()[:16]


def _convert(transformer: Any) -> Any:  # noqa: ANN401
    """The transformer as an OpenVINO model whose one output is the last hidden state."""
    import openvino as ov
    import torch

    auto_model = transformer.auto_model

    class _LastHidden(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.inner = auto_model

        def forward(self, input_ids: torch.Tensor, attention_mask: torch.Tensor) -> torch.Tensor:
            return self.inner(input_ids=input_ids, attention_mask=attention_mask, return_dict=True).last_hidden_state

    example = {
        "input_ids": torch.ones((2, 16), dtype=torch.int64),
        "attention_mask": torch.ones((2, 16), dtype=torch.int64),
    }
    shapes = [ov.PartialShape([-1, -1]), ov.PartialShape([-1, -1])]
    with torch.no_grad():
        model = ov.convert_model(_LastHidden().eval(), example_input=example, input=list(zip(_INPUTS, shapes, strict=True)))
    compress_weights_int8(model)
    return model


def _save_atomically(model: Any, target: Path) -> None:  # noqa: ANN401
    import openvino as ov

    target.parent.mkdir(parents=True, exist_ok=True)
    # Written beside the target and renamed, so a crash mid-write never leaves a half model to be loaded later.
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        ov.save_model(model, str(staged), compress_to_fp16=False)
        os.replace(staged.with_suffix(".bin"), target.with_suffix(".bin"))
        os.replace(staged, target)


def build_or_load(
    transformer: Any,  # noqa: ANN401
    model_name: str,
    cache_root: Path,
    *,
    prebuilt: Path | None = None,
) -> tuple[Any, Path]:
    """The OpenVINO model for ``transformer`` and where it lives on disk.

    ``prebuilt`` is a file the model's repository ships (already int8); it is used as it is.
    """
    import openvino as ov

    core = ov.Core()
    if prebuilt is not None:
        return core.read_model(str(prebuilt)), prebuilt
    key = _sha(model_name, _weights_digest(transformer.auto_model), OPENVINO_BUILD_VERSION)
    target = cache_root / model_name.replace("/", "--") / key / "model_int8w.xml"
    if target.exists() and target.with_suffix(".bin").exists():
        return core.read_model(str(target)), target
    model = _convert(transformer)
    _save_atomically(model, target)
    (target.parent / "build.json").write_text(
        json.dumps({"model": model_name, "build": OPENVINO_BUILD_VERSION, "runtime": RUNTIME_NAME})
    )
    return core.read_model(str(target)), target


def attach_openvino(
    st_model: Any,  # noqa: ANN401
    model_name: str,
    cache_root: Path,
    *,
    threads: int,
    prebuilt: Path | None = None,
    build: Callable[..., tuple[Any, Path]] = build_or_load,
) -> OpenVinoAttachment:
    """Make ``st_model``'s transformer run on OpenVINO with int8 weights; raises ``OpenVinoUnavailable``.

    On failure nothing changes: the model keeps running on torch.
    """
    try:
        import openvino as ov
        import torch
    except ImportError as exc:
        raise OpenVinoUnavailable("openvino is not installed") from exc
    transformer = st_model[0]
    if not hasattr(transformer, "auto_model"):
        raise OpenVinoUnavailable("the model's first module is not a transformer")
    try:
        model, path = build(transformer, model_name, cache_root, prebuilt=prebuilt)
        compiled = ov.Core().compile_model(
            model,
            "CPU",
            {"INFERENCE_NUM_THREADS": str(max(1, threads)), "PERFORMANCE_HINT": "LATENCY"},
        )
    except Exception as exc:
        raise OpenVinoUnavailable(f"building the OpenVINO model failed: {type(exc).__name__}") from exc
    names = {port.get_any_name() for port in compiled.inputs}
    output_name = getattr(transformer, "module_output_name", None) or "token_embeddings"

    def forward(features: dict[str, Any], **_: Any) -> dict[str, Any]:  # noqa: ANN401
        inputs = {name: features[name].cpu().numpy() for name in _INPUTS if name in names}
        # An infer request is not safe to share between threads: each call takes its own.
        hidden = compiled.create_infer_request().infer(inputs)[0]
        features[output_name] = torch.from_numpy(hidden.copy())
        return features

    transformer.forward = forward
    # The torch weights are no longer read: release them, keep the config the tokenizer and pooling read.
    with torch.no_grad():
        for param in transformer.auto_model.parameters():
            param.data = torch.empty(0, dtype=param.dtype)
    return OpenVinoAttachment(runtime=RUNTIME_NAME, model_path=path, threads=max(1, threads))
