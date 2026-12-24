"""Every node type and field name a language's config and handlers use exists in its grammar (CG11).

A grammar upgrade that renames a node type or field raises nothing: the config just stops matching, and the
language quietly loses blocks or facts. CI installs the grammars from the lock, so this pins the locked versions.
"""
import dataclasses

import pytest

from app.modules.parsers.code_parser.engine import _get_parser
from app.modules.parsers.code_parser.lang_config import (
    _ATTACHED_DEFAULT,
    LANGUAGES,
    LanguageConfig,
)
from app.modules.parsers.code_parser.languages import c_family, csharp, php, ruby, rust

_DEFAULTS = {f.name: (f.default_factory() if f.default_factory is not dataclasses.MISSING else f.default)
             for f in dataclasses.fields(LanguageConfig)}
# frozenset fields that hold something other than node types.
_NOT_NODE_TYPES = {"extensions", "container_kinds", "method_container_kinds"}
_NODE_TUPLES = ("name_fallback_child_types", "body_fallback_child_types")
_FIELD_NAMES = ("call_function_field", "call_name_field", "accessor_property_field", "accessor_object_field",
                "name_field", "body_field")
# shortcut: only the handler modules' module-level node-type sets are checked, not literals inside functions or
# engine.py's core handlers; add a set here when a handler gains one.
_HANDLER_NODE_TYPES = {
    "c": (c_family._NAMES, c_family._CONDITIONALS),
    "cpp": (c_family._NAMES, c_family._CONDITIONALS, c_family._BASE_TYPES, c_family._SPECIFIERS, c_family._TYPED,
            c_family._EVALUATED),
    "csharp": (csharp._NAME_TYPES,),
    "php": (php._NAMES,),
    "ruby": (ruby._NAMES,),
    "rust": (rust._PATHS, rust._ITEM_SCOPES, rust._MEMBER_LISTS),
}
# Configured today and absent from the locked grammar, so they never match. Pinned rather than deleted: removing
# one changes no parse, and the language PR that next touches the config should decide (CG11 IMPL-NOTES).
# Found on main 7e5ddae54f with the locked grammars; the same under the older tree-sitter 0.25.2 venv.
KNOWN_ABSENT = frozenset({
    ("csharp", "node", "record_struct_declaration"),
    ("javascript", "node", "public_field_definition"),  # javascript 0.25 calls it field_definition
    ("typescript", "node", "field_definition"),        # typescript 0.23 calls it public_field_definition
    ("tsx", "node", "field_definition"),
    ("kotlin", "node", "import_header"),               # kotlin 1.1 has `import` only
    ("kotlin", "node", "simple_identifier"),           # kotlin 1.1 names with `identifier`
    ("kotlin", "node", "type_identifier"),
    # Default fields these grammars lack, legitimately: `body` is found by body_fallback_child_types; `function`
    # is the generic callee's first try, and call_name_field (java, groovy, lua, ruby) or the first-child
    # fallback (dart, kotlin, swift) names the callee instead.
    ("kotlin", "field", "body"),
    *((lang, "field", "function") for lang in ("dart", "groovy", "java", "kotlin", "lua", "ruby", "swift")),
})


def _node_types(cfg: LanguageConfig) -> set[str]:
    out: set[str] = set()
    for f in dataclasses.fields(cfg):
        value = getattr(cfg, f.name)
        if value == _DEFAULTS[f.name]:
            continue  # a shared default lists names for several grammars at once
        if isinstance(value, frozenset) and f.name not in _NOT_NODE_TYPES:
            out |= value - _ATTACHED_DEFAULT if f.name == "attached_types" else value
    for name in _NODE_TUPLES:
        if getattr(cfg, name) != _DEFAULTS[name]:
            out.update(getattr(cfg, name))
    out.update(cfg.construction_contexts, cfg.name_field_overrides)
    for group in _HANDLER_NODE_TYPES.get(cfg.name, ()):
        out.update(group)
    return out


def _field_names(cfg: LanguageConfig) -> set[str]:
    # Defaults too: a single-string default names one field, so a grammar that renamed `name` must fail here.
    out = {getattr(cfg, n) for n in _FIELD_NAMES if getattr(cfg, n)}
    return out | set(cfg.call_receiver_fields) | set(cfg.name_field_overrides.values())


@pytest.mark.parametrize("name", sorted(LANGUAGES))
def test_every_node_type_and_field_a_language_names_is_in_its_grammar(name: str) -> None:
    cfg = LANGUAGES[name]
    grammar = _get_parser(cfg).language
    missing = {(name, "node", n) for n in _node_types(cfg) if grammar.id_for_node_kind(n, True) is None}
    missing |= {(name, "field", n) for n in _field_names(cfg) if grammar.field_id_for_name(n) is None}
    assert missing <= KNOWN_ABSENT, f"not in the installed grammar: {sorted(missing - KNOWN_ABSENT)}"


def test_the_known_absent_list_holds_nothing_that_now_exists() -> None:
    """A name that the grammar has again (or that left the config) comes off the list."""
    stale = set()
    for name, kind, n in KNOWN_ABSENT:
        cfg = LANGUAGES[name]
        grammar = _get_parser(cfg).language
        used = _node_types(cfg) if kind == "node" else _field_names(cfg)
        found = grammar.id_for_node_kind(n, True) if kind == "node" else grammar.field_id_for_name(n)
        if n not in used or found is not None:
            stale.add((name, kind, n))
    assert not stale
