"""The set of Cypher texts PipesHub can send is closed and small.

Neo4j keeps parser cache entries per distinct statement text for the life of the process and has no bound for them, so a value
written into a statement's text (an offset, an id, a literal, an unclamped depth) is a leak. Checks:
1. static (tests/support/query_vocabulary.py): a value inside quotes, after SKIP/LIMIT/OFFSET, in a path length that is not clamped,
   or an expression that names a value, fails the build. A fragment from a closed set (a label, an index hint, text a ``_cypher_*``
   helper builds) that is not listed yet is reported as a warning: the listing is a review record, and requiring it fails every
   pull request that adds a label, depending on which lands first.
2. dynamic: the same call with other ids, emails, orgs, list lengths and page sizes sends the same texts; the depth-taking
   statements send one text for every depth above the ceiling.
3. the clamp helper itself.
"""

from __future__ import annotations

import ast
import contextlib
import os
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.common.query_shape import MAX_HOPS, clamp_hops
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support import query_vocabulary

if TYPE_CHECKING:
    from pathlib import Path


# The scan of the real graph store modules proves each callee and caller across the whole application: about 45 s, mostly parsing. It runs in
# the neo4j-memory workflow on pull requests that touch the graph store or this checker, and nightly (PIPESHUB_VOCABULARY_SCAN=1); everywhere
# else the probes below, which are fast, hold the rule. Run it by hand with the variable set.
scan_only = pytest.mark.skipif(os.environ.get("PIPESHUB_VOCABULARY_SCAN") != "1", reason="the whole-application scan runs in the neo4j-memory workflow (PIPESHUB_VOCABULARY_SCAN=1)")


@scan_only
@pytest.mark.timeout(600)
def test_no_value_is_interpolated_into_cypher_text() -> None:
    found = query_vocabulary.violations()
    assert not found, (
        "A value is written into Cypher text, which adds a parser cache entry per distinct value. Pass it as a parameter; a path "
        "length goes through clamp_hops; a fragment or identifier from a closed set is listed with `python -m "
        "tests.support.query_vocabulary --regenerate` after review:\n" + "\n".join(found)
    )


def _violations_of(source: str, tmp_path: Path) -> list[str]:
    # the probe functions get names nothing else in the application uses: a call site is found by name, wherever it is
    source = re.sub(r"\bf\(", "zz_probe(", re.sub(r"\bdef f\(", "def zz_probe(", source)).replace("def g(", "def zz_other(")
    source = re.sub(r"\bg\(", "zz_other(", source)
    (tmp_path / "q.py").write_text(source)
    saved = (query_vocabulary.FILES, query_vocabulary.ROOT, query_vocabulary.LISTING, query_vocabulary.WHOLE_APP)
    query_vocabulary.reset()
    try:
        query_vocabulary.FILES, query_vocabulary.ROOT = ["q.py"], tmp_path
        query_vocabulary.WHOLE_APP = False  # a probe's own source: callers and helpers are looked for in it alone, which keeps the probes fast
        query_vocabulary.LISTING = tmp_path / "none.json"
        (tmp_path / "none.json").write_text("{}")
        return query_vocabulary.violations()
    finally:
        query_vocabulary.FILES, query_vocabulary.ROOT, query_vocabulary.LISTING, query_vocabulary.WHOLE_APP = saved
        query_vocabulary.reset()


