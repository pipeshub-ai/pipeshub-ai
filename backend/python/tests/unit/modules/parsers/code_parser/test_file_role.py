"""File selection and role classification.

The cascade is pure path logic, so it is cheap to test exhaustively -- and
expensive to get wrong silently, since a misclassification only shows up as a
subtly worse graph.
"""
import pytest

from app.modules.parsers.code_parser.file_role import (
    FileRole,
    classify_file_role,
    has_bundle_header,
    has_generator_header,
    is_generated_content,
    is_generated_file_name,
    is_ignored_path,
    should_index_code_file,
)


@pytest.mark.parametrize(
    "path,expected",
    [
        # generated wins over every other rule
        ("tests/fixtures/generated/foo_pb2.py", FileRole.GENERATED),
        ("src/api/service.pb.go", FileRole.GENERATED),
        ("lib/model.g.dart", FileRole.GENERATED),
        ("src/schema.generated.ts", FileRole.GENERATED),
        # test
        ("tests/test_client.py", FileRole.TEST),
        ("src/__tests__/widget.js", FileRole.TEST),
        ("src/widget.test.ts", FileRole.TEST),
        ("app/service_test.go", FileRole.TEST),
        ("tests/conftest.py", FileRole.TEST),
        # migration
        ("db/migrations/0001_init.py", FileRole.MIGRATION),
        ("alembic/versions/abc_add_col.py", FileRole.MIGRATION),
        ("sql/V2__add_index.sql", FileRole.MIGRATION),
        # type definitions
        ("types/index.d.ts", FileRole.TYPE_DEFINITION),
        ("stubs/client.pyi", FileRole.TYPE_DEFINITION),
        # build beats config for files that match both
        ("build.gradle", FileRole.BUILD),
        ("Dockerfile", FileRole.BUILD),
        ("Makefile", FileRole.BUILD),
        (".github/workflows/ci.yml", FileRole.BUILD),
        # config
        ("pyproject.toml", FileRole.CONFIG),
        ("tsconfig.json", FileRole.CONFIG),
        ("webpack.config.js", FileRole.CONFIG),
        ("infra/main.tf", FileRole.CONFIG),
        # script
        ("scripts/deploy.sh", FileRole.SCRIPT),
        ("tools/release.ps1", FileRole.SCRIPT),
        # default
        ("src/api/client.py", FileRole.SOURCE),
        ("src/components/Widget.tsx", FileRole.SOURCE),
    ],
)
def test_role_cascade(path, expected) -> None:
    assert classify_file_role(path) is expected


@pytest.mark.parametrize(
    "path",
    [
        # Substring matching would call all of these tests.
        "contest/runner.py",
        "latest/index.ts",
        "src/protest.py",
        "src/greatest_hits.py",
        # A plain "workflows" dir is source, not build — only .github/workflows is CI.
        "src/workflows/engine.py",
        "backend/workflows/pipeline.ts",
    ],
)
def test_segment_matching_not_substring(path) -> None:
    assert classify_file_role(path) is FileRole.SOURCE


@pytest.mark.parametrize(
    "path",
    [
        "node_modules/left-pad/index.js",
        "frontend/node_modules/react/index.js",
        "backend/__pycache__/mod.cpython-312.pyc",
        "dist/bundle.js",
        "target/classes/App.class",
        "vendor/github.com/pkg/errors/errors.go",
        "static/app.min.js",
        "package-lock.json",
        "uv.lock",
        "services/gateway-go/go.sum",
        "web/bun.lockb",
    ],
)
def test_ignored_paths(path) -> None:
    assert is_ignored_path(path) is True


@pytest.mark.parametrize("path", ["src/client.py", "app/main.ts", "lib/util.js"])
def test_not_ignored(path) -> None:
    assert is_ignored_path(path) is False


@pytest.mark.parametrize(
    "path, ignored",
    [
        # Output names inside a source root are packages, not build output (P-7).
        ("services/gateway-go/internal/build/build.go", False),
        ("services/payments-java/src/main/java/com/acme/build/Builder.java", False),
        ("src/out/render.ts", False),
        ("pkg/target/select.go", False),
        # Elsewhere they are still output, at any depth.
        ("build/app.js", True),
        ("packages/web/dist/index.js", True),
        ("services/payments-java/target/classes/App.java", True),
        ("frontend/build/static/main.js", True),
        ("env/lib/python3.12/os.py", True),
        # Unambiguous dependency trees are skipped even inside a source root.
        ("src/node_modules/x/index.js", True),
    ],
)
def test_output_dir_names_inside_source_roots(path: str, ignored: bool) -> None:
    assert is_ignored_path(path) is ignored


