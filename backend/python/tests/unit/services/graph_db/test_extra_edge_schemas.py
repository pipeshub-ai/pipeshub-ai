"""Edge collections a build adds through ``app.edition.extra_edge_schemas`` join the shared edge schema registry and the
edge collections ArangoDB creates; with the default (none) both stay what they are."""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app import edition
from app.config.constants.arangodb import CollectionNames
from tests.support.edition_defaults import extra_edge_collections

PY = Path(__file__).resolve().parents[4]

# The edge the probe adds; a build that owned it would hide the addition, so the tests check it is not one of the build's own.
PROBE_EDGE = "extraEdge"
OWNED = f"this build owns {PROBE_EDGE!r}: rename PROBE_EDGE"

PROBE = textwrap.dedent(
    """
    import json
    import sys
    import app.edition as edition
    from app.schema.arango.edges import basic_edge_schema
    EDGE = "__PROBE_EDGE__"
    OWN = edition.extra_edge_schemas()
    EXTRA = {EDGE: basic_edge_schema}
    if sys.argv[1] == "extra":
        edition.extra_edge_schemas = lambda: {**OWN, **EXTRA}
    elif sys.argv[1] == "clash":
        edition.extra_edge_schemas = lambda: {**OWN, **EXTRA, sys.argv[2]: basic_edge_schema}
    from app.schema import node_schema_registry as registry
    from app.services.graph_db.arango import arango_http_provider as arango
    json.dump(
        {
            "registry": registry.get_edge_schema(EDGE) is not None,
            "collections": EDGE in [name for name, _ in arango.EDGE_COLLECTIONS],
            "count": len(arango.EDGE_COLLECTIONS),
        },
        sys.stdout,
    )
    """
).replace("__PROBE_EDGE__", PROBE_EDGE)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", PROBE, *args], cwd=PY, capture_output=True, text=True, timeout=300)


def _probe(mode: str) -> dict:
    import json

    done = _run(mode)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.splitlines()[-1])


def test_the_default_adds_no_edge_collection() -> None:
    assert set(edition.extra_edge_schemas()) == extra_edge_collections()
    assert PROBE_EDGE not in extra_edge_collections(), OWNED
    base = _probe("none")
    assert base["registry"] is False
    assert base["collections"] is False


def test_an_added_edge_collection_joins_the_registry_and_the_collections_ensure_schema_creates() -> None:
    assert PROBE_EDGE not in extra_edge_collections(), OWNED
    base, extra = _probe("none"), _probe("extra")
    assert extra["registry"] is True
    assert extra["collections"] is True
    assert extra["count"] == base["count"] + 1


@pytest.mark.parametrize("built_in", [CollectionNames.PERMISSION.value, CollectionNames.MEMBER_OF.value])
def test_an_added_edge_collection_that_names_a_built_in_one_is_refused_at_import(built_in: str) -> None:
    done = _run("clash", built_in)
    assert done.returncode != 0
    assert f"extra_edge_schemas() names built-in edge collections: {built_in}" in done.stderr