# Statement texts that grow with every request value. Each must fail the build whatever the names are called (the first fourteen are the ones
# an independent review found passing a rule that judged by names).
GROWING = {
    "since": 'def f(since):\n    return f"MATCH (r:Records) WHERE r.updatedAtTimestamp > {since} RETURN r"\n',
    "rid": 'def f(rid):\n    return f"MATCH (r:Records) WHERE r.id = {rid!r} RETURN r"\n',
    "cutoff": 'def f(cutoff):\n    return f"MATCH (r) WHERE r.score >= {cutoff} RETURN r"\n',
    "fragment": 'def f(org_id):\n    clause = f"r.orgId = \'{org_id}\'"\n    return f"MATCH (r) WHERE {clause} RETURN r"\n',
    "limit_call": 'def f(n):\n    return f"MATCH (r) RETURN r LIMIT toInteger({n})"\n',
    "skip_plus": 'def f(n):\n    return f"MATCH (r) RETURN r SKIP {n} + 0"\n',
    "exact_len": 'def f(d):\n    return f"MATCH p=(a)-[*{d}]->(b) RETURN p"\n',
    "qpp_exact": 'def f(d):\n    return f"MATCH (a) (()-[:R]->()){{{d}}} (b) RETURN b"\n',
    "lower_bound": 'def f(lo):\n    return f"MATCH p=(a)-[*{lo}..5]->(b) RETURN p"\n',
    "in_list": 'def f(csv):\n    return f"MATCH (r) WHERE r.id IN [{csv}] RETURN r"\n',
    "alias": 'def f(user_id):\n    u = user_id\n    return f"MATCH (r) WHERE r.id = {u} RETURN r"\n',
    "format": 'def f(user_id):\n    return "MATCH (r) WHERE r.id = \'{}\' RETURN r".format(user_id)\n',
    "concat": 'def f(user_id):\n    return "MATCH (r) WHERE r.id = \'" + user_id + "\' RETURN r"\n',
    "attr_bound": 'def f(self):\n    return f"MATCH p=(a)-[*1..{self.depth}]->(b) RETURN p"\n',
    "percent": 'def f(user_id):\n    return "MATCH (r) WHERE r.id = \'%s\' RETURN r" % user_id\n',
    "filters_attr": 'def f(filters):\n    return f"MATCH (n) WHERE n.id = {filters.user_id} RETURN n"\n',
    "a_call_that_binds_by_keyword_passes_a_value": 'def f(key, label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("k", "Record")\n    return f("k", label=user_id)\n',
    "an_explicit_receiver_call_passes_a_value": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return C.f(obj, user_id)\n',
    "explicit_self_call_passes_a_value": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass D(C):\n    def g(self, user_id):\n        self.f("Record")\n        return C.f(self, user_id)\n',
    "class_attribute_receiver_passes_a_value": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return obj.__class__.f(obj, user_id)\n',
    "a_decorator_that_strips_a_keyword": 'def deco(fn):\n    return fn\n\n@deco\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f(user_id, tenant="t")\n',
    "a_decorator_that_injects_a_positional": 'def deco(fn):\n    return fn\n\n@deco\ndef f(ctx, label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("c", "Record")\n    return f(user_id)\n',
    "a_decorator_that_injects_a_keyword": 'def deco(fn):\n    return fn\n\n@deco\ndef f(label, *, extra):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record", extra=1)\n    return f(user_id)\n',
    "the_only_call_does_not_bind": 'def f(key, label):\n    return f"MATCH (n:{label}) RETURN n"\n\nclass Other:\n    def h(self, x):\n        return x.f("k")\n',
    "both_readings_fit_and_one_passes_a_value": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return C.f("Record", user_id)\n',
    "positional_and_keyword_for_one_name": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return C.f("Record", label=user_id)\n',
    "cls_receiver_passes_a_value": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass D:\n    @classmethod\n    def g(cls, user_id):\n        cls.f("Record")\n        return cls.f(cls, user_id)\n',
    "type_of_self_receiver_passes_a_value": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass D:\n    def g(self, user_id):\n        self.f("Record")\n        return type(self).f(self, user_id)\n',
    "a_local_decorator_named_like_a_cache": 'def cache(fn):\n    def wrapper(label, tenant=None):\n        return fn(label)\n    return wrapper\n\n@cache\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f(user_id, tenant="t")\n',
    "a_positional_only_name_in_kwargs_still_binds": 'def f(label, /, **kwargs):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f(user_id, label="ignored")\n',
    "an_underscore_class_receiver": 'class _C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return _C.f(obj, user_id)\n',
    "an_underscore_class_attribute_receiver": 'class _C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, box, user_id):\n    obj.f("Record")\n    return box._C.f(obj, user_id)\n',
    "a_wrapper_that_adds_a_parameter_and_no_reading_fits": 'def deco(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\n@deco\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    return f("Record", user_id)\n',
    "an_override_method_call_that_binds_only_as_an_explicit_receiver": 'from typing import override\n\nclass C:\n    @override\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    return C.f("Record", user_id)\n',
    "a_lowercase_class_alias_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    klass = C\n    obj.f("Record")\n    return klass.f(obj, user_id)\n',
    "a_module_level_wrapper_assignment": 'def deco(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\nzz_probe = deco(zz_probe)\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "an_override_that_is_not_typings": 'from mylib import override\n\nclass C:\n    @override\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return C.f("Record", user_id)\n',
    "a_local_override_wrapper_shadows_typings": 'from typing import override\n\ndef override(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\n@override\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "an_underscore_cls_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return _cls.f(obj, user_id)\n',
    "a_cls_attribute_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, box, user_id):\n    obj.f("Record")\n    return box._cls.f(obj, user_id)\n',
    "a_function_with_kwargs_keeps_every_call": 'def f(label, **kwargs):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f(user_id, label="ignored")\n',
    "a_functools_cache_function_keeps_every_call": 'import functools\n\n@functools.cache\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "an_annotated_rebind": 'def deco(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\nzz_probe: object = deco(zz_probe)\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "a_rebind_through_a_name": 'def deco(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\nwrapped = deco(zz_probe)\nzz_probe = wrapped\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "a_class_alias_of_an_alias": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    klass = C\n    other = klass\n    obj.f("Record")\n    return other.f(obj, user_id)\n',
    "an_import_that_is_rebound": 'from typing import override\noverride = lambda fn: fn\n\n@override\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "an_import_in_a_function_only": 'def unused():\n    from typing import override\n\ndef override(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\n@override\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "a_default_in_the_function_around": 'LABEL = "Record"\n\ndef outer(user_id):\n    LABEL = user_id\n    def f(label=LABEL, /, **kwargs):\n        return f"MATCH (n:{label}) RETURN n"\n    return f()\n',
    "a_rebound_staticmethod": 'def deco(fn):\n    def wrapper(skipped, label):\n        return fn(label)\n    return wrapper\n\nstaticmethod = deco\n\n@staticmethod\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "an_imported_classmethod": 'from helpers import classmethod\n\n@classmethod\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "a_staticmethod_that_is_a_parameter_name": 'def make(staticmethod, user_id):\n    @staticmethod\n    def f(label):\n        return f"MATCH (n:{label}) RETURN n"\n    f("Record")\n    return f("Record", user_id)\n',
    "an_annotated_class_alias": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    klass: type = C\n    other = klass\n    obj.f("Record")\n    return other.f(obj, user_id)\n',
    "a_class_held_in_a_parameter": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, klass, user_id):\n    obj.f("Record")\n    return klass.f(obj, user_id)\n',
    "a_class_held_in_an_attribute": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass D:\n    def g(self, obj, user_id):\n        obj.f("Record")\n        return self.provider_cls.f(obj, user_id)\n',
    "a_class_held_in_an_item": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return REG["c"].f(obj, user_id)\n',
    "a_later_def_of_the_name": 'def f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\n_orig = f\n\ndef f(label, ctx=None):\n    return _orig(label)\n\ndef g(user_id):\n    f("Record")\n    return f(user_id, ctx=1)\n',
    "a_match_capture_binds_staticmethod": 'def deco(fn):\n    def wrapper(*args):\n        return fn(args[-1])\n    return wrapper\n\ndef g(user_id):\n    match deco:\n        case staticmethod:\n            @staticmethod\n            def f(label):\n                return f"MATCH (n:{label}) RETURN n"\n            f("Record")\n            return f("Record", user_id)\n',
    "an_except_name_binds_staticmethod": 'def deco(fn):\n    return fn\n\ndef g(user_id):\n    try:\n        pass\n    except Exception as staticmethod:\n        pass\n    @staticmethod\n    def f(label):\n        return f"MATCH (n:{label}) RETURN n"\n    f("Record")\n    return f("Record", user_id)\n',
    "a_star_import_may_bind_staticmethod": 'from helpers import *\n\n@staticmethod\ndef f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    f("Record")\n    return f("Record", user_id)\n',
    "a_walrus_class_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return (klass := C).f(obj, user_id)\n',
    "a_loop_variable_class_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    for klass in (C,):\n        return klass.f(obj, user_id)\n',
    "a_tuple_unpacked_class_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    _skip, klass = None, C\n    return klass.f(obj, user_id)\n',
    "a_matched_class_receiver": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    match C:\n        case klass:\n            return klass.f(obj, user_id)\n',
    "a_walrus_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return (klass := C).f("Record", user_id)\n',
    "a_loop_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    for klass in (C,):\n        return klass.f("Record", user_id)\n',
    "an_unpacked_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    _skip, klass = None, C\n    return klass.f("Record", user_id)\n',
    "a_matched_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    match C:\n        case klass:\n            return klass.f("Record", user_id)\n',
    "a_sequence_matched_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    match (C,):\n        case [klass]:\n            return klass.f("Record", user_id)\n',
    "a_mapping_matched_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    match {"k": C}:\n        case {"k": klass}:\n            return klass.f("Record", user_id)\n',
    "a_walrus_alias_of_an_alias_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    klass = C\n    other = (x := klass)\n    obj.f("Record")\n    return other.f("Record", user_id)\n',
    "an_imported_class_alias_with_both_readings_fitting": 'from helpers import C as klass\n\nclass C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return klass.f("Record", user_id)\n',
    "a_conditional_class_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass D:\n    pass\n\ndef g(obj, flag, user_id):\n    klass = C if flag else D\n    obj.f("Record")\n    return klass.f("Record", user_id)\n',
    "a_loop_over_a_class_constant_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\nCLASSES = (C,)\n\ndef g(obj, user_id):\n    obj.f("Record")\n    for klass in CLASSES:\n        return klass.f("Record", user_id)\n',
    "a_class_from_a_helper_with_both_readings_fitting": 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef pick():\n    return C\n\ndef g(obj, user_id):\n    klass = pick()\n    obj.f("Record")\n    return klass.f("Record", user_id)\n',
    "a_def_under_a_match_case": 'def f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\n_orig = f\nmatch 1:\n    case 1:\n        def f(label, ctx=None):\n            return _orig(label)\n\ndef g(user_id):\n    f("Record")\n    return f(user_id, ctx=1)\n',
    "a_later_def_in_a_function_body": 'def outer(user_id):\n    def f(label):\n        return f"MATCH (n:{label}) RETURN n"\n    _orig = f\n    def f(label, ctx=None):\n        return _orig(label)\n    f("Record")\n    return f(user_id, ctx=1)\n',
    "a_later_def_in_a_method_body": 'class C:\n    def m(self, user_id):\n        def f(label):\n            return f"MATCH (n:{label}) RETURN n"\n        _orig = f\n        def f(label, ctx=None):\n            return _orig(label)\n        f("Record")\n        return f(user_id, ctx=1)\n',
    "a_later_def_in_a_nested_function_body": 'def outer(user_id):\n    def inner():\n        def f(label):\n            return f"MATCH (n:{label}) RETURN n"\n        _orig = f\n        def f(label, ctx=None):\n            return _orig(label)\n        f("Record")\n        return f(user_id, ctx=1)\n    return inner()\n',
    "a_later_def_in_a_class_inside_a_function": 'def outer(user_id):\n    class K:\n        def f(self, label):\n            return f"MATCH (n:{label}) RETURN n"\n        _orig = f\n        def f(self, label, ctx=None):\n            return _orig(self, label)\n    k = K()\n    k.f("Record")\n    return k.f(user_id, ctx=1)\n',
    "a_lambda_that_rebinds_a_nested_function": 'def outer(user_id):\n    def f(label):\n        return f"MATCH (n:{label}) RETURN n"\n    _orig = f\n    zz_probe = lambda label, ctx=None: _orig(label)\n    f("Record")\n    return f(user_id, ctx=1)\n',
    "a_nested_def_rebound_by_a_module_lambda": 'def outer():\n    def zz_probe(label):\n        return f"MATCH (n:{label}) RETURN n"\n    zz_probe("Record")\n    return zz_probe\n\n_orig = outer()\nzz_probe = lambda label, ctx=None: _orig(label)\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_class_body_rebinds_a_module_def": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\n_orig = zz_probe\n\nclass C:\n    zz_probe = staticmethod(lambda label, ctx=None: _orig(label))\n\ndef zz_other(user_id):\n    zz_probe("Record")\n    return C.zz_probe(user_id, ctx=1)\n',
    "a_nonlocal_rebind": 'def outer(user_id):\n    def zz_probe(label):\n        return f"MATCH (n:{label}) RETURN n"\n    _orig = zz_probe\n    def swap():\n        nonlocal zz_probe\n        zz_probe = lambda label, ctx=None: _orig(label)\n    swap()\n    zz_probe("Record")\n    return zz_probe(user_id, ctx=1)\n',
    "a_global_rebind": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\n_orig = zz_probe\n\ndef swap():\n    global zz_probe\n    zz_probe = lambda label, ctx=None: _orig(label)\n\ndef zz_other(user_id):\n    swap()\n    zz_probe("Record")\n    return zz_probe(user_id, ctx=1)\n',
    "a_class_body_rebinds_a_def_in_a_method": 'class C:\n    def m(self):\n        def zz_probe(label):\n            return f"MATCH (n:{label}) RETURN n"\n        zz_probe("Record")\n        C._orig = staticmethod(zz_probe)\n    zz_probe = staticmethod(lambda label, ctx=None: C._orig(label))\n\ndef zz_other(user_id):\n    return C.zz_probe(user_id, ctx=1)\n',
    "a_nested_def_and_a_module_lambda_called_bare": 'def outer():\n    def zz_probe(label):\n        return f"MATCH (n:{label}) RETURN n"\n    return zz_probe("Record")\n\nzz_probe = lambda label, ctx=None: outer()\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_module_def_and_a_class_body_rebind_called_bare": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\nclass C:\n    zz_probe = staticmethod(lambda label, ctx=None: label)\n\ndef zz_other(user_id):\n    zz_probe("Record")\n    return C.zz_probe(user_id, ctx=1)\n',
    "a_class_in_a_function_rebinds_a_module_def": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\ndef zz_other(user_id):\n    class C:\n        zz_probe = staticmethod(lambda label, ctx=None: _orig(label))\n    return C.zz_probe(user_id, ctx=1)\n',
    "a_module_level_walrus_rebind": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n_ = (zz_probe := lambda label, ctx=None: _orig(label))\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_module_level_match_capture_rebind": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\nmatch (lambda label, ctx=None: _orig(label)):\n    case zz_probe:\n        pass\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_walrus_in_a_decorator": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\ndef deco(f):\n    return f\n\n@(zz_probe := lambda label, ctx=None: _orig(label)).__class__\ndef unrelated():\n    pass\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_walrus_in_a_default": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\ndef unrelated(x=(zz_probe := lambda label, ctx=None: _orig(label))):\n    pass\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_walrus_in_a_class_base": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\nclass K((zz_probe := lambda label, ctx=None: _orig(label)) and object):\n    pass\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_walrus_in_a_match_guard": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\nmatch 1:\n    case 1 if (zz_probe := lambda label, ctx=None: _orig(label)):\n        pass\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_walrus_in_an_except_type": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\ntry:\n    pass\nexcept ((zz_probe := lambda label, ctx=None: _orig(label)) and Exception):\n    pass\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_walrus_in_a_comprehension": 'def zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef zz_seed():\n    return zz_probe("Record")\n\n_orig = zz_probe\n\n_ = [(zz_probe := lambda label, ctx=None: _orig(label)) for _i in range(1)]\n\ndef zz_other(user_id):\n    return zz_probe(user_id, ctx=1)\n',
    "a_caller_passes_a_value": 'def f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(user_id):\n    return f(user_id)\n',
    "one_caller_in_two_is_a_value": 'def f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g(x):\n    f("Record")\n    return f(x)\n',
    "match_capture": 'def f(depth, extra):\n    depth = clamp_hops(depth)\n    match extra:\n        case depth:\n            pass\n    return f"MATCH (a)-[*1..{depth}]->(b) RETURN b"\n',
    "star_capture": 'def f(label, items):\n    label = "Record"\n    match items:\n        case [*label]:\n            pass\n    return f"MATCH (n:{label}) RETURN n"\n',
    "unpacking_a_value": 'def f(row):\n    label, order = row\n    return f"MATCH (n:{label}) RETURN n ORDER BY {order}"\n',
    "iterating_a_value": 'def f(table):\n    return [f"MATCH (n:{label}) SET n.{field} = 1" for _stage, (label, field) in table.items()]\n',
    "list_append": 'def f(ids):\n    parts = []\n    for i in ids:\n        parts.append("n.id = " + i)\n    where = " OR ".join(parts)\n    return f"MATCH (n) WHERE {where} RETURN n"\n',
    "list_extend_join": 'def f(labels):\n    ls = ["Record"]\n    ls.extend(labels)\n    return f"MATCH (n:{\':\'.join(ls)}) RETURN n"\n',
    "aug_in_a_value_loop": 'def f(depth):\n    hops = ""\n    for _ in range(depth):\n        hops += "-[:R]->()"\n    return f"MATCH (a){hops} RETURN a"\n',
    "aug_in_a_while": 'def f(n):\n    s = "(a)"\n    while n > 0:\n        s = s + "-->()"\n        n -= 1\n    return f"MATCH {s} RETURN 1"\n',
    "self_defined_in_no_loop": 'def f(x):\n    s = "a"\n    s = s + x\n    return f"MATCH (n:{s}) RETURN n"\n',
    "runtime_dict": 'CACHE = {}\n\ndef f(k, v):\n    CACHE[k] = v\n    return f"MATCH (n) WHERE n.x = {CACHE[k]} RETURN n"\n',
    "upper_case_list_mutated": 'LABELS = ["A"]\n\ndef register(x):\n    LABELS.append(x)\n\ndef f():\n    return f"MATCH (n:{LABELS[0]}) RETURN n"\n',
    "upper_case_rebound": 'LABEL = "A"\n\ndef set_label(x):\n    global LABEL\n    LABEL = x\n\ndef f():\n    return f"MATCH (n:{LABEL}) RETURN n"\n',
    "upper_case_bound_twice": 'LABEL = "A"\nLABEL = input()\n\ndef f():\n    return f"MATCH (n:{LABEL}) RETURN n"\n',
    "aliased_import_of_an_unknown_constant": 'from nowhere import NO_SUCH_CONSTANT_ANYWHERE as _LABEL\n\ndef f():\n    return f"MATCH (n:{_LABEL}) RETURN n"\n',
    "upper_case_unknown": 'def f():\n    return f"MATCH (n:{SOMETHING_UNDEFINED_ANYWHERE}) RETURN n"\n',
    "template_var_format": 'Q = "MATCH (r) WHERE r.id = \'{}\' RETURN r"\n\ndef f(user_id):\n    return Q.format(user_id)\n',
    "template_var_percent": 'Q2 = "MATCH (r) WHERE r.id = \'%s\' RETURN r"\n\ndef f(user_id):\n    return Q2 % user_id\n',
    "template_var_plus": 'Q3 = "MATCH (r) WHERE r.id = "\n\ndef f(user_id):\n    return Q3 + user_id\n',
    "pragma_without_a_reason": 'def f(user_id):\n    # vocabulary: closed\n    return f"MATCH (r) WHERE r.id = {user_id} RETURN r"\n',
    "pragma_with_an_empty_reason": 'def f(user_id):\n    # vocabulary: closed ()\n    return f"MATCH (r) WHERE r.id = {user_id} RETURN r"\n',
    "augmented": 'def f(depth, extra):\n    depth = clamp_hops(depth)\n    depth += extra\n    return f"MATCH (a)-[*1..{depth}]->(b) RETURN b"\n',
    "self_defined": 'def f(x):\n    y = y + x\n    return f"MATCH (n:{y}) RETURN n"\n',
    "an_override_whose_caller_passes_a_value": (
        'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, label):\n        return super().f(label)\n\n'
        'def g(user_id):\n    return B().f(user_id)\n'),
    "an_override_taking_the_parameter_in_another_place": (
        'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, other, label):\n        return super().f(label)\n\n'
        'def g(user_id):\n    return B().f("Record", user_id)\n'),
    "a_function_of_the_same_name_that_no_code_calls": (
        'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class Route:\n    def f(self, label):\n        return A().f(label)\n'),
    "an_override_with_its_own_default": (
        'class A:\n    def f(self, label="Record"):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, label=input()):\n        return super().f(label)\n\n'
        'def g():\n    return B().f()\n'),
    "an_override_with_its_own_keyword_default": (
        'class A:\n    def f(self, *, label="Record"):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, *, label=input()):\n        return super().f(label=label)\n\n'
        'def g():\n    return B().f()\n'),
    "an_override_default_named_in_its_class": (
        'LABEL = "Record"\n\n'
        'class A:\n    def f(self, label=LABEL):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    LABEL = input()\n\n    def f(self, label=LABEL):\n        return super().f(label)\n\n'
        'def g():\n    return B().f()\n'),
    "only_an_override_hands_it_on": (
        'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, label):\n        return super().f(label)\n'),
    "an_override_rewriting_the_parameter": (
        'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, label, extra):\n        label = extra\n        return super().f(label)\n\n'
        'def g(user_id):\n    return B().f("Record", user_id)\n'),
    # An override that changes the signature, a method rebound on its class, a method whose first parameter is not self or cls, and a
    # self or super() that holds a class: each is read as what it is at run time, not as its def.
    'an_override_that_adds_a_keyword_and_hands_on_through_super': 'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass B(A):\n    def f(self, label, extra=None):\n        return super().f(label)\n\ndef g(user_id):\n    A().f("Record")\n    return B().f(user_id, extra=1)\n',
    'an_override_that_adds_a_positional_and_hands_on_through_super': 'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass B(A):\n    def f(self, label, extra=None):\n        return super().f(label)\n\ndef g(b, user_id):\n    A().f("Record")\n    return b.f(user_id, 1)\n',
    'an_override_that_adds_a_required_parameter_and_hands_on': 'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass B(A):\n    def f(self, label, tenant):\n        return super().f(label)\n\nclass User:\n    def g(self, user_id):\n        A().f("Record")\n        return self.b.f(user_id, tenant="t")\n',
    'a_class_decorator_rewraps_the_method': 'def wrap_all(cls):\n    orig = cls.zz_probe\n    cls.zz_probe = lambda self, label, ctx=None: orig(self, label)\n    return cls\n\n@wrap_all\nclass C:\n    def zz_probe(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(o, user_id):\n    o.zz_probe("Record")\n    return o.zz_probe(user_id, ctx=1)\n',
    'an_attribute_assignment_rebinds_the_method': 'class C:\n    def zz_probe(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n_orig = C.zz_probe\nC.zz_probe = lambda self, label, ctx=None: _orig(self, label)\n\ndef g(o, user_id):\n    o.zz_probe("Record")\n    return o.zz_probe(user_id, ctx=1)\n',
    'a_setattr_rebinds_the_method': 'class C:\n    def zz_probe(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n_orig = C.zz_probe\nsetattr(C, "zz_probe", lambda self, label, ctx=None: _orig(self, label))\n\ndef g(o, user_id):\n    o.zz_probe("Record")\n    return o.zz_probe(user_id, ctx=1)\n',
    'an_instance_attribute_shadows_the_method': 'class C:\n    def __init__(self):\n        orig = self.zz_probe\n        self.zz_probe = lambda label, ctx=None: orig(label)\n\n    def zz_probe(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(o, user_id):\n    C.zz_probe(o, "Record")\n    return o.zz_probe(user_id, ctx=1)\n',
    'a_method_whose_first_parameter_is_not_self': 'class C:\n    def f(this, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(o, user_id):\n    C.f(o, "Record")\n    return o.f(user_id)\n',
    'a_classmethod_whose_first_parameter_is_not_cls': 'class C:\n    @classmethod\n    def f(klass, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef other(a):\n    return a.f(C, "Record")\n\ndef g(user_id):\n    return C.f(user_id)\n',
    'super_in_a_classmethod': 'class Base:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass C(Base):\n    @classmethod\n    def mk(cls, user_id):\n        return super().f("Record", user_id)\n',
    'self_in_a_plain_function_holds_a_class': 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef helper(self, user_id):\n    return self.f("Record", user_id)\n',
    'self_rebound_to_a_class': 'class C:\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\n    def g(self, user_id):\n        self = type(self)\n        return self.f("Record", user_id)\n',
    'a_staticmethod_whose_first_parameter_is_named_self': 'class C:\n    @staticmethod\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n\n    def g(self, user_id):\n        return self.f("Record", user_id)\n',
}

CLOSED = {
    "literal_and_constant": 'LABEL = "Record"\n\ndef f():\n    return f"MATCH (n:{LABEL}) RETURN n"\n',
    "conditional_between_constants": 'def f(flag):\n    cond = " AND n.x = 1" if flag else ""\n    return f"MATCH (n) WHERE true {cond} RETURN n"\n',
    "parameter_every_caller_passes_a_constant": 'def f(label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g():\n    f("Record")\n    return f("App")\n',
    "parameter_default": 'def f(label="Record"):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g():\n    return f()\n',
    "helper_returning_closed_text": 'def closed_hint_for_test(kind):\n    return "USING INDEX n:Record(id)" if kind else ""\n\ndef f(kind):\n    return f"MATCH (n:Record) {closed_hint_for_test(kind)} RETURN n"\n',
    "a_closed_loop": 'def f():\n    return [f"MATCH (n:{label}) RETURN n" for label in ("A", "B")]\n',
    "unpacking_a_closed_table": 'TABLE = {"a": ("Record", "n.id")}\n\ndef f(kind):\n    label, order = TABLE[kind]\n    return f"MATCH (n:{label}) RETURN n ORDER BY {order}"\n',
    "iterating_a_closed_table": 'TABLE = {"a": ("m", "d")}\n\ndef f():\n    return [f"MATCH (n:{label}) SET n.{field} = 1" for _stage, (label, field) in TABLE.items()]\n',
    "aug_in_a_loop_over_a_closed_set": 'def f():\n    s = ""\n    for label in ("A", "B", "C"):\n        s += ":" + label\n    return f"MATCH (n{s}) RETURN n"\n',
    "aliased_import_of_a_constant_bound_once": 'from app.services.graph_db.deletion_log import DELETION_LOG_NEO4J_LABEL as _LABEL\n\ndef f():\n    return f"MATCH (n:{_LABEL}) RETURN n"\n',
    "constant_bound_once": 'LABELS = ("A", "B")\n\ndef f(i):\n    return f"MATCH (n:{LABELS[i]}) RETURN n"\n',
    "list_append_of_closed_text": 'def f(flag):\n    parts = []\n    if flag:\n        parts.append("n.a = 1")\n    parts.append("n.b = 2")\n    return f"MATCH (n) WHERE {\' AND \'.join(parts)} RETURN n"\n',
    "template_var_with_closed_values": 'Q = "MATCH (n:{label}) RETURN n"\n\ndef f():\n    return Q.format(label="Record")\n',
    "a_same_named_method_of_another_class_is_no_call": 'def f(key, label):\n    return f"MATCH (n:{label}) RETURN n"\n\ndef g():\n    return f("k", "Record")\n\nclass Other:\n    def h(self, x):\n        return x.f("k")\n',
    "an_explicit_receiver_call_passes_a_constant": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\ndef g(obj):\n    obj.f("Record")\n    return C.f(obj, "App")\n',
    "a_static_method_of_another_class_with_a_clashing_keyword_is_no_call": 'class C:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\nclass Other:\n    @staticmethod\n    def f(key, value, **kwargs):\n        return key\n\ndef g(obj, user_id):\n    obj.f("Record")\n    return Other.f("k", user_id, label="Record")\n',
    "pragma_with_a_reason": 'def f(user_id):\n    # vocabulary: closed (the caller passes a label from the schema table)\n    return f"MATCH (n:{user_id}) RETURN n"\n',
    "a_closure_reads_its_enclosing_function": 'def f():\n    label = "Record"\n    def inner():\n        return f"MATCH (n:{label}) RETURN n"\n    return inner()\n',
    "clamped_path": 'def f(d):\n    d = clamp_hops(d)\n    return f"MATCH (a)-[*1..{d}]->(b) RETURN b"\n',
    "an_explained_pragma": 'def f(label):\n    # vocabulary: closed (a label from the schema, checked by the validator)\n    return f"MATCH (n:{label}) RETURN n"\n',
    "an_override_with_the_same_default": (
        'class A:\n    def f(self, label="Record"):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, label="Record"):\n        return super().f(label)\n\n'
        'def g():\n    return B().f()\n'),
    "an_override_hands_its_parameter_on": (
        'class A:\n    def f(self, label):\n        return f"MATCH (n:{label}) RETURN n"\n\n'
        'class B(A):\n    def f(self, label):\n        return super().f(label)\n\n'
        'def g():\n    return B().f("Record")\n'),
}


# What the scan does not see, kept as strict expected failures so a fix shows up: a method of a metaclass, whose self is a class.
KNOWN_LIMITS = {
    "self_in_a_metaclass_method": (
        'class Meta(type):\n    def make(self, user_id):\n        return self.f("Record", user_id)\n\n'
        'class C(metaclass=Meta):\n    def f(self, label, extra=None):\n        return f"MATCH (n:{label}) RETURN n"\n'),
}


@pytest.mark.xfail(strict=True, reason="a metaclass method's self is a class; a base class from another file cannot be proved not to be type")
@pytest.mark.parametrize("name", sorted(KNOWN_LIMITS))
def test_a_known_limit_of_the_scan(name: str, tmp_path: Path) -> None:
    assert _violations_of(KNOWN_LIMITS[name], tmp_path)


@pytest.mark.parametrize("name", sorted(GROWING))
def test_text_that_grows_with_a_value_fails_the_build(name: str, tmp_path: Path) -> None:
    assert _violations_of(GROWING[name], tmp_path), f"{name}: a value is written into the text and nothing stops it"


@pytest.mark.parametrize("name", sorted(CLOSED))
def test_text_from_a_closed_set_passes_by_proof(name: str, tmp_path: Path) -> None:
    assert _violations_of(CLOSED[name], tmp_path) == []


@scan_only
@pytest.mark.timeout(600)
def test_every_entry_of_the_review_record_is_still_needed() -> None:
    """The record holds what the analysis cannot prove. An entry the analysis now proves, or one whose code is gone, is dropped."""
    stale = query_vocabulary.stale()
    assert not stale, f"drop these from tests/support/query_vocabulary.json (python -m tests.support.query_vocabulary --regenerate): {stale[:10]}"


def test_get_records_by_status_pages_with_parameters() -> None:
    open_sites = [
        (line, fn)
        for line, fn, _e, before, _f in query_vocabulary.interpolations(query_vocabulary.ROOT / "neo4j/neo4j_provider.py")
        if fn in query_vocabulary.OPEN_FOR_NQ and query_vocabulary.PAGING.search(before)
    ]
    assert not open_sites, open_sites


@pytest.mark.asyncio
@pytest.mark.parametrize("collection", ["Records`) DETACH DELETE (n", "nosuchcollection", ""])
async def test_a_compare_and_set_on_an_unknown_collection_sends_no_statement(collection: str) -> None:
    """The collection becomes a label in the statement text, so only a collection of the store's own map reaches it."""
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    with pytest.raises(ValueError, match="unknown collection"):
        await provider.get_nodes_to_compare_and_set(collection, ["k"])
    with pytest.raises(ValueError, match="unknown collection"):
        await provider.compare_and_set_nodes(collection, "attrRev", [("k", {"x": 1}, 1)])
    provider.client.execute_query.assert_not_called()


@pytest.mark.asyncio
async def test_a_compare_and_set_on_a_known_collection_names_its_label() -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[])
    await provider.get_nodes_to_compare_and_set("records", ["k"])
    assert "MATCH (n:`Record`" in provider.client.execute_query.await_args.args[0]


