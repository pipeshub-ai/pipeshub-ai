"""EMBEDDING_SERVER_RUNTIME: OpenVINO means int8 weights, decided without the torch probe, and never with fp32."""

import pytest

from app.utils import embedding_precision as ep
from app.utils.embedding_precision import (
    FP32,
    INT8,
    PrecisionSelector,
    ProbeResult,
    requested_runtime,
)


def _never() -> ProbeResult:
    raise AssertionError("the torch int8 probe must not run for OpenVINO")


@pytest.mark.parametrize(("raw", "expected"), [(None, "torch"), ("", "torch"), ("torch", "torch"), (" OpenVINO ", "openvino")])
def test_runtime_values(raw, expected, monkeypatch) -> None:
    monkeypatch.delenv(ep.PRECISION_ENV, raising=False)
    if raw is None:
        monkeypatch.delenv(ep.RUNTIME_ENV, raising=False)
    else:
        monkeypatch.setenv(ep.RUNTIME_ENV, raw)
    assert requested_runtime() == expected


def test_an_unknown_runtime_is_refused(monkeypatch) -> None:
    monkeypatch.setenv(ep.RUNTIME_ENV, "onnx")
    with pytest.raises(ValueError, match="EMBEDDING_SERVER_RUNTIME"):
        requested_runtime()


def test_openvino_with_fp32_is_refused(monkeypatch) -> None:
    monkeypatch.setenv(ep.RUNTIME_ENV, "openvino")
    monkeypatch.setenv(ep.PRECISION_ENV, "fp32")
    with pytest.raises(ValueError, match="fp32"):
        requested_runtime()


def test_openvino_decides_int8_without_the_probe(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(ep.RUNTIME_ENV, "openvino")
    selector = PrecisionSelector(
        state_path=tmp_path / "s.json", quantizer_version="1", request="auto", memtotal=64 * 1024**3, probe=_never,
    )
    decision = selector.decide()
    assert decision.precision == INT8 and decision.intent == INT8
    assert "openvino" in decision.reason
    assert selector.intent() == INT8


def test_openvino_on_a_gpu_device_stays_fp32(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(ep.RUNTIME_ENV, "openvino")
    selector = PrecisionSelector(state_path=tmp_path / "s.json", quantizer_version="1", request="auto", probe=_never)
    assert selector.decide("cuda").precision == FP32


def test_without_the_setting_nothing_changes(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(ep.RUNTIME_ENV, raising=False)
    selector = PrecisionSelector(
        state_path=tmp_path / "s.json", quantizer_version="1", request="auto", memtotal=64 * 1024**3, probe=_never,
    )
    assert selector.decide().precision == FP32
    assert selector.intent() == FP32
