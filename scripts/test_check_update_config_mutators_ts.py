"""The Node mutator guard (check_update_config_mutators_ts.py): the repository has no unlisted updateConfig mutator that
ignores its argument or cannot be followed, every known way of hiding one is reported, and the forms that use the
value are not. Run: python3 -m unittest scripts/test_check_update_config_mutators_ts.py"""

import tempfile
import unittest
from pathlib import Path

import check_update_config_mutators_ts as guard

FLAGGED = {
    "no_parameter": "await updateConfig<Rec>(kv, cipher, key, () => next);",
    "underscore": "await updateConfig<Rec>(kv, cipher, key, (_current) => next);",
    "unused_named_parameter": "await updateConfig<Rec>(kv, cipher, key, (current) => { return next; });",
    "typed_unused_parameter": "await updateConfig<Rec>(kv, cipher, key, (current: Rec | null): Rec => next);",
    "function_expression": "await updateConfig<Rec>(kv, cipher, key, function (current) { return next; });",
    "named_arrow": "const m = () => next;\n  await updateConfig<Rec>(kv, cipher, key, m);",
    "named_function": "function m(current: Rec | null) { return next; }\n  await updateConfig<Rec>(kv, cipher, key, m);",
    "void_is_not_a_use": "await updateConfig<Rec>(kv, cipher, key, (current) => { void current; return next; });",
    "nested_arrow_with_the_same_parameter": "await updateConfig<Rec>(kv, cipher, key, (current) => [1].map((current) => current)[0] ?? next);",
    "method_call": "await svc.updateConfig<Rec>(kv, cipher, key, () => next);",
    "comment_only": "await updateConfig<Rec>(kv, cipher, key, (current) => {\n    // keeps current as it is\n    /* current */\n    return next;\n  });",
    "string_only": "await updateConfig<Rec>(kv, cipher, key, (current) => { log('current'); return next; });",
    "assigned_and_dropped": "await updateConfig<Rec>(kv, cipher, key, (current) => { const kept = current; return next; });",
    "string_literal_method_key": "await svc[\"updateConfig\"]<Rec>(kv, cipher, key, () => next);",
    "unfollowable_name": "await updateConfig<Rec>(kv, cipher, key, someImportedMutator);",
}
FINE = {
    "uses_in_an_expression": "await updateConfig<Rec>(kv, cipher, key, (current) => ({ ...(current ?? {}), a: 1 }));",
    "uses_in_a_block": "await updateConfig<Rec>(kv, cipher, key, (current) => {\n    if (current === null) return NO_CHANGE;\n    return next;\n  }, { maxAttempts: 3 });",
    "named_that_uses": "const m = (current: Rec | null) => current ?? next;\n  await updateConfig<Rec>(kv, cipher, key, m);",
    "uses_in_a_template": "await updateConfig<Rec>(kv, cipher, key, (current) => `${current}`);",
    "nested_arrow_uses_the_outer_value": "await updateConfig<Rec>(kv, cipher, key, (current) => [1].map((x) => current)[0] ?? next);",
    "assigned_and_used": "await updateConfig<Rec>(kv, cipher, key, (current) => { const kept = current; return kept ?? next; });",
    "method_call_that_uses": "await svc.updateConfig<Rec>(kv, cipher, key, (current) => current);",
    "service_method_with_one_argument": "await configService.updateConfig(scopedToken);",
}


class NodeMutatorGuard(unittest.TestCase):
    def _scan(self, call: str) -> list:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "m.ts").write_text(f"export async function save() {{\n  {call}\n}}\n", encoding="utf-8")
            return guard.scan([Path(tmp)])

    def test_the_repository_has_no_unlisted_mutator_that_ignores_its_argument_or_cannot_be_followed(self) -> None:
        self.assertEqual(guard.check(guard.default_roots()), [])

    def test_every_hiding_place_is_reported(self) -> None:
        for name, call in FLAGGED.items():
            self.assertEqual(len(self._scan(call)), 1, name)

    def test_a_mutator_that_uses_its_argument_is_not_reported(self) -> None:
        for name, call in FINE.items():
            self.assertEqual(self._scan(call), [], name)

    def test_the_roots_are_the_directories_that_have_code(self) -> None:
        roots = guard.default_roots()
        self.assertTrue(roots and all(r.parent.name == "apps" and any(r.rglob("*.ts")) for r in roots))

    def test_every_allowlist_entry_has_a_reason(self) -> None:
        self.assertTrue(all(reason for reason in guard.allowlist().values()))



if __name__ == "__main__":
    unittest.main()
