"""The image starts Node with no flag its Node refuses.

Node 24 makes AsyncLocalStorage use the async context frame by default and refuses
``--experimental-async-context-frame`` ("node: bad option"); an image on Node 24 that passed it never started Node
(the R51-COMPAT upgrade lane, after the Node 24 images of SYNCMAIN-1114).
"""

import pathlib
import re

import pytest

from tests.unit.deployment.test_process_monitor_harness_switch import _started

ROOT = pathlib.Path(__file__).resolve().parents[5]


def test_the_image_starts_node_without_a_flag_its_node_refuses() -> None:
    major = re.search(r"^FROM node:(\d+)", (ROOT / "Dockerfile").read_text(), re.M)
    assert major, "the Dockerfile names no Node image"
    launch = re.search(r"^\s*node (.*)dist/index\.js &$", (ROOT / "deployment/process_monitor.sh").read_text(), re.M)
    assert launch, "process_monitor.sh starts no Node"
    if int(major.group(1)) >= 24:
        assert "--experimental-async-context-frame" not in launch.group(1).split()


@pytest.mark.parametrize(("setting", "entry", "warns"), [
    (None, "index", False), ("", "index", False), ("1", "index", False), ("2", "cluster", False), ("8", "cluster", False),
    ("0", "index", True), ("9", "index", True), ("two", "index", True),
])
def test_nodejs_workers_starts_that_many_api_processes(
    tmp_path: pathlib.Path, setting: str | None, entry: str, warns: bool,
) -> None:
    """Several processes only for a count that makes sense; anything else runs the one process, and says so."""
    started = _started(tmp_path, {} if setting is None else {"NODEJS_WORKERS": setting})
    assert re.findall(r"^START node dist/(\w+)\.js$", started, re.M) == [entry]
    assert ("NODEJS_WORKERS=" in (tmp_path / "monitor.out").read_text()) is warns


def test_every_compose_file_that_starts_the_image_passes_nodejs_workers_on() -> None:
    folder = ROOT / "deployment/docker-compose"
    # Not hot-reload/: its files start the API with dev_process_monitor.sh, which runs one process.
    texts = {f.name: f.read_text(encoding="utf-8") for f in (*folder.glob("*.yml"), *folder.glob("beta/*.yml"))}
    app = {name for name, text in texts.items() if "- QUERY_UVICORN_WORKERS=" in text}
    assert "docker-compose.yml" in app
    assert {name for name in app if "- NODEJS_WORKERS=${NODEJS_WORKERS:-}\n" not in texts[name]} == set()
