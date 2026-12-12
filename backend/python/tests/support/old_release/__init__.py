"""A frozen copy of the Local Repository store as it was before the manifest database (store.py, scan.py, code_rule.py of the release this change follows),
with its imports pointed at this package. The migration tests run it against directories the new code has migrated: an older release must fail closed.
The rest of its import closure (app.modules.parsers.code_parser.file_role and lang_config) is the current code, whose changes are additive.
Do not edit: the test pins the sha256 of each file."""
