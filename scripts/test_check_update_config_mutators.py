"""The mutator guard (check_update_config_mutators.py): the repository has no unlisted mutator that ignores its argument
or cannot be followed, every known way of hiding one is reported, and the forms that use the value are not.
Run: python3 -m unittest scripts/test_check_update_config_mutators.py"""

import tempfile
import textwrap
import unittest
from pathlib import Path

import check_update_config_mutators as guard

FLAGGED = {
    "lambda_underscore": "await cs.update_config('/k', lambda _current: record)",
    "lambda_named_unused": "await cs.update_config('/k', lambda current: record)",
    "named_def_unused": "def m(current):\n        return record\n    await cs.update_config('/k', m)",
    "del_is_not_a_use": "def m(current):\n        del current\n        return record\n    await cs.update_config('/k', m)",
    "nested_lambda_own_parameter": "await cs.update_config('/k', lambda current: (lambda current: current)(record))",
    "keyword_form": "await cs.update_config('/k', mutate=lambda _c: record)",
    "lambda_in_a_variable": "m = lambda _c: record\n    await cs.update_config('/k', m)",
    "def_in_a_block": "if record:\n        def m(current):\n            return record\n    await cs.update_config('/k', m)",
    "or_true": "await cs.update_config('/k', lambda c: record if c is not None or True else c)",
    "underscore_assignment_is_not_a_use": "def m(current):\n        _ = current\n        return record\n    await cs.update_config('/k', m)",
    "aliased_method": "m = self.ignore\n    await cs.update_config('/k', m)",
    "star_args_call": "await cs.update_config(*args)",
    "star_kwargs_call": "await cs.update_config('/k', **kw)",
    "or_replaces_a_missing_value": "await cs.update_config('/k', lambda current: {**(current or record), 'a': 1})",
    "isinstance_else_empty_recreates_a_removed_record": "await cs.update_config('/k', lambda current: {**(current if isinstance(current, dict) else {}), 'a': 1})",
    "result_used_as_written_with_a_declining_mutator": "saved = await cs.update_config('/k', lambda c: NO_CHANGE if c is None else {**c, 'a': 1})",
    "result_tested_with_a_declining_mutator": "if await cs.update_config('/k', lambda c: NO_CHANGE if c is None else {**c, 'a': 1}):\n        return",
    "variant_name": "await cs.update_config_retrying('/k', lambda _c: record)",
    "factory_result_that_ignores": "def make(value):\n        def mutate(current):\n            return value\n        return mutate\n    await cs.update_config('/k', make(record))",
    "unfollowable_call_result": "await cs.update_config('/k', build(record))",
    "attribute_of_another_object": "await cs.update_config('/k', other.mutator)",
    "bound_method_that_ignores": "await cs.update_config('/k', self.ignore)",
}
FINE = {
    "lambda_uses": "await cs.update_config('/k', lambda current: {**current, 'a': 1} if current else NO_CHANGE)",
    "named_uses_in_condition": "def m(current):\n        return NO_CHANGE if current else record\n    await cs.update_config('/k', m)",
    "keyword_uses": "await cs.update_config('/k', mutate=lambda c: c)",
    "factory_that_uses": "def make(value):\n        def mutate(current):\n            return {**current, 'v': value}\n        return mutate\n    await cs.update_config('/k', make(record))",
    "forwarded_parameter": "await cs.update_config('/k', mutate_param)",
    "aliased_method_that_uses": "m = self.merge\n    await cs.update_config('/k', m)",
    "comparison_with_or_is_not_a_default": "await cs.update_config('/k', lambda current: record if (current or {}) == record else NO_CHANGE)",
    "declining_mutator_whose_result_is_dropped": "await cs.update_config('/k', lambda c: NO_CHANGE if c is None else {**c, 'a': 1})",
    "declining_mutator_through_update_config_changed": "changed = await update_config_changed(cs, '/k', lambda c: NO_CHANGE if c is None else {**c, 'a': 1})",
    "bound_method_that_uses": "await cs.update_config('/k', self.merge)",
    "update_config_changed_is_the_helper": "await update_config_changed(cs, '/k', lambda current: current)",
}
HEAD = "class C:\n  async def merge(self, current):\n    return current\n  async def ignore(self, current):\n    return 1\n  async def f(self, cs, record, mutate_param):\n"


class MutatorGuard(unittest.TestCase):
    def _scan(self, body: str) -> list:
        lines = body.split("\n")
        source = HEAD + textwrap.indent("\n".join([lines[0], *[line[4:] for line in lines[1:]]]), "    ") + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "m.py").write_text(source, encoding="utf-8")
            return guard.scan([Path(tmp)])

    def test_the_repository_has_no_unlisted_mutator_that_ignores_its_argument_or_cannot_be_followed(self) -> None:
        self.assertEqual(guard.check(guard.default_roots()), [])

    def test_every_hiding_place_is_reported(self) -> None:
        for name, body in FLAGGED.items():
            self.assertEqual(len(self._scan(body)), 1, name)

    def test_a_mutator_that_uses_its_argument_is_not_reported(self) -> None:
        for name, body in FINE.items():
            self.assertEqual(self._scan(body), [], name)

    def test_the_roots_are_the_directories_that_have_code(self) -> None:
        roots = guard.default_roots()
        self.assertTrue(roots and all(r.parent.name == "python" and any(r.rglob("*.py")) for r in roots))

    def test_every_allowlist_entry_has_a_reason(self) -> None:
        self.assertTrue(all(reason for reason in guard.allowlist().values()))



if __name__ == "__main__":
    unittest.main()