def test_should_index_rejects_ignored_and_generated() -> None:
    assert should_index_code_file("node_modules/x/index.js")[0] is False
    assert should_index_code_file("api/service.pb.go")[0] is False

    ok, role = should_index_code_file("src/client.py")
    assert ok is True
    assert role is FileRole.SOURCE


def test_a_directory_named_build_is_ignored_not_merely_labelled() -> None:
    # `build/` is dependency output; the whole tree is skipped rather than
    # indexed with role=build.
    assert is_ignored_path("build/generated/app.js") is True


@pytest.mark.parametrize(
    "name",
    ["package-lock.json", "yarn.lock", "Cargo.lock", "app.min.js", "site.min.css",
     "bundle.js.map", "Button.test.tsx.snap", "web/static/app.min.js"],
)
def test_generated_file_names(name: str) -> None:
    assert is_generated_file_name(name) is True


@pytest.mark.parametrize(
    "name",
    # The directory rules of is_ignored_path are deliberately not applied.
    ["bin/deploy.sh", "vendor/lib.py", "build/app.js", "package.json", "locksmith.py", "minimal.js"],
)
def test_names_that_are_not_generated(name: str) -> None:
    assert is_generated_file_name(name) is False


# -- generated content (P-4) ---------------------------------------------------

_BUNDLE = b"!function(w){" + b"function a(t){return t}r.k=a;" * 400 + b"}(window);"


@pytest.mark.parametrize(
    "content",
    [
        _BUNDLE,
        b"// Code generated by protoc-gen-go. DO NOT EDIT.\npackage pb\n",
        b"# Generated by the protocol buffer compiler.  DO NOT EDIT!\n",
        b"/* eslint-disable */\n// This file was automatically generated by graphql-codegen. DO NOT EDIT.\n",
        b"/**\n * @generated SignedSource<<abc>>\n */\n",
        b"// <auto-generated>\n//     This code was generated by a tool.\n",
    ],
)
def test_generated_content(content: bytes) -> None:
    assert is_generated_content(content) is True


@pytest.mark.parametrize(
    "content",
    [
        b"def main():\n    return 1\n" * 2000,
        # A short file with one long line costs nothing to parse.
        b"x = '" + b"a" * 4000 + b"'\n",
        # The phrase deep in a file is a mention, not a header.
        b"x = 1\n" * 400 + b"# Code generated files are DO NOT EDIT in our docs\n",
        b"# DO NOT EDIT this list by hand without telling ops\n",
        b"def generated_ids():\n    return []\n",
    ],
)
def test_content_that_is_not_generated(content: bytes) -> None:
    assert is_generated_content(content) is False


# A file version control lists is source the repository chose to keep, whatever its folder is called.
@pytest.mark.parametrize("path", ["build/config/BUILD.gn", "build/util/x.py", "out/tools/run.py", "dist/main.py", "target/Main.java", "tests/data/build/x.py"])
def test_tracked_files_in_folders_named_like_build_output_are_indexed(path) -> None:
    ok, _ = should_index_code_file(path, tracked=True)
    assert ok and not is_ignored_path(path, tracked=True)


@pytest.mark.parametrize("path", ["node_modules/a/x.js", "web/node_modules/a/x.js", "venv/lib/x.py", "third_party/lib.py", "vendor/m/x.go", "app.min.js", "yarn.lock", "x.map"])
def test_tracked_files_still_leave_out_dependencies_caches_and_minified_files(path) -> None:
    assert is_ignored_path(path, tracked=True)


def test_untracked_behaviour_is_unchanged_for_other_connectors() -> None:
    assert is_ignored_path("build/x.py") and is_ignored_path("out/x.py") and is_ignored_path("packages/web/dist/app.js")
    assert not should_index_code_file("build/x.py")[0]