def test_clamp_hops_has_a_closed_range() -> None:
    assert {clamp_hops(n) for n in range(-5, 5000)} == set(range(0, MAX_HOPS + 1))
    assert {clamp_hops(n, floor=1) for n in range(-5, 5000)} == set(range(1, MAX_HOPS + 1))
    assert clamp_hops(7, ceiling=3) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get_records_by_record_group", "get_records_by_parent_record"])
async def test_depth_statements_have_a_bounded_number_of_texts(method: str) -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    texts: set[str] = set()
    errors: set[str] = set()

    async def run(query: str, *args: Any, **kwargs: Any) -> list:  # noqa: ANN401
        texts.add(query)
        return []

    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=run)
    for depth in [-1, 100, 101, 1000, 10**6, 10**9]:
        ids = {"connector_id": "c", "org_id": "o", "depth": depth}
        first = "record_group_id" if method == "get_records_by_record_group" else "parent_record_id"
        try:
            await getattr(provider, method)(**{first: "x"}, **ids)
        except Exception as exc:
            errors.add(repr(exc)[:200])
    assert len(texts) == 1, f"{errors} {len(texts)} texts for 6 depths that all mean the ceiling: the depth reaches the text unclamped"


def _client(texts: set[str]) -> MagicMock:
    async def run(query: str, *args: Any, **kwargs: Any) -> list:  # noqa: ANN401
        texts.add(query)
        return []

    client = MagicMock()
    client.execute_query = AsyncMock(side_effect=run)
    return client


