"""Every code-graph setting the code reads is passed through by each deployment (O-12).

CODE_EDGE_BUILD_RECONCILE_INTERVAL_SECONDS was documented in env.template and
had no effect in Docker Compose: the service lists its variables one by one.
"""
import pathlib

import pytest

from app.utils.env_config import env_int

ROOT = pathlib.Path(__file__).resolve().parents[6]
KNOBS = [
    "CODE_EDGE_BUILD_RECONCILE_INTERVAL_SECONDS", "CODE_EDGE_FULL_REBUILD_INTERVAL_SECONDS",
    "CODE_EDGE_BUILD_MAX_CONCURRENT", "CODE_EDGE_BUILD_MAX_PER_ORG", "CODE_GRAPH_SCRATCH_DIR",
    "CODE_EDGE_BUILD_MAX_FAILURES", "PARSE_MAX_ORG_SHARE", "CODE_GRAPH_ENABLED",
    "CODE_GRAPH_BACKFILL", "PIPESHUB_DATA_DIR",
]
FILES = [
    "deployment/docker-compose/docker-compose.yml",
    # The env list is one shared helper, included by the app and parsing pods.
    "deployment/helm/pipeshub-ai/templates/_helpers.tpl",
    "deployment/docker-compose/env.template",
]


@pytest.mark.parametrize("path", FILES)
def test_each_deployment_passes_every_knob(path: str) -> None:
    text = (ROOT / path).read_text()
    assert [k for k in KNOBS if k not in text] == []


def test_an_empty_value_from_compose_means_the_default(monkeypatch) -> None:
    """Compose passes `${X:-}` as an empty string, which int() would reject at import."""
    monkeypatch.setenv("CODE_EDGE_BUILD_MAX_CONCURRENT", "")
    assert env_int("CODE_EDGE_BUILD_MAX_CONCURRENT", 2) == 2


def test_the_scratch_directory_resolves_to_the_data_volume_each_deployment_mounts(monkeypatch, tmp_path) -> None:
    """Without it the scratch file lands in the container's writable layer, which Kubernetes counts as ephemeral storage
    (G-43). Both deployments name the data volume's mount point as PIPESHUB_DATA_DIR, and the code reads it."""
    from app.modules.code_graph.symbol_store import scratch_dir

    compose = (ROOT / "deployment/docker-compose/docker-compose.yml").read_text()
    assert "PIPESHUB_DATA_DIR=${PIPESHUB_DATA_DIR:-/data/pipeshub}" in compose and "pipeshub_data:/data/pipeshub" in compose
    helm = (ROOT / "deployment/helm/pipeshub-ai/templates/_helpers.tpl").read_text()
    assert "name: PIPESHUB_DATA_DIR" in helm and "/data/pipeshub" in helm
    assert "mountPath: /data/pipeshub" in (ROOT / "deployment/helm/pipeshub-ai/templates/deployment.yaml").read_text()
    monkeypatch.delenv("CODE_GRAPH_SCRATCH_DIR", raising=False)
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(tmp_path))
    assert scratch_dir() == str(tmp_path / "code-graph-scratch")


def test_every_compose_file_that_mounts_the_data_volume_sets_the_data_dir() -> None:
    """QA-G43-20: scratch in the writable layer on the files that did not say where the volume is."""
    import re
    missing = []
    for path in (ROOT / "deployment" / "docker-compose").rglob("*.yml"):
        text = path.read_text()
        if "pipeshub_data:/data/pipeshub" in text and not re.search(r"PIPESHUB_DATA_DIR[=:]", text):
            missing.append(str(path.relative_to(ROOT)))
    assert missing == []


def test_the_helm_volume_is_sized_from_the_scratch_formula() -> None:
    pvc = (ROOT / "deployment/helm/pipeshub-ai/templates/pvc.yaml").read_text()
    values = (ROOT / "deployment/helm/pipeshub-ai/values.yaml").read_text()
    assert "mul $blocks 3250" in pvc and "codeGraph" in values and "maxBlocks" in values
    from app.modules.code_graph import bounded_build
    assert int(bounded_build._SCRATCH_PER_BLOCK * bounded_build._DISK_HEADROOM) == 3250       # the chart's per-block bytes