_BUNDLES = {
    "webpack5": b"/******/ (() => { // webpackBootstrap\n/******/ \tvar __webpack_modules__ = ({\n",
    "ncc": b"module.exports =\n/******/ (() => { // webpackBootstrap\n/******/ \t\"use strict\";\n",
    "webpack4": b"(function(modules) { // webpackBootstrap\n \tvar installedModules = {};\n function __webpack_require__(id) {}\n",
    "tsc": b'"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\nexports.run = void 0;\n',
    "tsc-several-exports": b'"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\nexports.b = exports.a = void 0;\n',
    "tsc-helpers": b'"use strict";\nvar __createBinding = (this && this.__createBinding) || (Object.create ? (function(o, m, k, k2) {\n',
    "babel": b'"use strict";\n\nObject.defineProperty(exports, "__esModule", {\n  value: true\n});\nexports.default = void 0;\n',
    "esbuild-cjs": b'"use strict";\nvar __defProp = Object.defineProperty;\nvar __getOwnPropDesc = Object.getOwnPropertyDescriptor;\nvar __export = (target, all) => {\n',
    "esbuild-esm": b"var __defProp = Object.defineProperty;\nvar __export = (target, all) => {\n  for (var name in all)\n",
    "parcel": b"var $parcel$global = globalThis;\nfunction $parcel$export(e, n, v, s) {\n",
}
_HANDWRITTEN = {
    "node-gyp-build loader idiom": b"var fs = require('fs')\n// Workaround to fix webpack's build warnings\nvar runtimeRequire = typeof __webpack_require__ === 'function' ? __non_webpack_require__ : require\n",
    "webpack loader source": b"/** @type {import('webpack').LoaderDefinition} */\nmodule.exports = function (source) {\n  return `__webpack_require__(${JSON.stringify(source)})`;\n};\n",
    "webpack's own source": b"'use strict';\nexports.require = \"__webpack_require__\";\nexports.moduleCache = '__webpack_module_cache__';\n",
    "c comment box": b"/******/\n/* hand-written */\nint main(void) { return 0; }\n",
    "string literal naming the marker": b'assert detect(b"// webpackBootstrap")\n',
    "comment naming the webpack marker": b"// the runtime opens with `(() => { // webpackBootstrap` in a bundle\nint x;\n",
    "comment naming parcel": b"# a bundle starts with var $parcel$global = globalThis;\nx = 1\n",
    "c banner": b"/*******/\nint x;\n",
    "c comment box with trailing blank": b"/******/ \nint main(void) { return 0; }\n",
    "c comment box with trailing tab": b"/******/\t\nint main(void) { return 0; }\n",
    "es module shim by hand": b"'use strict';\nObject.defineProperty(exports, '__esModule', { value: true });\n// hand-written shim\nmodule.exports.x = 1;\n",
    "es module shim assigning a value": b"'use strict';\nObject.defineProperty(exports, '__esModule', { value: true });\nexports.x = 1;\n",
    "plain node": b"const express = require('express');\nconst app = express();\n",
    "es module": b"export function a() { return 1; }\n",
    "defineProperty helper by hand": b"var __defProp = Object.defineProperty;\nconst a = 1;\n",
}


@pytest.mark.parametrize("kind", sorted(_BUNDLES))
def test_a_committed_bundle_or_compiler_output_is_recognised_by_its_content(kind) -> None:
    assert has_bundle_header(_BUNDLES[kind])


@pytest.mark.parametrize("kind", sorted(_BUNDLES))
def test_the_other_connectors_do_not_treat_a_bundle_as_generated(kind) -> None:
    # The bundle markers are the Local Repository connector's: GitHub, GitLab and Folder (routing) keep what they indexed before.
    assert not has_generator_header(_BUNDLES[kind])
    assert not is_generated_content(_BUNDLES[kind] + b"x = 1\n" * 10)


@pytest.mark.parametrize("kind", sorted(_HANDWRITTEN))
def test_hand_written_source_is_not_taken_for_a_bundle(kind) -> None:
    assert not has_bundle_header(_HANDWRITTEN[kind])
    assert not has_generator_header(_HANDWRITTEN[kind])
    assert not is_generated_content(_HANDWRITTEN[kind] + b"x = 1\n" * 10)


@pytest.mark.parametrize("path", ["obj/Debug/x.py", "env/lib/loader.py", "env/bin/activate_this.py"])
def test_tracked_obj_and_env_folders_stay_out_and_bin_is_kept(path) -> None:
    assert is_ignored_path(path, tracked=True)


def test_a_tracked_bin_folder_holds_source() -> None:
    assert not is_ignored_path("bin/run.py", tracked=True)
    assert is_ignored_path("bin/run.py")  # not tracked: unchanged


def _ddljson_like(png_bytes: int = 30_000) -> bytes:
    """A doodle reply: one line of JSON, a base64 logo among fields that are long on their own."""
    import base64

    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes((i * 7 + 3) % 256 for i in range(png_bytes))).decode()
    fields = ",".join(f'"field_{i}":"{"value " * 40}"' for i in range(8))
    return ('{"ddljson":{"alt_text":"Doodle for the day","data_uri":"data:image/png;base64,' + png + '",' + fields + "}}").encode()


