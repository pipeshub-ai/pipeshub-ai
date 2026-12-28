"""Every create-if-absent on the key-value store is listed in contracts/deployment/generated-keys.json.

A key a service generates at start can already be in Redis when etcd is copied there. The copy and the comparison of the
two stores treat such a key differently from a setting, so a new one must be decided on, not found in an upgrade.
"""

import ast
import json
import re
from collections import Counter
from collections.abc import Iterator

from tests.cohesion.support import PYTHON_ROOT, REPO_ROOT

LIST = json.loads((REPO_ROOT / "contracts" / "deployment" / "generated-keys.json").read_text(encoding="utf-8"))
NODE_ROOT = REPO_ROOT / "backend" / "nodejs" / "apps" / "src"


def _python_calls() -> Iterator[tuple[str, str]]:
    app = PYTHON_ROOT / "app"
    for path in app.rglob("*.py"):
        # the stores' own code, which passes on the key it is given
        if path.is_relative_to(app / "config"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            only_new = node.func.attr == "create_key" and any(
                k.arg == "overwrite" and isinstance(k.value, ast.Constant) and k.value.value is False
                for k in node.keywords
            )
            if node.func.attr == "create_config_if_absent" or only_new:
                yield path.relative_to(REPO_ROOT).as_posix(), ast.unparse(node.args[0])


def _node_calls() -> Iterator[tuple[str, str]]:
    for path in NODE_ROOT.rglob("*.ts"):
        for key in re.findall(r"(?<!const )\bcreateIfAbsent\(\s*[\w.]+,\s*([\w.]+)", path.read_text(encoding="utf-8")):
            yield path.relative_to(REPO_ROOT).as_posix(), key


def test_every_create_if_absent_is_listed() -> None:
    found = Counter([*_python_calls(), *_node_calls()])
    listed = Counter((entry["file"], entry["key"]) for entry in LIST["creates"])
    assert found == listed, f"not listed: {found - listed}; no longer there: {listed - found}"


def test_every_entry_is_a_generated_key_or_says_why_not() -> None:
    for entry in LIST["creates"]:
        assert ("generated" in entry) != ("why" in entry), entry
