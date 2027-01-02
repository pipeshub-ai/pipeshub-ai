"""The edition guard (scripts/edition_guard.py) on synthetic diffs, and on a throwaway repository.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""

from __future__ import annotations

import ast
import contextlib
import io
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import edition_guard  # noqa: E402

MARKER = "LicenseRef-" + "PipesHub-Proprietary"
PRIVATE = "pipeshub" + "ai-ee"


HEADER = "# Licensed under the PipesHub Enterprise License."


def diff(path: str, *lines: str, header: bool = True) -> str:
    """A unified diff that adds ``lines`` to ``path`` from its first line. A new file in an open ee/ root starts with
    the Enterprise License header, as real ones do, unless ``header`` is False."""
    if header and edition_guard._open_ee_path(path) and not path.endswith("/LICENSE"):
        lines = (HEADER, *lines)
    return f"+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


class AddedPaths(unittest.TestCase):
    def test_a_path_under_an_ee_directory_at_any_depth_fails(self) -> None:
        for path in (
            "ee/README.md",
            "backend/python/app/ee/thing.py",
            "backend/nodejs/apps/src/ee/thing.ts",
            "frontend/ee/lib/thing.ts",
            "contracts/harness/ee/flags.json",
            "docs/ee/notes.md",
            "scripts/ee/sync.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(len(edition_guard.check([path], "").errors), 1)

    def test_edition_only_build_files_fail(self) -> None:
        for path in ("Dockerfile.ee", ".github/workflows/build-ee.yml", ".github/workflows/x-ee.yaml",
                     "deployment/docker-compose/docker-compose.ee.yml"):
            with self.subTest(path=path):
                self.assertTrue(edition_guard.check([path], "").errors)

    def test_names_that_only_contain_ee_pass(self) -> None:
        for path in ("backend/python/app/free/thing.py", "docs/employee.md", "frontend/coffee/ee.ts",
                     "deployment/docker-compose/docker-compose.yml", "Dockerfile", ".github/workflows/free.yml",
                     "backend/python/app/edition_services.py"):
            with self.subTest(path=path):
                self.assertEqual(edition_guard.check([path], "").errors, [])

    def test_a_new_file_in_a_fixes_only_directory_fails(self) -> None:
        for path in ("backend/python/tests/evals/new_case.py", "backend/python/app/agent_loop_lib/eval/x.py",
                     "backend/python/app/agents/agent_loop/evals/y.json", ".github/workflows/nightly-evals.yml"):
            with self.subTest(path=path):
                (error,) = edition_guard.check([path], "").errors
                self.assertIn("fixes only", error)

    def test_a_fix_to_a_file_in_a_fixes_only_directory_passes(self) -> None:
        changed = diff("backend/python/tests/evals/existing.py", "assert answer == 42")
        self.assertEqual(edition_guard.check([], changed).errors, [])


class Imports(unittest.TestCase):
    def test_python_imports_of_the_edition_package_fail(self) -> None:
        for line in ("from app.ee.harness import edition", "import app.ee", "    from app.ee import x",
                     # Split, so this file does not hold the call it checks for.
                     "module = importlib.import_module(" + "'app.ee.thing')", "import_module(" + '"app.ee")'):
            with self.subTest(line=line):
                (error,) = edition_guard.check([], diff("backend/python/app/x.py", line)).errors
                self.assertTrue(error.startswith("backend/python/app/x.py:1:"), error)

    def test_python_lookalikes_pass(self) -> None:
        for line in ("from app.eel import x", "from app.edition_services import harness_edition",
                     "# from app.ee import x is how an edition would do it", 'path = "app/ee/x.py"'):
            with self.subTest(line=line):
                self.assertEqual(edition_guard.check([], diff("backend/python/app/x.py", line)).errors, [])

    def test_script_imports_of_an_edition_directory_fail(self) -> None:
        for line in ("import { X } from '@/ee/lib/x';", "import { Y } from './ee/y';",
                     "export { Z } from '../../ee/z';", "import '../ee/side-effect';",
                     "const m = require('./ee/m');", "const lazy = await import('@/ee/lazy');"):
            for path in ("frontend/config.ts", "frontend/app/page.tsx", "backend/nodejs/apps/src/config.ts"):
                with self.subTest(line=line, path=path):
                    self.assertEqual(len(edition_guard.check([], diff(path, line)).errors), 1)

    def test_script_lookalikes_pass(self) -> None:
        for line in ("import { X } from '@/eel/x';", "import { Y } from './free/y';",
                     "import { Z } from '@/app/(main)/workspace/sidebar/workspace-nav';"):
            with self.subTest(line=line):
                self.assertEqual(edition_guard.check([], diff("frontend/config.ts", line)).errors, [])

    def test_an_import_in_another_kind_of_file_is_not_read_as_code(self) -> None:
        self.assertEqual(edition_guard.check([], diff("docs/guide.md", "from app.ee import x")).errors, [])

    def test_the_line_number_is_where_the_line_lands(self) -> None:
        changed = "+++ b/src/a.ts\n@@ -10,0 +11,2 @@\n+const ok = 1;\n+import { X } from './ee/x';\n"
        (error,) = edition_guard.check([], changed).errors
        self.assertTrue(error.startswith("src/a.ts:12:"), error)

    def test_removed_lines_and_deleted_files_are_not_read(self) -> None:
        changed = "--- a/src/a.ts\n+++ /dev/null\n@@ -1 +0,0 @@\n-import { X } from './ee/x';\n"
        self.assertEqual(edition_guard.check([], changed).errors, [])


class OpenEditionRoots(unittest.TestCase):
    """The ee/ directories this repository ships pass rules 1 and 2; nothing beside them does."""

    def test_files_under_an_open_root_pass(self) -> None:
        for path in (
            "backend/python/app/ee/permission_sync/box.py",
            "backend/python/tests/unit/ee/__init__.py",
            "backend/python/tests/unit/ee/permission_sync/test_box_gate.py",
            "backend/nodejs/apps/src/ee/modules/license/license-codec.ts",
            "backend/nodejs/apps/tests/ee/modules/license/license-core.test.ts",
            "backend/python/app/ee/LICENSE",
            "backend/python/tests/unit/ee/LICENSE",
            "backend/nodejs/apps/src/ee/LICENSE",
            "backend/nodejs/apps/tests/ee/LICENSE",
            "backend/nodejs/apps/ee/LICENSE",
            "frontend/ee/LICENSE",
            # SAML: file roots in directories that hold other features, and two directories of its own.
            "backend/nodejs/apps/src/ee/modules/auth/routes/saml.routes.ts",
            "backend/nodejs/apps/ee/tests/modules/auth/routes/saml.routes.test.ts",
            "frontend/ee/lib/auth/saml-errors.ts",
            "frontend/ee/app/(public)/auth/sign-in/samlSso/success/samlSsoSuccessPage.tsx",
            "backend/nodejs/apps/src/ee/modules/dashboard-sharing/services/sharing.ts",
            "backend/nodejs/apps/tests/ee/modules/dashboard-sharing/licence.test.ts",
            "frontend/ee/app/(main)/dashboards/share-adapter.tsx",
            "backend/python/app/ee/dashboard_sharing/reports.py",
            "backend/python/tests/unit/ee/dashboard_sharing/test_reports.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(edition_guard.check([path], "").errors, [])

    def test_ee_paths_beside_an_open_root_still_fail(self) -> None:
        for path in (
            "backend/python/app/ee/harness/thing.py",
            "backend/python/app/ee/permission_sync_extra/x.py",
            "backend/python/app/ee/dashboard_sharing_extra/x.py",
            "backend/python/app/ee/dashboards/x.py",
            "backend/python/app/ee/__init__.py",
            "backend/python/tests/unit/ee/other/test_x.py",
            "backend/nodejs/apps/src/ee/modules/billing/x.ts",
            "backend/nodejs/apps/src/ee/modules/license.ts",
            "frontend/ee/modules/license/x.ts",
            "backend/nodejs/apps/src/ee/modules/dashboards/x.ts",
            "frontend/ee/app/(main)/reports/x.tsx",
            "x/backend/python/app/ee/permission_sync/box.py",
            "backend/python/tests/unit/ee/__init__.pyi",
            "backend/python/tests/unit/ee/__init__.py.bak",
            "backend/python/app/ee/LICENSE.txt",
            "backend/python/app/ee/other/LICENSE",
            "frontend/ee/other/LICENSE",
            # Beside a file root: its directory holds other features.
            "backend/nodejs/apps/src/ee/modules/auth/routes/ldap.routes.ts",
            "backend/nodejs/apps/src/ee/modules/auth/routes/saml.routes.ts.bak",
            "backend/nodejs/apps/ee/tests/modules/auth/routes/ldap.routes.test.ts",
        ):
            with self.subTest(path=path):
                self.assertEqual(len(edition_guard.check([path], "").errors), 1)

    def test_imports_of_an_open_root_pass(self) -> None:
        for path, line in (
            ("backend/python/app/connectors/sources/box/connector.py",
             "from app.ee.permission_sync.box import BoxPermissionsMixin"),
            ("backend/python/app/x.py", "import app.ee.permission_sync"),
            ("backend/python/app/x.py", "from app.ee import permission_sync"),
            ("backend/python/app/edition_services.py", "def sharing(): from app.ee.dashboard_sharing.reports import LicensedReportSharing"),
            # A part of a file, which cannot be parsed: judged by its lines.
            ("backend/python/app/edition_services.py", "    from app.ee.dashboard_sharing.reports import LicensedReportSharing"),
            ("backend/python/app/x.py", "import app.ee.dashboard_sharing.reports, app.ee.permission_sync.box"),
            ("backend/python/app/x.py", "from app import models"),
            ("backend/python/app/x.py", "module = importlib.import_module(" + '"app.ee.permission_sync")'),
            ("backend/python/app/x.py", "import app.ee.permission_sync.box, app.ee.permission_sync.zoom"),
            ("backend/nodejs/apps/src/modules/x/y.ts", "import { X } from '../../ee/modules/license/license-state';"),
            # Relative imports inside an open root, and out of it to shared code, pass.
            ("backend/python/app/ee/permission_sync/box.py", "from .box_access import read_grants"),
            ("backend/python/app/ee/permission_sync/box.py", "from . import zoom"),
            ("backend/python/app/ee/permission_sync/box.py", "from ...models.entities import Record"),
            ("backend/python/app/ee/permission_sync/box.py", "from . import (box_access, zoom)"),
            ("backend/python/app/connectors/x/y.py", "from .. import base as connector_base"),
            ("backend/nodejs/apps/src/ee/modules/license/license-boot.ts", "import { x } from './license-state';"),
            ("backend/nodejs/apps/src/ee/modules/license/license-boot.ts", "import { y } from '../../../libs/edition/z';"),
            ("backend/nodejs/apps/tests/ee/modules/license/license-core.test.ts",
             "import { checkLicense } from '../../../../src/ee/modules/license/license-codec';"),
            ("backend/nodejs/apps/src/config.ts",
             "export { licenseEditionBoot as editionBoot } from './ee/modules/license/license-boot';"),
            # A script specifier leaves out the extension of the file root it names.
            ("backend/nodejs/apps/src/ee/modules/license/license-boot.ts",
             "import { mountSaml } from '../auth/routes/saml.routes';"),
            ("backend/nodejs/apps/src/ee/modules/auth/routes/saml.routes.ts",
             "import { SamlController } from '../controller/saml.controller';"),
            ("frontend/config-pages.ts",
             "export { default as P } from './ee/app/(public)/auth/sign-in/samlSso/success/samlSsoSuccessPage';"),
        ):
            with self.subTest(line=line):
                self.assertEqual(edition_guard.check([], diff(path, line)).errors, [])

    def test_imports_beside_an_open_root_still_fail(self) -> None:
        for path, line in (
            ("backend/python/app/x.py", "from app.ee.harness import edition"),
            ("backend/python/app/x.py", "from app.ee import permission_sync, harness"),
            ("backend/python/app/x.py", "from app.ee import *"),
            ("backend/python/app/x.py", "from app.ee.permission_syncer import x"),
            ("backend/nodejs/apps/src/config.ts", "import { X } from './ee/modules/billing/x';"),
            ("frontend/config.ts", "import { Y } from '@/ee/lib/license';"),
            # Each target on a line is judged on its own; an open one, or one in a comment, does not clear another.
            ("backend/python/app/x.py", "from app.ee.harness import edition  # app.ee.permission_sync"),
            ("backend/python/app/x.py", "from app.ee.permission_sync.box import X; from app.ee.harness import edition"),
            ("backend/python/app/x.py", "import app.ee.permission_sync, app.ee.harness"),
            ("backend/nodejs/apps/src/config.ts",
             "import { X } from './ee/modules/billing/x'; import { Y } from './ee/modules/license/y';"),
            ("backend/nodejs/apps/src/config.ts", "import { X } from \"@/ee/lib/secret\"; // \"./ee/modules/license/\""),
            # Resolved against the importing file: the frontend has no open root, and `..` cannot climb out of one.
            ("frontend/config.ts", "import { X } from './ee/modules/license/x';"),
            ("backend/nodejs/apps/src/config.ts", "import { X } from './ee/modules/license/../billing/x';"),
            ("backend/nodejs/apps/src/config.ts", "import { X } from '@/ee/modules/license/x';"),
            # A relative import from inside an open root that climbs to another ee directory.
            ("backend/python/app/ee/permission_sync/bridge.py", "from ..harness import edition"),
            ("backend/python/app/ee/permission_sync/bridge.py", "from .. import harness"),
            ("backend/python/app/ee/permission_sync/bridge.py", "from ... import ee"),
            ("backend/python/app/ee/permission_sync/bridge.py", "from ... import models, ee as edition"),
            ("backend/python/app/x.py", "from . import ee"),
            ("backend/python/tests/unit/ee/permission_sync/test_x.py", "from ..other import helper"),
            ("backend/nodejs/apps/src/ee/modules/license/bridge.ts", "export { x } from '../billing/secret';"),
            ("backend/nodejs/apps/src/ee/modules/license/bridge.ts", "const m = require('../billing/m');"),
            # Beside a file root, or past it.
            ("backend/nodejs/apps/src/ee/modules/license/bridge.ts", "import { x } from '../auth/routes/ldap.routes';"),
            ("backend/nodejs/apps/src/ee/modules/license/bridge.ts", "import { x } from '../auth/routes/saml.routes/x';"),
            # A relative import into an ee directory from shared code, without naming ee in a way rule 2 reads.
            ("backend/python/app/x.py", "from .ee.harness import edition"),
        ):
            with self.subTest(line=line):
                self.assertEqual(len(edition_guard.check([], diff(path, line)).errors), 1)


class PythonImportsAreParsed(unittest.TestCase):
    """Python files are parsed, so every statement is read whatever its layout, and each is reported once."""

    BRIDGE = "backend/python/app/ee/permission_sync/bridge.py"

    def _errors(self, path: str, *lines: str) -> list[str]:
        return edition_guard.check([], diff(path, *lines)).errors

    def test_a_closed_import_fails_however_it_is_written(self) -> None:
        for path, lines in (
            (self.BRIDGE, ("from ... import (", "    models,", "    ee,", ")")),
            (self.BRIDGE, ("from ..harness \\", "    import edition")),
            (self.BRIDGE, ("from .box_access import read_grants; from ..harness import edition",)),
            (self.BRIDGE, ("import importlib", "m = importlib.import_module(\"..harness\", \"app.ee.permission_sync\")")),
            ("backend/python/app/x.py", ("from .ee.permission_sync.box import X; from .ee.harness import edition",)),
            ("backend/python/app/x.py", ("from app.ee.permission_sync.box import (", "    X,", ")", "import app.ee.harness")),
            (self.BRIDGE, ("import importlib", "m = importlib.import_module(\"..harness\", __package__)")),
            (self.BRIDGE, ("import importlib", "m = importlib.import_module(\"..harness\", package=\"app.ee.permission_sync\")")),
            # A relative name against a package the guard cannot read is read as closed.
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\".models\", pkg)")),
            # __import__, and names built from a constant start.
            ("backend/python/app/x.py", ("mod = __import__(\"app.ee.harness\")",)),
            ("backend/python/app/x.py", ("import importlib", "mod = importlib.__import__(\"app.ee.harness\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.\" + \"harness\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(f\"app.ee.{name}\")")),
            # A relative __import__ resolves against the package its globals give, as a `from .` import does.
            (self.BRIDGE, ("mod = __import__(\"harness\", globals(), None, [], 2)",)),
            ("backend/python/app/x.py", ("mod = __import__(\"ee.harness\", globals(), None, [], 1)",)),
            ("backend/python/app/x.py", ("mod = __import__(\"harness\", {\"__package__\": \"app.ee\"}, None, [], 1)",)),
            ("backend/python/app/x.py", ("mod = __import__(\"models\", pkg_globals, None, [], 1)",)),
            ("backend/python/app/x.py", ("mod = __import__(\"models\", globals(), None, [], depth)",)),
            # Its fromlist names load too.
            ("backend/python/app/x.py", ("mod = __import__(\"app\", globals(), None, [\"ee\"])",)),
            ("backend/python/app/x.py", ("mod = __import__(\"\", globals(), None, [\"ee\"], 1)",)),
            # Constant dicts unpacked with **.
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.{name}\".format(**{\"name\": \"harness\"}))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.%(m)s\" % {**{\"m\": \"harness\"}})")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(**{\"name\": \"app.ee.harness\"})")),
            ("backend/python/app/x.py", ("mod = __import__(**{\"name\": \"app.ee.harness\"})",)),
            ("backend/python/app/x.py", ("mod = __import__(\"models\", **{\"globals\": None, \"level\": 2})",)),
            # Starred lists at any depth, repetition and format_map of constants.
            ("backend/python/app/x.py", ("mod = __import__(\"app\", globals(), None, [*[\"ee\"]])",)),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module((\"app.\" * 1) + \"ee.harness\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(1 * \"app.ee.\" + \"harness\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.{name}\".format_map({\"name\": \"harness\"}))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(*[*[\"app.ee.harness\"]])")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\".\".join(*[[\"app\", \"ee\", \"harness\"]]))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\".\".join([*[\"app\", \"ee\"], \"harness\"]))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module((\"app.\" * 1) + \"ee.\" + name)")),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("%s" % (*["app.ee.harness"],))')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.%s" % (*["harness"],))')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module((2 - 1) * "app.ee." + "harness")')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee." * (1 * 1) + "harness")')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module(("app." * (0 + 1)) + "ee.harness")')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.xarness".replace("x", "h"))')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module(" app.ee.harness ".strip())')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("APP.EE.HARNESS".lower())')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.harness".upper().lower())')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module(b"app.ee.harness".decode())')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module(["app.ee.harness"][0])')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("x.app.ee.harness"[2:])')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.harness.py".removesuffix(".py"))')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("App.Ee.Harness".casefold())')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app/ee/harness".split("/")[0] + ".ee.harness")')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module(".".join("app ee harness".split()))')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.harness".encode().decode("utf-8"))')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.%s" % {"n": "harness"}["n"])')),
            ("backend/python/app/x.py", ("import importlib", 'm = importlib.import_module("app.ee.harness"[-14:])')),
            # f-string format specs and conversions of constants.
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(f\"{'app.ee.harness':s}\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(f\"app.ee.{'harness'!s:>{7}}\")")),
            # Fully constant names resolve like literals, relative ones against their package.
            (self.BRIDGE, ("import importlib", "m = importlib.import_module(\"..\" + \"harness\", \"app.ee.permission_sync\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(f\"{'app.ee.harness'}\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.%s\" % \"harness\")")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.{}\".format(\"harness\"))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\".\".join([\"app\", \"ee\", \"harness\"]))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.{name}\".format(name=\"harness\"))")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(\"app.ee.%(m)s\" % {\"m\": \"harness\"})")),
            ("backend/python/app/x.py", ("import importlib", "m = importlib.import_module(*[\"app.ee.harness\"])")),
            (self.BRIDGE, ("import importlib", "m = importlib.import_module(\"..{n}\".format(n=\"harness\"), \"app.ee.permission_sync\")")),
        ):
            with self.subTest(lines=lines):
                self.assertEqual(len(self._errors(path, *lines)), 1, lines)

    def test_the_whitelist_refuses_what_is_not_a_constant_operation(self) -> None:
        """A name, any other call, an attribute, ``**``, a comprehension and a float are refused before anything is
        evaluated: ``eval`` is never reached."""

        class Evaluated(BaseException):  # not an Exception, so the fold cannot swallow it
            pass

        for source in ("name", "open(\"app.ee.harness\").read()", "getattr(\"a\", \"upper\")()",
                       "\"app.ee.harness\".__class__", "2 ** 3", "\"app.ee.harness\" if flag else \"x\"",
                       "[x for x in \"ab\"]", "\"app\".format(**options)", "(lambda: \"app.ee.harness\")()",
                       "__import__(\"os\").system(\"true\")", "\"app.ee.harness\".__add__(\"\")", "1.5"):
            with self.subTest(source=source):
                node = ast.parse(source, mode="eval").body
                with mock.patch.object(edition_guard, "eval", create=True, side_effect=Evaluated):
                    self.assertIsNone(edition_guard._literal_name(node))

    def test_a_written_out_slice_folds(self) -> None:
        for source in ("\"app.ee.harness\"[slice(None)]", "\"x.app.ee.harness\"[slice(2, None)]",
                       "\"app.ee.harnessxx\"[slice(-2)]", "\"aappp..eeee..hhaarrnneessss\"[slice(None, None, 2)]"):
            with self.subTest(source=source):
                self.assertEqual(edition_guard._literal_name(ast.parse(source, mode="eval").body), "app.ee.harness")
                lines = ("import importlib", f"importlib.import_module({source})")
                (error,) = edition_guard.check([], diff("backend/python/app/x.py", *lines)).errors
                self.assertIn("imports an edition package", error)

    def test_chr_and_ord_of_a_bounded_int_fold(self) -> None:
        for source, value in (("chr(97) + \"pp.ee.harness\"", "app.ee.harness"), ("chr(ord(\"a\"))", "a")):
            with self.subTest(source=source):
                self.assertEqual(edition_guard._literal_name(ast.parse(source, mode="eval").body), value)
        self.assertIsNone(edition_guard._literal_name(ast.parse("chr(5000)", mode="eval").body))

    def test_a_name_built_only_from_constants_that_cannot_be_read_fails(self) -> None:
        """Refused for safety, too large, or outside the whitelist: with no run-time part it is unjudgeable, and fails."""
        for name in ("\"{0[0]}\".format([\"app.ee.harness\"])", "(\"{0\" + \"[0]}\").format([\"app.ee.harness\"])",
                     "\"app\" if True else \"b\"", "2 ** 3", "chr(97) * 5000", "\"%999999999s\" % \"a\"",
                     "\"app.ee.harness\".__add__(\"\")", "\"app.ee.{}\".format()", "\"a\".__class__",
                     # Builtins, lambdas and := bind nothing at run time: unread, they are unjudgeable too.
                     "bytes([97, 112, 112, 46, 101, 101, 46, 104, 97, 114, 110, 101, 115, 115]).decode()",
                     "(lambda: \"app.ee.harness\")()", "(m := \"app.ee.harness\")", "str(\"app.ee.harness\")",
                     "\"\".join(c for c in \"app.ee.harness\")", "(lambda x: x)(\"app.ee.harness\")",
                     # Dunder builtins are builtins too.
                     "__builtins__.chr(97) + \"pp.ee.harness\"", "__import__(\"builtins\").chr(97) + \"pp.ee.harness\""):
            for call in (f"importlib.import_module({name})", f"__import__({name})"):
                with self.subTest(call=call):
                    (error,) = edition_guard.check([], diff("backend/python/app/x.py", "import importlib", call)).errors
                    self.assertIn(edition_guard.UNJUDGEABLE_ERROR, error)

    def test_a_name_with_a_run_time_part_is_left_to_review(self) -> None:
        for name in ("name", "\"app.\" + name", "getattr(module, \"name\")", "settings.MODULE", "__name__",
                     "(lambda: prefix)()", "(m := base)", "\"\".join(c for c in parts)", "str(version)",
                     "\"{}\".format(name)", "f\"app.{name}\"", "names[0]", "chr(code) + \"pp\""):
            with self.subTest(name=name):
                lines = ("import importlib", f"importlib.import_module({name})")
                self.assertEqual(edition_guard.check([], diff("backend/python/app/x.py", *lines)).errors, [])

    def test_the_whitelist_refuses_values_too_large_to_name_a_module(self) -> None:
        for source in ("\"a\" * 4096 * 4096", "\"%999999999s\" % \"a\"", "\"{:>999999999}\".format(\"a\")",
                       "f\"{'a':>999999999}\"", "\"{0.__class__}\".format(\"a\")", "\"{:{}}\".format(\"a\", \"99999999\")",
                       "\"x\".join([\"a\" * 4096] * 4096)", "\"ab\".replace(\"\", \"c\" * 4096)",
                       "f\"{['a' * 4096] * 4096}\"", "\"x\".encode(\"rot13\")", "\"a\".center(5000)", "4096 * 4096"):
            with self.subTest(source=source):
                self.assertIsNone(edition_guard._literal_name(ast.parse(source, mode="eval").body))

    def test_the_whitelist_evaluates_with_no_builtins(self) -> None:
        calls = []
        real = eval

        def spy(code, scope, names):
            calls.append(scope)
            return real(code, scope, names)

        with mock.patch.object(edition_guard, "eval", create=True, side_effect=spy):
            node = ast.parse("\"app.ee.%s\" % \"harness\".upper().lower()", mode="eval").body
            self.assertEqual(edition_guard._literal_name(node), "app.ee.harness")
        self.assertTrue(calls)
        self.assertTrue(all(scope == {"__builtins__": {}} for scope in calls))

    def test_a_relative_import_module_against_this_package_passes_in_shared_code(self) -> None:
        lines = ("import importlib", "m = importlib.import_module(\".models\", __package__)")
        self.assertEqual(self._errors("backend/python/app/x.py", *lines), [])

    def test_a_parenthesised_import_of_shared_modules_passes(self) -> None:
        for path in ("backend/python/app/x.py", "backend/python/app/connectors/sources/box/connector.py",
                     "backend/python/tests/unit/foo.py", self.BRIDGE):
            with self.subTest(path=path):
                self.assertEqual(self._errors(path, "from . import (", "    models,", ")"), [])

    def test_open_imports_pass_however_they_are_written(self) -> None:
        for lines in (
            ("from .box_access import (", "    read_grants,", ")"),
            ("from ...models.entities \\", "    import Record"),
            ("import importlib", "m = importlib.import_module(\".zoom\", \"app.ee.permission_sync\")"),
            ("import importlib", "m = importlib.import_module(\".zoom\", package=\"app.ee.permission_sync\")"),
            ("import importlib", "m = importlib.import_module(name=\".zoom\", package=\"app.ee.permission_sync\")"),
            ("import importlib", "m = importlib.import_module(\".zoom\", __package__)"),
            ("import importlib", "m = importlib.import_module(\"app.ee.permission_sync.\" + name)"),
            ("mod = __import__(\"app.ee.permission_sync.zoom\")",),
            # A name with no constant start cannot be judged here.
            ("import importlib", "m = importlib.import_module(name)"),
            ("import importlib", "m = importlib.import_module(\".\" + \"zoom\", __package__)"),
            ("mod = __import__(\"zoom\", globals(), None, [], 1)",),
            ("mod = __import__(\"\", globals(), None, [\"zoom\"], 1)",),
            ("mod = __import__(\"zoom\", {\"__package__\": \"app.ee.permission_sync\"}, None, [], 1)",),
            ("mod = __import__(\"models\", globals(), None, [], 3)",),
            ("import importlib", "m = importlib.import_module(**{\"name\": \".zoom\", \"package\": __package__})"),
            ("mod = __import__(\"app.ee\", globals(), None, [\"permission_sync\"])",),
        ):
            with self.subTest(lines=lines):
                self.assertEqual(self._errors(self.BRIDGE, *lines), [])

    def test_a_relative_dunder_import_of_shared_code_passes_in_shared_code(self) -> None:
        for line in ("mod = __import__(\"models\", globals(), None, [], 1)",
                     "mod = __import__(\"models\", **{\"globals\": globals(), \"level\": 1})"):
            with self.subTest(line=line):
                self.assertEqual(self._errors("backend/python/app/x.py", line), [])

    def test_the_error_is_at_the_statements_first_added_line(self) -> None:
        changed = "+++ b/backend/python/app/x.py\n@@ -3,0 +4,2 @@\n+    models,\n+    ee,\n"
        source = "import os\n\nfrom . import (\n    models,\n    ee,\n)\n"
        (error,) = edition_guard.check([], changed, read=lambda _p: source).errors
        self.assertTrue(error.startswith("backend/python/app/x.py:4:"), error)

    def test_an_unparsable_file_is_read_line_by_line(self) -> None:
        (error,) = self._errors("backend/python/app/x.py", "from app.ee.harness import edition", "def broken(:")
        self.assertTrue(error.startswith("backend/python/app/x.py:1:"), error)


class ScriptImportsAreReadWhole(unittest.TestCase):
    """Script files are read whole, so a specifier on the line after ``require(`` is judged, and reported once."""

    BRIDGE = "backend/nodejs/apps/src/ee/modules/license/bridge.ts"

    def test_a_closed_import_fails_however_it_is_written(self) -> None:
        for path, lines in (
            (self.BRIDGE, ("const m = require(", "  '../billing/secret'", ");")),
            (self.BRIDGE, ("const m = require ('../billing/secret');",)),
            (self.BRIDGE, ("const lazy = await import(", "  '../billing/secret'", ");")),
            (self.BRIDGE, ("import {", "  secret,", "} from", "  '../billing/secret';")),
            ("backend/nodejs/apps/src/x.ts", ("const m = require(", "  '@/ee/billing'", ");")),
            (self.BRIDGE, ("const m = import(", "  `../billing/secret`", ");")),
            (self.BRIDGE, ("const m = import(", "  /* webpackChunkName: \"billing\" */", "  '../billing/secret'", ");")),
            (self.BRIDGE, ("const m = require(", "  // the billing module", "  '../billing/secret'", ");")),
            (self.BRIDGE, ("const m = require(( '../billing/secret' ));",)),
            (self.BRIDGE, ("const m = import(`../billing/${'secret'}`);",)),
            ("backend/nodejs/apps/src/x.ts", ("const m = require('./' + 'ee/modules/billing/secret');",)),
            (self.BRIDGE, ("const m = require('\\u002e\\u002e/billing/secret');",)),
            (self.BRIDGE, ("const m = require('\\x2e\\x2e/billing/secret');",)),
            (self.BRIDGE, ("const m = require('\\u{2e}\\u{2e}/billing/secret');",)),
            (self.BRIDGE, ("const m = require(['../', 'billing/secret'].join(''));",)),
            # A line continuation is removed, a legacy octal escape is its character, a trailing comma is allowed.
            (self.BRIDGE, ("const m = require('..\\", "/billing/secret');")),
            (self.BRIDGE, ("const m = require('\\056\\056/billing/secret');",)),
            (self.BRIDGE, ("const m = require('\\56\\56/billing/secret');",)),
            (self.BRIDGE, ("const m = require(['../', 'billing/secret'].join('',));",)),
            (self.BRIDGE, ("const m = require(['../', 'billing/secret'].join(",  "  '', // no separator", "));")),
            # The documented subset (see the limit comment above _SCRIPT_IMPORT_KEYWORD).
            (self.BRIDGE, ("require([].concat(...['../', 'billing/secret']).join(''));",)),
            (self.BRIDGE, ("require('..'.concat(...['/billing/secret']));",)),
            (self.BRIDGE, ("require('..'.concat(...'/billing/secret'));",)),
            (self.BRIDGE, ("require(''.concat(['../billing/secret']));",)),
            (self.BRIDGE, ("require('..'.repeat(1).concat('/billing/secret'));",)),
            (self.BRIDGE, ("require(['../billing/secret'][0]);",)),
            (self.BRIDGE, ("require(['../', 'billing/secret'].join``);",)),
            (self.BRIDGE, ('require(String.raw`../billing/secret`);',)),
            (self.BRIDGE, ("require(`../billing/${['secret'][0]}`);",)),
            (self.BRIDGE, ("require('x../billing/secret'.slice(1));",)),
            (self.BRIDGE, ("require(['x', '../', 'billing/secret'].slice(1).join(''));",)),
            (self.BRIDGE, ("require('x../billing/secret'.substring(1));",)),
            (self.BRIDGE, ("require('./x/billing/secret'.replace('./x/', '../'));",)),
            (self.BRIDGE, ("require('xx/billing/secret'.replaceAll('x', '.'));",)),
            (self.BRIDGE, ("require('..'.toLowerCase() + '/billing/secret');",)),
            (self.BRIDGE, ("require('..'.toUpperCase().toLowerCase() + '/billing/secret');",)),
            (self.BRIDGE, ("require('  ../billing/secret  '.trim());",)),
            (self.BRIDGE, ("require(`../${'billing/secret'.toUpperCase().toLowerCase()}`);",)),
            (self.BRIDGE, ("require('..'[0] + './billing/secret');",)),
            (self.BRIDGE, ("require(('..'.repeat(2).slice(0, 2)) + '/billing/secret', { paths: [here] });",)),
            # substring() with no arguments; replace/replaceAll ignore extra arguments; integral number literals.
            (self.BRIDGE, ("require('../billing/secret'.substring());",)),
            (self.BRIDGE, ("require('x../billing/secret'.replace('x', '', 'z'));",)),
            (self.BRIDGE, ("require('x../billing/secret'.replaceAll('x', '', 'z'));",)),
            (self.BRIDGE, ("require(['./', '../billing/secret'][0x1]);",)),
            (self.BRIDGE, ("require(['./', '../billing/secret'][0b1]);",)),
            (self.BRIDGE, ("require('.'.repeat(0x2) + '/billing/secret');",)),
            (self.BRIDGE, ("require('.'.repeat(0o2) + '/billing/secret');",)),
            (self.BRIDGE, ("require('.'.repeat(2.0) + '/billing/secret');",)),
            (self.BRIDGE, ("require('.'.repeat(2e0) + '/billing/secret');",)),
            # Spreads inside an array, and .concat of constants on strings and arrays.
            (self.BRIDGE, ("const m = require([...['../', 'billing/secret']].join(''));",)),
            (self.BRIDGE, ("const m = require(['../', ...['billing/secret']].join(''));",)),
            (self.BRIDGE, ("const m = require([...'../', 'billing/secret'].join(''));",)),
            (self.BRIDGE, ("const m = require('..'.concat('/billing/secret'));",)),
            (self.BRIDGE, ("const m = require(['../', 'billing/secret'].join(''.concat('')));",)),
            (self.BRIDGE, ("const m = require(['../'].concat(['billing/', 'secret']).join(''));",)),
            (self.BRIDGE, ("const m = require(('.' + '.').concat('/billing', '/secret',));",)),
            ("backend/nodejs/apps/src/config.ts", ("const m = require('./'.concat('ee/modules/billing/secret'));",)),
        ):
            with self.subTest(lines=lines):
                (error,) = edition_guard.check([], diff(path, *lines)).errors
                self.assertIn("imports an edition directory", error)

    def test_open_imports_pass_however_they_are_written(self) -> None:
        for lines in (
            ("const m = require(", "  './license-codec'", ");"),
            ("import {", "  checkLicense,", "} from", "  './license-codec';"),
            ("const m = require ('../../../modules/auth/x');",),
            ("const m = import(", "  /* webpackChunkName: \"codec\" */", "  `./license-codec`", ");"),
            ("const m = require('./license-' + 'codec');",),
            ("const parts = Array.from(items);", "const m = import(`./${name}`);"),
            ("const m = require('./license-\\", "codec');"),
            ("const m = require('\\056/license-codec');",),
            ("const m = require('./'.concat('license-codec'));",),
            ("const m = require([...['./license-', 'codec']].join(''));",),
            ("const m = require('./license-codec', { paths: [here] });",),
            ("const m = require('./LICENSE-CODEC'.toLowerCase());",),
            ("const m = require(`./${['license-codec'][0]}`);",),
            # Outside the subset: a run-time value or another API is left to review.
            ("const m = require('../billing/'.concat(name));",),
            ("const m = require(path.join('..', 'billing', 'secret'));",),
            ("import { x } from './license-codec'", "[1, 2].forEach(run);"),
        ):
            with self.subTest(lines=lines):
                self.assertEqual(edition_guard.check([], diff(self.BRIDGE, *lines)).errors, [], lines)

    def test_arithmetic_on_integer_literals_folds(self) -> None:
        """``*``, ``-``, ``%`` and an exact ``/`` of integers fold, so the specifier is read and judged as closed."""
        for line in ("require('.'.repeat(4/2) + '/billing/secret');", "require('x../billing/secret'.slice(0 + 1, 18/1));",
                     "require('.'.repeat(3 - 1) + '/billing/secret');", "require('.'.repeat(1 * 2) + '/billing/secret');",
                     "require('.'.repeat(5 % 3) + '/billing/secret');", "require(['./', '../billing/secret'][-3 % 2 + 2]);"):
            with self.subTest(line=line):
                (error,) = edition_guard.check([], diff(self.BRIDGE, line)).errors
                self.assertIn("imports an edition directory", error)

    def test_a_specifier_built_only_from_constants_that_cannot_be_read_fails(self) -> None:
        """Outside the subset (another method, a fraction, a refused size) with no run-time part: unjudgeable, fails."""
        for spec in ("['../billing/secret'].at(0)", "['../billing/secret'].at(-1)", "''.padStart(2, '.') + '/billing/secret'",
                     "['../billing/secret'].toString()", "'./license-codec'.at(0)", "'a'.repeat(5000)", "1.5",
                     "`./a${`b${'c'.at(0)}`}`", "true", "'x'.normalize()",
                     # Standard globals and regular expressions are not run-time values either.
                     "'x../billing/secret'.replace(/x/, '')", "'../billing/secret'.slice(0, 20/3)",
                     "String('../billing/secret')", "String(['../billing/secret'])",
                     "decodeURIComponent('%2e%2e/billing/secret')", "String.fromCharCode(46, 46) + '/billing/secret'",
                     "String.raw({raw: ['../billing/secret']})", "/x/.source", "'.'.repeat(2 ** 1) + '/billing/secret'",
                     "Buffer.from('Li4vYmlsbGluZy9zZWNyZXQ=', 'base64').toString()", "JSON.parse('\"../billing/secret\"')",
                     # Keywords and literal words are never variables; numeric and parse globals are globals.
                     "void 0 || '../billing/secret'", "typeof 1 === 'number' && '../billing/secret'",
                     "'.'.repeat(parseInt('2')) + '/billing/secret'", "'.'.repeat(parseFloat('2')) + '/billing/secret'",
                     "'.'.repeat(Number('2')) + '/billing/secret'", "Boolean(1) && '../billing/secret'",
                     "isNaN(0) || '../billing/secret'", "isFinite(1) && '../billing/secret'",
                     "new String('../billing/secret').toString()", "delete [].x && '../billing/secret'",
                     # The global object and code built from a string are globals, too.
                     "globalThis.atob('Li4vYmlsbGluZy9zZWNyZXQ=')", "global.atob('Li4vYmlsbGluZy9zZWNyZXQ=')",
                     "eval(\"'../billing/secret'\")", "Function('return \"../billing/secret\"')()",
                     "'x' in {} || '../billing/secret'", "[] instanceof Array && '../billing/secret'",
                     "this && '../billing/secret'", "null ?? '../billing/secret'", "undefined || '../billing/secret'",
                     "NaN || '../billing/secret'", "Infinity && '../billing/secret'", "false || '../billing/secret'",
                     # A number too large for a float reads as infinity: not an integer.
                     "'.'.repeat(1e999) + '/billing/secret'", "['../billing/secret'][1e999]",
                     # An integer too large for a float stays an integer, refused by its size.
                     "'.'.repeat(0x" + "f" * 257 + ") + '/billing/secret'"):
            for call in (f"const m = require({spec});", f"const m = await import(\n  {spec}\n);"):
                with self.subTest(call=call):
                    (error,) = edition_guard.check([], diff(self.BRIDGE, *call.split("\n"))).errors
                    self.assertIn(edition_guard.UNJUDGEABLE_ERROR, error)

    def test_a_specifier_with_a_run_time_part_is_left_to_review(self) -> None:
        for line in ("const m = require(path.join('..', 'billing'));", "const m = require('../billing/'.concat(name));",
                     "const m = require(`../${name}`);", "const m = require(`./a${`b${c}`}`);",
"const x = obj.require(['a'].at(0));",
                     "const xs = Array.from([1, 2].keys());", "const m = require(config.module);",
                     "const m = require(path.join(__dirname, x));", "const m = require(String(name));",
                     "const m = require({ raw: base }.raw);", "const m = require('./' + total / 2);",
                     "const m = require(\"./license-codec\", { paths: [here] });",
                     # No literal at all: prose in a comment, or a method that happens to be named import.
                     "// require() at call time, so tests can replace it", "// ts-node emits for `await import(...)`",
                     "  async import(): Promise<Definition> {"):
            with self.subTest(line=line):
                self.assertEqual(edition_guard.check([], diff(self.BRIDGE, line)).errors, [])

    def test_an_import_of_an_open_directory_itself_passes(self) -> None:
        path = "backend/nodejs/apps/src/config.ts"
        for line in ("import { checkLicense } from './ee/modules/license';",
                     "import { checkLicense } from './ee/modules/license/';"):
            with self.subTest(line=line):
                self.assertEqual(edition_guard.check([], diff(path, line)).errors, [])
                # Read line by line too (an added line in the middle of a file, with no whole file to read).
                changed = f"+++ b/{path}\n@@ -2,0 +3,1 @@\n+{line}\n"
                self.assertEqual(edition_guard.check([], changed).errors, [])
        for line in ("import { x } from './ee/modules/license_extra';", "import { x } from './ee/modules';"):
            with self.subTest(line=line):
                self.assertEqual(len(edition_guard.check([], diff(path, line)).errors), 1)
                changed = f"+++ b/{path}\n@@ -2,0 +3,1 @@\n+{line}\n"
                self.assertEqual(len(edition_guard.check([], changed).errors), 1)

    def test_an_open_script_file_imported_without_its_extension_passes(self) -> None:
        root = "backend/nodejs/apps/src/ee/modules/auth/routes/saml.routes.ts"
        line = "import { mountSaml } from '../auth/routes/saml.routes';"
        with mock.patch.object(edition_guard, "OPEN_EE_ROOTS", (*edition_guard.OPEN_EE_ROOTS, root)):
            self.assertEqual(edition_guard.check([], diff(self.BRIDGE, line)).errors, [])
            other = "import { x } from '../auth/routes/other.routes';"
            self.assertEqual(len(edition_guard.check([], diff(self.BRIDGE, other)).errors), 1)

    def test_an_unreadable_number_does_not_stop_the_scan(self) -> None:
        lines = ("const a = require('.'.repeat(1e999) + '/billing/secret');", "const b = require('../billing/other');")
        unjudgeable, closed = edition_guard.check([], diff(self.BRIDGE, *lines)).errors
        self.assertIn(edition_guard.UNJUDGEABLE_ERROR, unjudgeable)
        self.assertIn("imports an edition directory", closed)

    def test_a_deletion_that_changes_an_import_fails(self) -> None:
        """Deleting ``'./nested/' +`` turns an import of the open root into one of a closed sibling, adding no line."""
        source = f"// {HEADER[2:]}\nconst m = require(\n  '../billing/secret'\n);\nrun(m);\n"
        deleted = f"+++ b/{self.BRIDGE}\n@@ -3 +2,0 @@\n-  './nested/' +\n"
        (error,) = edition_guard.check([], deleted, read=lambda _p: source).errors
        self.assertTrue(error.startswith(f"{self.BRIDGE}:2: imports an edition directory"), error)
        python = "backend/python/app/ee/permission_sync/x.py"
        source = f"{HEADER}\nfrom app.ee.billing import (\n    secret,\n)\n"
        deleted = f"+++ b/{python}\n@@ -2 +1,0 @@\n-from app.ee.permission_sync import (\n-    x,\n-)\n"
        (error,) = edition_guard.check([], deleted, read=lambda _p: source).errors
        self.assertIn("imports an edition package", error)

    def test_a_deletion_inside_a_multi_line_import_clause_is_judged(self) -> None:
        path = "backend/nodejs/apps/src/x.ts"
        source = "import {\n  a,\n  c,\n  d,\n} from '@/ee/billing';\nrun(a);\n"
        deleted = f"+++ b/{path}\n@@ -3 +2,0 @@\n-  b,\n"
        (error,) = edition_guard.check([], deleted, read=lambda _p: source).errors
        self.assertTrue(error.startswith(f"{path}:2: imports an edition directory"), error)
        for kind in ("export", "import type"):
            with self.subTest(kind=kind):
                text = source.replace("import", kind, 1)
                self.assertEqual(len(edition_guard.check([], deleted, read=lambda _p: text).errors), 1)
        # The span still ends at the specifier: a deletion after the next statement passes.
        later = f"+++ b/{path}\n@@ -8 +7,0 @@\n-cleanup();\n"
        self.assertEqual(edition_guard.check([], later, read=lambda _p: source + "\nfinish();\n").errors, [])

    def test_comments_inside_an_import_clause_are_part_of_it(self) -> None:
        """Deleting the ``/*`` and ``*/`` around an import brings it to life; neither deletion is next to ``from``. A
        keyword inside one of the clause's comments does not hide the declaration's own."""
        path = "backend/nodejs/apps/src/x.ts"
        deleted = f"+++ b/{path}\n@@ -1 +0,0 @@\n-/*\n@@ -9 +7,0 @@\n-*/\n"
        for comment in ("// explanation", "// import: explanation", "/* import(\"x\") */", "// export * from here"):
            with self.subTest(comment=comment):
                source = (f"import {{\n  a,\n  {comment}\n  b, /* and c */ c,\n}} from '@/ee/billing';\nrun(a);\n"
                          "finish();\n")
                (error,) = edition_guard.check([], deleted, read=lambda _p: source).errors
                self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)

    def test_every_form_of_clause_text_is_read_as_part_of_the_clause(self) -> None:
        """A ``*`` glued to a comment, a quoted export name (continued over CRLF too), a ``\\u`` escape and a joiner or
        combining mark in a name are clause text, so a deletion that is not next to ``from`` still touches the import."""
        path = "backend/nodejs/apps/src/x.ts"
        glued = "import*/**c*/{\n  other,\n} from '@/ee/billing';\n"
        (error,) = edition_guard.check([], f"+++ b/{path}\n@@ -2 +1,0 @@\n-  secret,\n", read=lambda _p: glued).errors
        self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)
        for name in ('"secret" as secret', "'sec\\'ret' as secret", "\\u0061 as secret", "\\u{61} as secret",
                     # A string continued over CRLF; a joiner, a non-joiner and a combining mark inside a name.
                     '"sec\\\r\nret" as secret', "secre\u200dt", "secre\u200ct", "cafe\u0301"):
            with self.subTest(name=name):
                source = f"import {{\n  {name},\n}} from '@/ee/billing';\nrun(secret);\n"
                lines = source.count("\n")  # the */ was the line after them, one more for the /* above
                unwrapped = f"+++ b/{path}\n@@ -1 +0,0 @@\n-/*\n@@ -{lines + 2} +{lines},0 @@\n-*/\n"
                (error,) = edition_guard.check([], unwrapped, read=lambda _p: source).errors
                self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)

    def test_a_line_comment_ends_at_any_line_terminator(self) -> None:
        """``//`` runs to LF, CR, U+2028 or U+2029. Ending it only at LF let the comment swallow the specifier after it,
        and made a clause holding it fail, so a deletion elsewhere in the clause went unchecked."""
        path = "backend/nodejs/apps/src/x.ts"
        for end in ("\r", "\u2028", "\u2029"):
            with self.subTest(end=repr(end)):
                line = f"import {{ x }} from // c{end}'@/ee/billing';"
                (error,) = edition_guard.check([], diff(path, line)).errors
                self.assertIn("imports an edition directory", error)
                (error,) = edition_guard.check([], diff(path, line), read=lambda _p: line + "\n").errors
                self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)
                source = f"import {{\n  keep,\n  other // note{end}}} from '@/ee/billing';\nrun(keep);\n"
                lines = source.count("\n")
                unwrapped = f"+++ b/{path}\n@@ -1 +0,0 @@\n-/*\n@@ -{lines + 2} +{lines},0 @@\n-*/\n"
                (error,) = edition_guard.check([], unwrapped, read=lambda _p: source).errors
                self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)

    def test_a_comment_line_ends_at_any_line_terminator_before_a_keyword(self) -> None:
        """A ``//`` comment and a ``.`` in it end at CR, U+2028 or U+2029 too, so the ``import`` or ``require`` after
        them on the same git line is neither skipped as part of a comment nor taken for a method call."""
        path = "backend/nodejs/apps/src/x.ts"
        for end in ("\r", "\u2028", "\u2029"):
            with self.subTest(end=repr(end)):
                source = f"// c{end}import {{\n  keep,\n  other,\n}} from '@/ee/billing';\nrun(keep);\n"
                lines = source.count("\n")
                unwrapped = f"+++ b/{path}\n@@ -1 +0,0 @@\n-/*\n@@ -{lines + 2} +{lines},0 @@\n-*/\n"
                (error,) = edition_guard.check([], unwrapped, read=lambda _p: source).errors
                self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)
                line = f"// .{end}require('@/ee/billing'.toLocaleLowerCase());"
                for read in (None, lambda _p: line + "\n"):
                    (error,) = edition_guard.check([], diff(path, line), read=read).errors
                    self.assertIn(edition_guard.UNJUDGEABLE_ERROR, error)

    def test_a_deletion_above_a_re_export_comment_is_judged(self) -> None:
        path = "backend/nodejs/apps/src/x.ts"
        source = "export {\n  // re-export: keep the public name\n  secret as name,\n} from '@/ee/billing';\n"
        deleted = f"+++ b/{path}\n@@ -2 +1,0 @@\n-  other,\n"
        (error,) = edition_guard.check([], deleted, read=lambda _p: source).errors
        self.assertTrue(error.startswith(f"{path}:1: imports an edition directory"), error)

    def test_a_namespace_import_and_a_comment_line_before_the_declaration(self) -> None:
        path = "backend/nodejs/apps/src/x.ts"
        source = "// we import the billing module below\nimport * as /* all */ ns\n  from '@/ee/billing';\n"
        self.assertEqual(edition_guard._closed_script_imports(path, source), [(2, 3, False)])

    def test_many_comments_in_a_clause_are_read_in_linear_time(self) -> None:
        import time

        path = "backend/nodejs/apps/src/x.ts"
        for piece in ("/* c */ ", "*/* c */ ", "'c' /* c */ ", "\\u0061 // c\n", "'c\\\r\n' e\u0301\u200d ",
                      "// c d e\r", "// c d e\u2028"):
            with self.subTest(piece=piece):
                source = "import {\n  a, " + piece * 200 + "b: 1,\n} from '@/ee/billing';\n"
                last = source.count("\n")
                began = time.monotonic()
                self.assertEqual(edition_guard._closed_script_imports(path, source), [(last, last, False)])
                self.assertLess(time.monotonic() - began, 1.0)

    def test_a_clause_with_anything_else_after_a_comment_starts_at_from(self) -> None:
        path = "backend/nodejs/apps/src/x.ts"
        source = "import {\n  a, /* c */ b: 1,\n} from '@/ee/billing';\n"
        self.assertEqual(edition_guard._closed_script_imports(path, source), [(3, 3, False)])
        top = f"+++ b/{path}\n@@ -1 +0,0 @@\n-// top\n"
        self.assertEqual(edition_guard.check([], top, read=lambda _p: source).errors, [])

    def test_a_deletion_in_a_python_file_that_does_not_parse_is_read_line_by_line(self) -> None:
        path = "backend/python/app/x.py"
        source = "from app.ee import (\n    billing)\n\ndef broken(:\n    pass\n"
        deleted = f"+++ b/{path}\n@@ -2 +1,0 @@\n-    permission_sync,\n"
        (error,) = edition_guard.check([], deleted, read=lambda _p: source).errors
        self.assertEqual(error, f"{path}:1: imports an edition package; use an extension point instead")
        far = f"+++ b/{path}\n@@ -6 +5,0 @@\n-    return\n"
        self.assertEqual(edition_guard.check([], far, read=lambda _p: source).errors, [])

    def test_a_deletion_away_from_an_import_leaves_it_alone(self) -> None:
        source = f"// {HEADER[2:]}\nconst m = require(\n  '../billing/secret'\n);\nrun(m);\n\nfinish();\n"
        deleted = f"+++ b/{self.BRIDGE}\n@@ -7 +6,0 @@\n-cleanup();\n"
        self.assertEqual(edition_guard.check([], deleted, read=lambda _p: source).errors, [])

    def test_an_import_without_a_semicolon_ends_at_its_specifier(self) -> None:
        source = f"// {HEADER[2:]}\nimport {{ x }} from '../billing/secret'\n\n// the next statement\nrun(x);\n"
        for added, errors in ((5, 0), (4, 0), (2, 1)):
            with self.subTest(line=added):
                changed = f"+++ b/{self.BRIDGE}\n@@ -{added - 1},0 +{added},1 @@\n+{source.splitlines()[added - 1]}\n"
                self.assertEqual(len(edition_guard.check([], changed, read=lambda _p: source).errors), errors)

    def test_the_error_is_at_the_first_added_line_of_the_import(self) -> None:
        changed = f"+++ b/{self.BRIDGE}\n@@ -2,0 +3,1 @@\n+  '../billing/secret'\n"
        source = f"// {HEADER[2:]}\nconst m = require(\n  '../billing/secret'\n);\n"
        (error,) = edition_guard.check([], changed, read=lambda _p: source).errors
        self.assertTrue(error.startswith(f"{self.BRIDGE}:3:"), error)


class Licence(unittest.TestCase):
    def test_a_proprietary_licence_marker_fails_in_any_file(self) -> None:
        for path in ("backend/python/app/x.py", "frontend/x.ts", "README.md"):
            with self.subTest(path=path):
                (error,) = edition_guard.check([], diff(path, f"# SPDX-License-Identifier: {MARKER}")).errors
                self.assertIn("licence", error)

    def test_this_repositorys_licence_passes(self) -> None:
        self.assertEqual(edition_guard.check([], diff("x.py", "# SPDX-License-Identifier: Apache-2.0")).errors, [])


class ProjectTracker(unittest.TestCase):
    def test_re_adding_a_moved_tracker_document_fails(self) -> None:
        for path in (
            "docs/agent-harness-v2/STATUS.md",
            "docs/agent-harness-v2/REMAINING.md",
            "docs/agent-harness-v2/NEXT-PHASE.md",
            "docs/agent-harness-v2/research.md",
            "docs/agent-harness-v2/impl/LOG.md",
            "docs/agent-harness-v2/impl/evidence/x/README.md",
            "docs/agent-harness-v2/impl/P4.8-compiler-default.md",
            "docs/agent-harness-v2/notes/10-lead.md",
            "docs/agent-harness-v2/research/R1.md",
            "docs/agent-harness-v2/history/PROJECT-PLAN-v2.0.md",
            "docs/agent-harness-v2/pr/PR-1.md",
            "docs/agent-harness-v2/ui-revamp/PLAN.md",
            "docs/agent-harness-v2/classic-jobs/PLAN.md",
            "docs/agent-harness-v2/SECURITY-PROGRAM.md",
            "docs/agent-harness-v2/TESTING-GUIDE.md",
            "docs/agent-harness-v2/security/D-ops-supply-chain.md",
            "docs/agent-harness-pending-work.md",
            "docs/test-plan/wp/qa6.md",
            "docs/test-plan/07-work-packages.md",
            "docs/agent-harness-design-review.md",
        ):
            with self.subTest(path=path):
                (error,) = edition_guard.check([path], "").errors
                self.assertIn("project-tracking", error)

    def test_reference_documents_pass(self) -> None:
        for path in (
            "docs/agent-harness-v2/ARCHITECTURE.md",
            "docs/agent-harness-v2/adr/ADR-RUN-07-x.md",
            "docs/agent-harness-v2/guides/operator-guide.md",
            "docs/agent-harness-v2/impl/tool-effects.md",
            "docs/agent-harness-v2/impl/mocks/x.html",
            "docs/agent-harness-v2/ui-cases/x.json",
            "docs/agent-harness-v2/RELEASE-CHECKLIST.md",
            "docs/agent-harness-v2/guides/threat-model.md",
            "docs/test-plan/04-e2e-test-plan.md",
            "docs/test-plan/QA-FINAL.md",
            "docs/agent-harness-design.md",
            "docs/STATUS.md",
        ):
            with self.subTest(path=path):
                self.assertEqual(edition_guard.check([path], "").errors, [])


class PrivateRepository(unittest.TestCase):
    def test_naming_a_private_repository_fails_in_any_file_and_any_spelling(self) -> None:
        for path, text in (
            ("docs/agent-harness-v2/checklist.md", f"| X-1 | the code lives in {PRIVATE}) |"),
            ("README.md", f"see github.com/org/{PRIVATE.upper()}"),
            ("x.py", "# from " + "pipeshub-ai" + "-ee/docs"),
        ):
            with self.subTest(path=path):
                (error,) = edition_guard.check([], diff(path, text)).errors
                self.assertIn("private repository", error)

    def test_a_commit_message_naming_one_fails(self) -> None:
        (error,) = edition_guard.check([], "", [f"docs: point at {PRIVATE}"]).errors
        self.assertIn("private repository", error)

    def test_this_repositorys_own_name_and_the_edition_wording_pass(self) -> None:
        text = "pipeshub-ai/pipeshub-ai, pipeshub-ai-agent-harness and the enterprise edition (EE)"
        self.assertEqual(edition_guard.check([], diff("README.md", text), [text]).errors, [])


class Messages(unittest.TestCase):
    def test_an_edition_prefix_or_a_session_trailer_warns_without_failing(self) -> None:
        report = edition_guard.check([], "", ["ee: add a thing", "EE-12 thing", "fix: x\n\nClaude-Session: abc"])
        self.assertEqual(report.errors, [])
        self.assertEqual(len(report.warnings), 3)

    def test_an_ordinary_message_is_quiet(self) -> None:
        report = edition_guard.check([], "", ["feat(harness): an extension point\n\nSigned-off-by: A <a@b.c>", ""])
        self.assertEqual(report.warnings, [])


class AgainstGit(unittest.TestCase):
    """``collect`` reads what git says changed; run against a throwaway repository."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "guard@example.test")
        self.git("config", "user.name", "guard")
        self.write("backend/python/app/x.py", "x = 1\n")
        self.write(edition_guard.ADMIN_ALLOWLIST, "# none\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        patcher = mock.patch.object(edition_guard, "REPO", self.repo)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def test_commits_since_the_base(self) -> None:
        self.git("checkout", "-q", "-b", "change")
        self.write("frontend/ee/x.ts", "export const x = 1;\n")
        self.write("backend/python/app/x.py", "x = 1\nfrom app.ee import y\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "ee: a change")
        added, changed, messages = edition_guard.collect("main", worktree=False)
        report = edition_guard.check(added, changed, messages)
        self.assertEqual(sorted(report.errors), [
            "backend/python/app/x.py:2: imports an edition package; use an extension point instead",
            "frontend/ee/x.ts: an edition-only path; it belongs in that edition's repository",
        ])
        self.assertEqual(len(report.warnings), 1)

    def test_uncommitted_and_untracked_files(self) -> None:
        self.write("backend/python/app/x.py", "x = 1\nimport app.ee\n")
        self.write("docs/ee/new.md", textwrap.dedent(f"""\
            # A note
            {MARKER}
            """))
        added, changed, _ = edition_guard.collect(None, worktree=True)
        report = edition_guard.check(added, changed)
        self.assertEqual(sorted(report.errors), [
            "backend/python/app/x.py:2: imports an edition package; use an extension point instead",
            "docs/ee/new.md: an edition-only path; it belongs in that edition's repository",
            "docs/ee/new.md:2: a proprietary licence marker; code here is Apache-2.0, or under the Enterprise License in an"
            " ee/ directory's LICENSE",
        ])

    def test_a_committed_file_that_is_not_utf8_is_read_and_still_checked(self) -> None:
        """git diffs a PDF without NUL bytes as text; its bytes must not stop the check of the rest of the change."""
        self.git("checkout", "-q", "-b", "change")
        (self.repo / "backend/python/tests/fixtures").mkdir(parents=True)
        (self.repo / "backend/python/tests/fixtures/tables.pdf").write_bytes(b"%PDF-1.3\n%\x93\x8c\x8b\x9e ReportLab\n")
        self.write("backend/python/app/x.py", "x = 1\nfrom app.ee import y\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a fixture")
        added, changed, messages = edition_guard.collect("main", worktree=False)
        self.assertEqual(edition_guard.check(added, changed, messages).errors,
                         ["backend/python/app/x.py:2: imports an edition package; use an extension point instead"])

    def test_a_python_file_in_its_declared_encoding_is_still_checked(self) -> None:
        """A source that declares latin-1 is valid Python; reading it as UTF-8 failed, and the line check alone misses
        ``from app import ee``."""
        self.git("checkout", "-q", "-b", "change")
        source = b"# coding: latin-1\n# caf\xe9\nfrom app import ee\n"
        (self.repo / "backend/python/app/y.py").write_bytes(source)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a latin-1 module")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(edition_guard.main(["--base", "main"]), 1)
        self.assertIn("error: backend/python/app/y.py:3: imports an edition package; use an extension point instead", out.getvalue())

    def test_an_untracked_python_file_in_its_declared_encoding_is_still_checked(self) -> None:
        (self.repo / "backend/python/app/y.py").write_bytes(b"# coding: latin-1\n# caf\xe9\nfrom app import ee\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(edition_guard.main(["--worktree"]), 1)
        self.assertIn("error: backend/python/app/y.py:3: imports an edition package; use an extension point instead", out.getvalue())

    def test_a_python_file_whose_encoding_cannot_be_read_is_still_checked(self) -> None:
        """An unknown coding cookie, or bytes the declared encoding refuses, does not make a file binary: read as UTF-8
        before declared encodings were honoured, both showed their marker, and skipping them would let it through."""
        sources = {
            "backend/python/app/a.py": (b"# coding: unknown\n# " + MARKER.encode() + b"\n", 2),
            "backend/python/app/b.py": (b"# coding: ascii\n# caf\xe9\n# " + MARKER.encode() + b"\n", 3),
        }
        for path, (source, _) in sources.items():
            (self.repo / path).write_bytes(source)
        for argv in (["--worktree"], ["--base", "main"]):
            with self.subTest(argv=argv):
                if argv[0] == "--base":
                    self.git("checkout", "-q", "-b", "change")
                    self.git("add", "-A")
                    self.git("commit", "-q", "-m", "modules in an encoding that cannot be read")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(edition_guard.main(argv), 1)
                for path, (_, number) in sources.items():
                    self.assertIn(f"error: {path}:{number}: a proprietary licence marker", out.getvalue())

    def test_a_clean_tree_passes_and_main_says_so(self) -> None:
        self.assertEqual(edition_guard.main(["--worktree"]), 0)

    def test_a_file_is_read_with_its_lines_as_git_numbers_them(self) -> None:
        """A bare CR is not a line break to git; reading the file with newline translation would put the import a line
        below the one the diff adds."""
        (self.repo / "backend/nodejs/apps/src").mkdir(parents=True)
        target = self.repo / "backend/nodejs/apps/src/x.ts"
        target.write_bytes(b"const a = 1;\rconst b = 2;\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        target.write_bytes(b"const a = 1;\rconst b = 2;\nimport { y } from '@/ee/billing';\n")
        added, changed, _ = edition_guard.collect(None, worktree=True)
        _files, read = edition_guard.tree(worktree=True)
        self.assertEqual(edition_guard.check(added, changed, read=read).errors,
                         ["backend/nodejs/apps/src/x.ts:2: imports an edition directory; use an extension point instead"])

    def test_a_python_import_after_a_bare_cr_is_on_gits_line(self) -> None:
        """Python ends a line at a bare CR; git does not. The import after one is on the git line the diff adds."""
        path = "backend/python/app/x.py"
        (error,) = edition_guard.check([], diff(path, "x = 1\rfrom app.ee import y")).errors  # a new file, read whole
        self.assertEqual(error, f"{path}:1: imports an edition package; use an extension point instead")
        self.git("checkout", "-q", "-b", "change")
        for added, failing in ((b"x = 1\rfrom app.ee import y\n", True), (b"x = 1\r\nfrom app.ee import y\n", True),
                               (b"x = 1\nfrom app.ee import y\n", True), (b"z = 2\r\n", False)):
            with self.subTest(added=added):
                self.write(path, "x = 1\n")
                self.git("add", "-A")
                self.git("commit", "-q", "--allow-empty", "-m", "reset")
                (self.repo / path).write_bytes(b"x = 1\n" + added)
                lines = added.count(b"\n")
                expected = [f"{path}:{lines + 1}: imports an edition package; use an extension point instead"] * failing
                added_paths, changed, _ = edition_guard.collect(None, worktree=True)
                self.assertEqual(edition_guard.check(added_paths, changed, read=edition_guard.tree(True)[1]).errors,
                                 expected)
                self.assertEqual(edition_guard.check(added_paths, changed).errors, expected)  # the diff alone
                self.git("add", "-A")
                self.git("commit", "-q", "-m", "change")
                added_paths, changed, _ = edition_guard.collect("main", worktree=False)
                self.assertEqual(edition_guard.check(added_paths, changed, read=edition_guard.tree(False)[1]).errors,
                                 expected)

    def test_a_new_binary_file_under_an_open_root_is_not_read_as_text(self) -> None:
        self.git("checkout", "-q", "-b", "change")
        target = self.repo / "backend/python/app/ee/permission_sync/logo.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x89PNG\x00\xff\xfe")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a logo")
        self.assertEqual(edition_guard.main(["--base", "main"]), 0)


OPENAPI_KEPT = textwrap.dedent("""\
    openapi: 3.0.0
    paths:
      /agent-harness/admin/dependencies:
        get:
          responses:
            '403': { description: "The caller is not an org admin" }
      /agent-harness/runs:
        get:
          description: The caller's own runs.
      /users:
        get:
          description: Org admins only.
    components: {}
    """)
LAYER_KEPT = '{"properties": {"schemaVersion": {}, "scope": {}, "updated": {}, "lockedBy": {}, "approvals": {}}}'
ALLOWLIST_KEPT = textwrap.dedent("""\
    # kept
    route GET /agent-harness/admin/dependencies -- operational health
    page labs -- Labs switches
    section approvals -- the deployment's rules
    """)
PAGE = "frontend/app/(main)/workspace/{}/page.tsx"


class AdminSurfaces(unittest.TestCase):
    """Rule 7 on a synthetic tree, then on this repository's own."""

    def tree(self, **files: str) -> tuple[list[str], object]:
        texts = {
            edition_guard.ADMIN_ALLOWLIST: ALLOWLIST_KEPT,
            edition_guard.OPENAPI: OPENAPI_KEPT,
            edition_guard.POLICY_LAYER: LAYER_KEPT,
            PAGE.format("labs"): "export default function Labs() {}\n",
        }
        texts.update({path.replace("__", "/"): text for path, text in files.items()})
        return list(texts), texts.get

    def errors(self, files: dict[str, str]) -> list[str]:
        paths, read = self.tree(**{k.replace("/", "__"): v for k, v in files.items()})
        return edition_guard.check_admin_surfaces(paths, read).errors

    def test_the_kept_surfaces_pass(self) -> None:
        self.assertEqual(self.errors({}), [])

    def test_a_planted_admin_route_fails(self) -> None:
        planted = (
            "  /agent-harness/admin/run-limits:\n"
            "    put:\n"
            "      description: Org admins only.\n"
            "  /control-plane/policy/org/current/quotas:\n"
            "    put:\n"
            "      responses:\n"
            "        '403': { description: \"The caller is not an org admin\" }\n"
        )
        openapi = OPENAPI_KEPT.replace("components: {}", planted + "components: {}")
        self.assertEqual(sorted(e.split(":")[0] for e in self.errors({edition_guard.OPENAPI: openapi})), [
            "route PUT /agent-harness/admin/run-limits",
            "route PUT /control-plane/policy/org/current/quotas",
        ])

    def test_an_admin_checked_express_route_needs_an_allowlisted_route(self) -> None:
        source = "backend/nodejs/apps/src/modules/agent-harness/transport/x-routes.ts"
        kept = "router.get(\n  '/dependencies',\n  auth.authenticate,\n  userAdminCheck,\n  handler,\n);\n"
        self.assertEqual(self.errors({source: kept}), [])
        planted = kept + "router.put('/controls/:controlId', auth.authenticate, userAdminCheck, handler);\n"
        (error,) = self.errors({source: planted})
        self.assertIn("PUT /controls/{controlId} is admin-only", error)

    def test_a_planted_workspace_page_fails_in_either_tree(self) -> None:
        for path in (PAGE.format("run-settings"), "frontend/app/(main)/@sidebar/workspace/run-settings/page.tsx"):
            with self.subTest(path=path):
                (error,) = self.errors({path: "export default function Page() {}\n"})
                self.assertTrue(error.startswith("page run-settings: an org-admin surface"))

    def test_a_planted_policy_section_fails(self) -> None:
        layer = LAYER_KEPT.replace('"approvals": {}', '"approvals": {}, "auditExport": {}')
        (error,) = self.errors({edition_guard.POLICY_LAYER: layer})
        self.assertTrue(error.startswith("section auditExport: an org-admin surface"))

    def test_a_line_without_a_reason_and_a_missing_allowlist_fail(self) -> None:
        (error,) = self.errors({edition_guard.ADMIN_ALLOWLIST: ALLOWLIST_KEPT + "page labs\n"})
        self.assertIn("not `<route|page|section> <name> -- <reason>`", error)
        paths, read = self.tree()
        texts = {p: read(p) for p in paths if p != edition_guard.ADMIN_ALLOWLIST}
        (missing,) = edition_guard.check_admin_surfaces(list(texts), texts.get).errors
        self.assertIn("missing", missing)

    def test_an_entry_the_tree_does_not_have_is_a_warning(self) -> None:
        paths, read = self.tree(**{edition_guard.ADMIN_ALLOWLIST.replace("/", "__"): ALLOWLIST_KEPT + "page gone -- was here\n"})
        report = edition_guard.check_admin_surfaces(paths, read)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.warnings, [f"{edition_guard.ADMIN_ALLOWLIST}: names page gone, which this tree does not have"])

    @unittest.skipIf(
        (edition_guard.REPO / "scripts" / "edition_guard.skip").exists(),
        "this tree has its own guard and opts out of this one in scripts/edition_guard.skip",
    )
    def test_this_repository_keeps_only_what_its_allowlist_names(self) -> None:
        self.assertEqual(edition_guard.check_admin_surfaces(*edition_guard.tree(worktree=True)).errors, [])



class EnterpriseHeader(unittest.TestCase):
    """A file in an open ee/ root is under the Enterprise License because its header says so."""

    ROOT_FILE = "backend/python/app/ee/permission_sync/box.py"

    def test_a_file_without_the_header_fails(self) -> None:
        (error,) = edition_guard.check([self.ROOT_FILE], diff(self.ROOT_FILE, "x = 1", header=False)).errors
        self.assertIn("Enterprise License header", error)

    def test_a_header_below_the_first_lines_fails(self) -> None:
        lines = [*["# filler"] * edition_guard.HEADER_LINES, HEADER, "x = 1"]
        self.assertEqual(len(edition_guard.check([self.ROOT_FILE], diff(self.ROOT_FILE, *lines, header=False)).errors), 1)

    def test_a_file_with_the_header_and_the_licence_files_pass(self) -> None:
        self.assertEqual(edition_guard.check([self.ROOT_FILE], diff(self.ROOT_FILE, "x = 1")).errors, [])
        licence = "backend/python/app/ee/LICENSE"
        self.assertEqual(edition_guard.check([licence], diff(licence, "PipesHub Enterprise License")).errors, [])

    def test_shared_files_need_no_header(self) -> None:
        self.assertEqual(edition_guard.check(["backend/python/app/x.py"], diff("backend/python/app/x.py", "x = 1")).errors, [])

    def test_a_format_error_does_not_stop_the_scan(self) -> None:
        path = "backend/python/app/x.py"
        lines = ("import importlib", "a = importlib.import_module(\"app.ee.{}\".format())", "from app.ee.harness import edition")
        unjudgeable, closed = edition_guard.check([], diff(path, *lines)).errors
        self.assertIn(edition_guard.UNJUDGEABLE_ERROR, unjudgeable)
        self.assertIn("imports an edition package", closed)

    def test_a_diff_that_only_deletes_the_header_fails(self) -> None:
        changed = f"+++ b/{self.ROOT_FILE}\n@@ -1 +0,0 @@\n-{HEADER}\n"
        (error,) = edition_guard.check([], changed, read=lambda _p: "x = 1\n").errors
        self.assertIn("Enterprise License header", error)

    def test_an_empty_new_file_needs_the_header(self) -> None:
        """An empty new file has no lines in the diff; git still lists it as added."""
        (error,) = edition_guard.check([self.ROOT_FILE], "", read=lambda _p: "").errors
        self.assertIn("Enterprise License header", error)
        licence = "backend/python/app/ee/LICENSE"
        self.assertEqual(edition_guard.check([licence], "", read=lambda _p: "").errors, [])

    def test_the_header_is_a_comment_line_that_starts_with_it(self) -> None:
        for header in (HEADER, f"// {HEADER[2:]}", f"/* {HEADER[2:]} */", f" * {HEADER[2:]} See the LICENSE file.",
                       f"<!-- {HEADER[2:]} -->"):
            with self.subTest(header=header):
                self.assertEqual(edition_guard.check([], diff(self.ROOT_FILE, header, "x = 1", header=False)).errors, [])
        # A form feed or U+2028 inside a Python string does not start a line there.
        for quoted in (f'NOTE = "{HEADER[2:]}"', f"# Files say: {HEADER[2:]}", HEADER[2:], f'NOTE = "\x0c{HEADER}"',
                       f'NOTE = "\u2028{HEADER}"'):
            with self.subTest(quoted=quoted):
                (error,) = edition_guard.check([], diff(self.ROOT_FILE, quoted, header=False)).errors
                self.assertIn("needs the PipesHub Enterprise License header", error)
                guide = "docs/contributing/editions.md"
                self.assertEqual(edition_guard.check([], diff(guide, "# Editions", quoted)).errors, [])

    def test_a_shared_file_cannot_claim_the_header(self) -> None:
        path = "backend/python/app/edition.py"
        (error,) = edition_guard.check([], diff(path, HEADER, "x = 1")).errors
        self.assertIn("belongs only to files in the ee/ directories", error)


if __name__ == "__main__":
    unittest.main()