def test_a_data_file_of_long_lines_is_skipped_as_generated_with_a_reason() -> None:
    """A reply with a logo and long fields is one long line: the repository rule for minified files skips it, and says
    why (the line length is judged on the bytes, with the payload; stripping the payload first did not change the
    verdict for these files and cost event-loop time)."""
    from app.modules.parsers.code_parser.routing import (
        CodeFileRoute,
        SkipCause,
        plan_code_file,
    )

    content = _ddljson_like()
    plan = plan_code_file("ddljson_android1.json", "components/test/data/ddljson_android1.json", None, content, repository_file=True)
    assert plan.route is CodeFileRoute.SKIP
    assert plan.skip_cause is SkipCause.GENERATED
    assert plan.skip_reason and "generated" in plan.skip_reason.lower()


def test_a_minified_bundle_is_generated() -> None:
    bundle = b"(function(){" + b"var a=1;if(a){console.log(a)}" * 4000 + b"})();"
    assert is_generated_content(bundle) is True


# Real hand-written Python whose average line passes the minified threshold (SWE-bench audit), as faithful excerpts.
# sympy/polys/polyquinticconst.py: 189 lines, 96 KB, long polynomial expressions (avg 508 chars a line).
_SYMPY_QUINTIC = (
    b'"""\nSolving solvable quintics - An implementation of DS Dummit\'s paper\n"""\n'
    b"from sympy.core import Symbol\nfrom sympy.polys.polytools import Poly\n\n"
    b"@public\nclass PolyQuintic:\n"
    + b"".join(
        b"    @property\n    def f%d(self):\n        p, q, r, s = self.p, self.q, self.r, self.s\n"
        b"        f = " % i + b" + ".join(b"%d*p**%d*q**2*r**3" % (k, k % 7) for k in range(300)) + b"\n"
        b"        return Poly(f, x)\n\n"
        for i in range(6)
    )
)


def _sphinx_search(lang: bytes, js: int) -> bytes:
    """sphinx/search/{ro,tr}.py up to 3.x: a small language class carrying its JS stemmer as one minified line in a string (21/58 KB)."""
    stemmer = b"var JSX={};(function(j){function l(b,e){var a=function(){};a.prototype=e.prototype;var c=new a;}" * (js // 96)
    return (
        b'"""\n    sphinx.search.' + lang + b"\n    ~~~~~~~~~~~~~~~~\n\n    Search language: includes the JS stemmer.\n\"\"\"\n\n"
        b"from typing import Dict, Set\n\nimport snowballstemmer\n\nfrom sphinx.search import SearchLanguage\n\n\n"
        b'js_stemmer = """\n' + stemmer + b'\n"""\n\n\nclass SearchLanguageX(SearchLanguage):\n'
        b"    lang = '" + lang + b"'\n    js_stemmer_code = js_stemmer\n    stopwords = set()  # type: Set[str]\n\n"
        b"    def init(self, options: Dict) -> None:\n        self.stemmer = snowballstemmer.stemmer('x')\n\n"
        b"    def stem(self, word: str) -> str:\n        return self.stemmer.stemWord(word.lower())\n"
    )


_REAL_PYTHON = {
    "sympy/polys/polyquinticconst.py": _SYMPY_QUINTIC,
    "sphinx/search/ro.py": _sphinx_search(b"ro", 21_000),
    "sphinx/search/tr.py": _sphinx_search(b"tr", 58_000),
}


@pytest.mark.parametrize("path", sorted(_REAL_PYTHON))
def test_hand_written_python_with_long_lines_is_not_generated(path: str) -> None:
    content = _REAL_PYTHON[path]
    assert is_generated_content(content) is True, "the excerpt has the shape the minified rule fires on"
    assert is_generated_content(content, path) is False
    assert is_generated_content(content, path.rsplit("/", 1)[-1]) is False


@pytest.mark.parametrize("name", ["embed.js", "app.css", "data.json", "noext"])
def test_the_same_long_lines_under_another_name_are_still_generated(name: str) -> None:
    assert is_generated_content(_REAL_PYTHON["sphinx/search/ro.py"], name) is True


def test_a_python_file_a_generator_marked_is_still_generated() -> None:
    assert is_generated_content(b"# Generated by the protocol buffer compiler.  DO NOT EDIT!\n" + _SYMPY_QUINTIC, "a_pb2.py") is True
