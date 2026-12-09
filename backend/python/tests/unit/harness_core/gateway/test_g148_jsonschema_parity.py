"""The gateway keeps a copy of jsonschema's 2020-12 evaluated-keys walk (``rust_patterns._evaluated_keys``) so that
``unevaluatedProperties`` matches ``patternProperties`` keys with the same engine as everything else. This file
holds that copy to jsonschema: it fails loudly when jsonschema changes what was copied, and compares the gateway's
verdicts with stock jsonschema's on random schemas, in 2020-12 and in 2019-09 (which keeps the stock keyword).
"""

from __future__ import annotations

import hashlib
import inspect
from typing import TYPE_CHECKING, Any, cast

import pytest
import referencing.jsonschema as referencing_jsonschema
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from jsonschema import (
    Draft7Validator,
    Draft201909Validator,
    Draft202012Validator,
    _keywords,
    _legacy_keywords,
    _utils,
)
from jsonschema.validators import validator_for

from harness_core.gateway.arguments import ArgumentCheck
from harness_core.gateway.rust_patterns import with_rust_patterns

if TYPE_CHECKING:
    from collections.abc import Callable

# jsonschema 4.26.0. A change in any of these means the copy in rust_patterns._evaluated_keys (and the choice of
# which drafts it replaces) must be looked at again: re-sync it, then update the hash.
_PINNED = {
    "_utils.find_evaluated_property_keys_by_schema": (
        _utils.find_evaluated_property_keys_by_schema,
        "fe1e0b232f7b2709ad35d46445f23dee785e6998c1570e168a5ab93dcf0b3350",
    ),
    "_legacy_keywords.find_evaluated_property_keys_by_schema": (
        _legacy_keywords.find_evaluated_property_keys_by_schema,
        "16f0e54ce87ffb770d23874772c4450370cc93b48cdd203d90fe71caf94b570e",
    ),
    "_utils.extras_msg": (
        _utils.extras_msg,
        "91eee8621bc185cb9769debf358e58e26b63d7c061b958a4f168df6cc17648b7",
    ),
    "_utils.is_valid": (
        _utils.is_valid,
        "1a68a5aa2a7286398f8e15499b2182553c37c2f9bac7b7058fa415c9c9cd6197",
    ),
    "_keywords.pattern": (
        _keywords.pattern,
        "ff726169b8850b7c6e6d1a02fd0b6deff046f2ff0be6cac97b7466674d2846f6",
    ),
    "_keywords.patternProperties": (
        _keywords.patternProperties,
        "2e7ed22d6372bca65b1cbde28edde8bc955bc9cd49120eb7a73c3b28e78e9ea5",
    ),
    "_keywords.additionalProperties": (
        _keywords.additionalProperties,
        "500c00dac931d1a62a4b421ce0a5740ca0641844521be170360577daced573fc",
    ),
    "_keywords.unevaluatedProperties": (
        _keywords.unevaluatedProperties,
        "a75c277fb1e10c7088853648beb252b5eae9260311ea503e0bbe8d20d11eeec3",
    ),
    "_legacy_keywords.unevaluatedProperties_draft2019": (
        _legacy_keywords.unevaluatedProperties_draft2019,
        "79d5b04a263eff91fbb25005990e3acdc310b765b6bd1896f99040ee027982b8",
    ),
    "Validator.evolve": (
        Draft202012Validator.evolve,
        "954b12e7220fd537c80e000204016ab29182e5a95f5227e69b45bad5154fc291",
    ),
    # What the reference walk in arguments.py copies from the libraries: the drafts whose `$ref` ignores its siblings,
    # and the heuristic by which a draft-07 `dependencies` map yields its schemas.
    "_legacy_keywords.ignore_ref_siblings": (
        _legacy_keywords.ignore_ref_siblings,
        "e74683acd6f8b08241988392d9f1a2a5cb4027a69e59b00858ae5d2dd7089ddd",
    ),
    "referencing.jsonschema._subresources_of_with_crazy_items_dependencies": (
        referencing_jsonschema._subresources_of_with_crazy_items_dependencies,
        "c88611a5aba2272d77988ce6709c288fbecbaefa1010b0a42ad7fe66a6b0f5ec",
    ),
}