CALLS = {
    "get_nodes_by_field_in": lambda p, v: p.get_nodes_by_field_in("records", "externalRecordId", [f"ext-{v}-{i}" for i in range(v + 1)]),
    "get_users_by_emails": lambda p, v: p.get_users_by_emails([f"user{v}-{i}@example.com" for i in range(v + 1)], org_id=f"org-{v}"),
    "get_records_by_record_ids": lambda p, v: p.get_records_by_record_ids([f"id-{v}-{i}" for i in range(v + 1)], f"org-{v}"),
    "filter_linked_record_ids": lambda p, v: p.filter_linked_record_ids([f"id-{v}-{i}" for i in range(v + 1)]),
    "get_nodes_by_filters": lambda p, v: p.get_nodes_by_filters("records", {"orgId": f"org-{v}", "connectorId": f"c-{v}"}),
    "find_uncalled_blocks": lambda p, v: p.find_uncalled_blocks(
        f"org-{v}", f"c-{v}", [f"r-{v}-{i}" for i in range(v + 1)], ["function"], ["CALLS"], 10 + v,
        uncounted_caller_records=[f"u-{v}-{i}" for i in range(3 * v + 1)], after_key=f"k{v}"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CALLS))
async def test_the_statement_text_does_not_depend_on_the_values_it_is_asked_about(name: str) -> None:
    """Dynamic: the same call with other ids, emails, orgs, list lengths and page sizes sends the same statement texts.
    A value written into the text (an id, a list, a limit) makes a new text, and a new parser-cache entry, per value."""
    sets: list[set[str]] = []
    for value in (1, 7, 40):
        texts: set[str] = set()
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        provider.client = _client(texts)
        with contextlib.suppress(Exception):
            await CALLS[name](provider, value)
        sets.append(texts)
    assert sets[0], f"{name} sent no statement: the call is not reaching the client seam"
    assert sets[0] == sets[1] == sets[2], f"{name}: the text changes with the values"


