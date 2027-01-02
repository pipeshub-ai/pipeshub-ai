"""Every Linear operation the connector sends validates against a pinned copy of Linear's published SDL.

Linear removes fields from its public schema without a deprecation step (``Project.leadTeamId`` went in
linear/linear#1333). A selection of a field the schema no longer has fails the whole query with "Cannot query
field", so the check runs on the operations exactly as they are sent: each with the fragments it names.
The pinned file and where it came from: ``spec/SOURCE.json``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from functools import cache
from pathlib import Path

import pytest
from graphql import GraphQLSchema, build_schema, parse, validate

from app.sources.client.linear.graphql_op import LinearGraphQLOperations

SPEC_DIR = Path(__file__).parent / "spec"
SDL_FILE = SPEC_DIR / "schema.graphql.gz"


def _sdl_text() -> str:
    return gzip.decompress(SDL_FILE.read_bytes()).decode("utf-8")


@cache
def _schema() -> GraphQLSchema:
    return build_schema(_sdl_text())


OPERATIONS = [
    *(("query", name) for name in LinearGraphQLOperations.QUERIES),
    *(("mutation", name) for name in LinearGraphQLOperations.MUTATIONS),
]


def test_the_pinned_sdl_is_the_one_its_source_names() -> None:
    source = json.loads((SPEC_DIR / "SOURCE.json").read_text())[SDL_FILE.name]
    assert hashlib.sha256(_sdl_text().encode("utf-8")).hexdigest() == source["sha256_uncompressed"]
    assert source["commit"] in source["url"]


@pytest.mark.parametrize(("kind", "name"), OPERATIONS, ids=[f"{k}:{n}" for k, n in OPERATIONS])
def test_the_operation_validates_against_linears_schema(kind: str, name: str) -> None:
    document = parse(LinearGraphQLOperations.get_operation_with_fragments(kind, name))
    assert [error.message for error in validate(_schema(), document)] == []


def test_every_fragment_is_checked_through_an_operation() -> None:
    """A fragment no operation names would escape the check above."""
    named = {
        fragment
        for operations in (LinearGraphQLOperations.QUERIES, LinearGraphQLOperations.MUTATIONS)
        for operation in operations.values()
        for fragment in operation.get("fragments", [])
    }
    assert set(LinearGraphQLOperations.FRAGMENTS) <= named