@pytest.mark.parametrize("name", sorted(_PINNED))
def test_the_jsonschema_helpers_the_gateway_copied_have_not_changed(name: str) -> None:
    function, expected = _PINNED[name]
    actual = hashlib.sha256(inspect.getsource(function).encode()).hexdigest()
    assert actual == expected, (
        f"jsonschema changed {name}: re-sync the copy in rust_patterns (_evaluated_keys, _pattern, _pattern_properties, _additional_properties, _unevaluated_properties), then update the hash"
    )


def test_the_keywords_the_gateway_replaces_are_the_ones_it_was_written_against() -> (
    None
):
    assert (
        Draft202012Validator.VALIDATORS["unevaluatedProperties"]
        is _keywords.unevaluatedProperties
    )
    assert (
        Draft201909Validator.VALIDATORS["unevaluatedProperties"]
        is _legacy_keywords.unevaluatedProperties_draft2019
    )
    assert "unevaluatedProperties" not in Draft7Validator.VALIDATORS
    for draft in (Draft7Validator, Draft201909Validator, Draft202012Validator):
        assert draft.VALIDATORS["pattern"] is _keywords.pattern
        assert draft.VALIDATORS["patternProperties"] is _keywords.patternProperties
        assert (
            draft.VALIDATORS["additionalProperties"] is _keywords.additionalProperties
        )


def test_each_draft_gets_the_copy_of_the_walk_that_matches_its_own() -> None:
    from harness_core.gateway import rust_patterns

    assert (
        with_rust_patterns(Draft201909Validator).VALIDATORS["unevaluatedProperties"]
        is rust_patterns._unevaluated_properties_2019  # pyright: ignore[reportPrivateUsage]
    )
    assert (
        with_rust_patterns(Draft202012Validator).VALIDATORS["unevaluatedProperties"]
        is rust_patterns._unevaluated_properties  # pyright: ignore[reportPrivateUsage]
    )
    assert "unevaluatedProperties" not in with_rust_patterns(Draft7Validator).VALIDATORS


def _verdict(document: dict[str, Any], instance: dict[str, Any]) -> bool:
    return ArgumentCheck().check("tool", document, instance) == ()


def test_draft_2019_09_follows_recursive_ref_as_stock_does() -> None:
    document = {
        "$schema": "https://json-schema.org/draft/2019-09/schema",
        "type": "object",
        "properties": {
            "a": {},
            "n": {"$recursiveRef": "#", "unevaluatedProperties": False},
        },
    }
    instance = {"n": {"a": 1}}
    stock = Draft201909Validator(document).is_valid(instance)
    assert stock is True
    assert _verdict(document, instance) is stock


def test_draft_2019_09_additional_properties_in_an_all_of_agrees_with_stock() -> None:
    document = {
        "$schema": "https://json-schema.org/draft/2019-09/schema",
        "type": "object",
        "allOf": [{"additionalProperties": {"type": "integer"}}],
        "unevaluatedProperties": False,
    }
    for instance in ({"q": 1}, {"q": "s"}, {}):
        assert _verdict(document, instance) is Draft201909Validator(document).is_valid(
            instance
        )


_KEYS = ["a", "b", "k1", "k2", "z"]
_PATTERNS = [
    "^k",
    "1",
    "^[ab]",
    "z",
]  # patterns on which Python's re and the Rust engine agree
_LEAF = st.sampled_from([{}, {"type": "integer"}, {"type": "string"}, True, False])