@pytest.mark.parametrize(
    ("body", "clamped"),
    [
        ("depth = clamp_hops(depth)", True),
        ("depth = clamp_hops(depth)\n    depth += extra", False),  # a later write can make the bound anything
        ("depth: int = clamp_hops(depth)", True),
        ("depth = clamp_hops(depth)\n    depth: int = depth + extra", False),
        ("depth = 3", True),
    ],
)
def test_every_write_to_a_path_bound_must_be_bounded(body: str, clamped: bool, tmp_path: Path) -> None:
    src = f'def f(depth, extra):\n    {body}\n    return f"MATCH (a)-[*1..{{depth}}]->(b) RETURN b"\n'
    assert (not _violations_of(src, tmp_path)) is clamped


def test_a_module_is_unparsed_once_however_many_constants_its_statements_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan's cost is its repeated work, not its answers: a constant named by a statement is looked up in its own module's text, and that text (an
    ``ast.unparse`` of the whole module: seconds for a 30,000-line provider) used to be made again for each one, ten thousand times over the application.
    Counted by work, not by time: the whole-module unparses of a module naming twenty constants."""
    source = "".join(f'C{i} = "Label{i}"\n\ndef q{i}():\n    return f"MATCH (n:{{C{i}}}) RETURN n"\n\n' for i in range(20))
    whole_modules = []
    real_unparse = ast.unparse

    def counting(node: ast.AST) -> str:
        if isinstance(node, ast.Module):
            whole_modules.append(node)
        return real_unparse(node)

    monkeypatch.setattr(query_vocabulary.ast, "unparse", counting)
    assert _violations_of(source, tmp_path) == []
    assert len(whole_modules) == 1, f"{len(whole_modules)} whole-module unparses for one module"


@pytest.mark.parametrize("name", ["parameter_every_caller_passes_a_constant", "a_same_named_method_of_another_class_is_no_call"])
@pytest.mark.parametrize("shift", [1, 40])
def test_a_pure_line_shift_does_not_change_the_verdict(name: str, shift: int, tmp_path: Path) -> None:
    def verdict(source: str, where: str) -> bool:
        folder = tmp_path / where
        folder.mkdir()
        return bool(_violations_of(source, folder))

    assert not verdict("\n" * shift + CLOSED[name], "closed-shifted") and not verdict(CLOSED[name], "closed")
    grown = GROWING["a_caller_passes_a_value"]
    assert verdict("\n" * shift + grown, "grown-shifted") and verdict(grown, "grown")


def test_a_default_is_judged_in_the_file_that_defines_the_function(tmp_path: Path) -> None:
    """``LABEL`` is dynamic where ``zz_probe`` is defined and a constant where it is called: an omitted or kwargs-captured positional-only
    argument is the definition's default, so the text is open."""
    (tmp_path / "target.py").write_text(
        'LABEL = input()\n\ndef zz_probe(label=LABEL, /, **kwargs):\n    return f"MATCH (n:{label}) RETURN n"\n')
    (tmp_path / "caller.py").write_text('LABEL = "Record"\n\ndef zz_other(user_id):\n    return zz_probe(label=user_id)\n')
    saved = (query_vocabulary.FILES, query_vocabulary.ROOT, query_vocabulary.LISTING, query_vocabulary.WHOLE_APP)
    query_vocabulary.reset()
    try:
        query_vocabulary.FILES, query_vocabulary.ROOT = ["target.py", "caller.py"], tmp_path
        query_vocabulary.WHOLE_APP = False
        query_vocabulary.LISTING = tmp_path / "none.json"
        (tmp_path / "none.json").write_text("{}")
        assert query_vocabulary.violations()
    finally:
        query_vocabulary.FILES, query_vocabulary.ROOT, query_vocabulary.LISTING, query_vocabulary.WHOLE_APP = saved
        query_vocabulary.reset()