def _node(child: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
    return st.fixed_dictionaries(
        {},
        optional={
            "properties": st.dictionaries(st.sampled_from(_KEYS), child, max_size=2),
            "patternProperties": st.dictionaries(
                st.sampled_from(_PATTERNS), child, max_size=2
            ),
            "additionalProperties": child,
            "unevaluatedProperties": st.one_of(child, st.just(False)),
            "allOf": st.lists(child, max_size=2),
            "anyOf": st.lists(child, min_size=1, max_size=2),
            "oneOf": st.lists(child, min_size=1, max_size=2),
            "if": child,
            "then": child,
            "else": child,
            "not": child,
            "dependentSchemas": st.dictionaries(
                st.sampled_from(_KEYS), child, max_size=1
            ),
            "$ref": st.just("#/$defs/d"),
            "required": st.lists(st.sampled_from(_KEYS), max_size=2, unique=True),
        },
    )


_SCHEMA = st.recursive(_LEAF, _node, max_leaves=8)
_INSTANCE = st.dictionaries(
    st.sampled_from(_KEYS),
    st.one_of(
        st.integers(0, 2),
        st.just("s"),
        st.dictionaries(st.sampled_from(_KEYS), st.integers(0, 1), max_size=2),
    ),
    max_size=4,
)


def _outcome(call: Callable[[], object]) -> object:
    try:
        return call()
    except RecursionError:
        return "recursion"
    except Exception as error:
        return type(error).__name__


@pytest.mark.parametrize(
    "draft", [Draft202012Validator, Draft201909Validator], ids=["2020-12", "2019-09"]
)
def test_random_schemas_get_the_same_verdict_as_stock_jsonschema(
    draft: type[Draft202012Validator] | type[Draft201909Validator],
) -> None:
    @settings(
        max_examples=120,
        derandomize=True,
        deadline=None,
        database=None,
        suppress_health_check=[
            HealthCheck.too_slow,
            HealthCheck.filter_too_much,
            HealthCheck.data_too_large,
        ],
    )
    @given(_SCHEMA, st.recursive(_LEAF, _node, max_leaves=4), _INSTANCE)
    def run(schema: object, definition: object, instance: dict[str, Any]) -> None:
        if isinstance(schema, bool):
            return
        document = {
            "$schema": draft.META_SCHEMA["$schema"],
            **cast("dict[str, Any]", schema),
            "$defs": {"d": definition},
        }
        stock = _outcome(lambda: draft(document).is_valid(instance))
        ours = _outcome(lambda: with_rust_patterns(draft)(document).is_valid(instance))
        assert ours == stock, (document, instance)

    run()


def test_draft_2019_09_matches_a_rust_only_pattern_property_without_raising() -> None:
    """Python's ``re`` rejects ``\\p{L}``; the stock 2019-09 walk would raise ``re.error`` out of the gateway."""
    document = {
        "$schema": "https://json-schema.org/draft/2019-09/schema",
        "type": "object",
        "patternProperties": {"\\p{L}": {"type": "string"}},
        "unevaluatedProperties": False,
    }
    assert _verdict(document, {"a": "x"}) is True
    assert _verdict(document, {"1": "x"}) is False
    assert _verdict(document, {"a": 1}) is False


_DRAFT_7 = "http://json-schema.org/draft-07/schema#"


@pytest.mark.parametrize(
    "document",
    [
        # 2020-12 keywords below a draft-07 root are not keywords there.
        {
            "$schema": _DRAFT_7,
            "type": "object",
            "properties": {"x": {"$dynamicRef": "#nope", "type": "string"}},
        },
        # draft-07 ignores every sibling of a `$ref`.
        {
            "$schema": _DRAFT_7,
            "definitions": {"s": {"type": "object"}},
            "$ref": "#/definitions/s",
            "properties": {"q": {"$ref": "#/nope"}},
        },
        # a 2020-12 root that embeds a draft-07 resource
        {
            "type": "object",
            "properties": {"r": {"$ref": "http://example.test/d7"}},
            "$defs": {
                "d7": {
                    "$id": "http://example.test/d7",
                    "$schema": _DRAFT_7,
                    "properties": {"x": {"$dynamicRef": "#nope", "type": "string"}},
                }
            },
        },
    ],
)
def test_keywords_are_read_by_the_draft_of_the_resource_they_sit_in(
    document: dict[str, Any],
) -> None:
    for instance in ({}, {"x": "s"}, {"r": {"x": "s"}}):
        stock = validator_for(document)(document).is_valid(instance)
        ours = _verdict(document, instance)
        assert stock is not True or ours is True, (document, instance)