def test_a_functions_decorators_are_read_in_its_own_file(tmp_path: Path) -> None:
    """Two functions with one name and one line number in two files: the one in ``b.py`` rebinds ``override``, so its calls all count."""
    (tmp_path / "a.py").write_text('from typing import override\n\n@override\ndef zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n')
    (tmp_path / "b.py").write_text(
        'def deco(fn):\n    return fn\n\noverride = deco\n\n@override\ndef zz_probe(label):\n    return f"MATCH (n:{label}) RETURN n"\n\n'
        'def zz_other(user_id):\n    zz_probe("Record")\n    return zz_probe("Record", user_id)\n')
    saved = (query_vocabulary.FILES, query_vocabulary.ROOT, query_vocabulary.LISTING, query_vocabulary.WHOLE_APP)
    query_vocabulary.reset()
    try:
        query_vocabulary.FILES, query_vocabulary.ROOT = ["a.py", "b.py"], tmp_path
        query_vocabulary.WHOLE_APP = False
        query_vocabulary.LISTING = tmp_path / "none.json"
        (tmp_path / "none.json").write_text("{}")
        assert any(v.startswith("b.py") for v in query_vocabulary.violations())
    finally:
        query_vocabulary.FILES, query_vocabulary.ROOT, query_vocabulary.LISTING, query_vocabulary.WHOLE_APP = saved
        query_vocabulary.reset()
