import pytest

from app.modules.code_graph.import_resolution import resolve_import_specifier


@pytest.mark.parametrize(
    ("specifier", "files", "expected"),
    [
        ("./foo.js", {"src/foo.ts"}, "src/foo.ts"),
        ("./foo.js", {"src/foo.tsx"}, "src/foo.tsx"),
        ("./foo.mjs", {"src/foo.mts"}, "src/foo.mts"),
        ("./foo.js", {"src/foo.js", "src/foo.ts"}, "src/foo.js"),
    ],
    ids=["js names ts", "js names tsx", "mjs names mts", "a real js file wins"],
)
def test_esm_specifiers_resolve_to_their_typescript_source(
    specifier: str, files: set[str], expected: str
) -> None:
    assert resolve_import_specifier(specifier, "src/main.ts", "js", files) == expected


def test_a_family_without_a_branch_goes_to_its_registered_resolver(monkeypatch) -> None:
    from app.modules.code_graph import resolvers

    files = {"src/a.rs", "src/b.rs"}
    assert resolve_import_specifier("crate::b", "src/a.rs", "rust", files) is None   # no resolver: nothing
    seen = []
    monkeypatch.setitem(resolvers.RESOLVERS, "rust",
                        lambda spec, src, paths, index: seen.append((spec, src, paths, index)) or "src/b.rs")
    assert resolve_import_specifier("crate::b", "src/a.rs", "rust", files) == "src/b.rs"
    assert seen == [("crate::b", "src/a.rs", files, None)]   # outside a build there is no index
    # a family with its own branch never reaches the registry
    monkeypatch.setitem(resolvers.RESOLVERS, "py", lambda *a: "src/b.rs")
    assert resolve_import_specifier("os", "src/a.py", "py", {"src/a.py"}) is None


def test_a_registered_resolver_gets_the_build_index_and_the_built_in_branches_ignore_it(monkeypatch) -> None:
    from app.modules.code_graph import resolvers
    from app.modules.code_graph.import_resolution import ImportResolution

    index = object()
    files = {"pkg/__init__.py", "pkg/mod.py", "src/a.ts", "src/b.ts", "src/x.rs"}
    with_index, without = ImportResolution(files, index=index), ImportResolution(files)
    for spec, src, family in (("pkg.mod", "pkg/__init__.py", "py"), ("./b", "src/a.ts", "js")):
        assert with_index.resolve(spec, src, family) == without.resolve(spec, src, family) is not None
    got = []
    monkeypatch.setitem(resolvers.RESOLVERS, "rust", lambda spec, src, paths, idx: got.append(idx))
    with_index.resolve("crate::x", "src/x.rs", "rust")
    assert got == [index]


_SKLEARN = {"sklearn/__init__.py", "sklearn/tree/__init__.py", "sklearn/tree/_tree.pyx", "sklearn/tree/_tree.pxd",
            "sklearn/tree/_classes.py"}


@pytest.mark.parametrize(("specifier", "from_file"), [
    ("sklearn.tree._tree", "sklearn/tree/_classes.py"),
    ("._tree", "sklearn/tree/_classes.py"),
], ids=["absolute", "relative"])
def test_a_python_import_reaches_a_cython_module_and_prefers_its_pyx(specifier: str, from_file: str) -> None:
    assert resolve_import_specifier(specifier, from_file, "py", _SKLEARN) == "sklearn/tree/_tree.pyx"


def test_a_cython_module_under_a_source_root_is_found_by_its_tail() -> None:
    files = {"src/mylib/__init__.py", "src/mylib/_tree.pyx", "src/mylib/_tree.pxd", "tools/run.py"}
    assert resolve_import_specifier("mylib._tree", "tools/run.py", "py", files) == "src/mylib/_tree.pyx"


def test_a_cython_declarations_file_alone_is_the_module() -> None:
    files = {"pkg/__init__.py", "pkg/_util.pxd", "pkg/a.py"}
    assert resolve_import_specifier("pkg._util", "pkg/a.py", "py", files) == "pkg/_util.pxd"


def test_a_cython_package_initializer_is_the_package() -> None:
    files = {"src/pkg/__init__.pyx", "src/pkg/mod.pyx", "tools/run.py"}
    assert resolve_import_specifier("pkg", "tools/run.py", "py", files) == "src/pkg/__init__.pyx"
    assert resolve_import_specifier("mod", "tools/run.py", "py", files) is None
    assert resolve_import_specifier("pkg.mod", "tools/run.py", "py", files) == "src/pkg/mod.pyx"


def test_a_stub_beside_a_cython_module_wins_from_any_importer() -> None:
    """`.py`, `.pyi`, `.pyx`, `.pxd` in that order, whether the module is found relatively or under a source root."""
    files = {"src/pkg/__init__.py", "src/pkg/mod.pyi", "src/pkg/mod.pyx", "src/pkg/user.py", "tools/run.py"}
    assert resolve_import_specifier("pkg.mod", "tools/run.py", "py", files) == "src/pkg/mod.pyi"
    assert resolve_import_specifier(".mod", "src/pkg/user.py", "py", files) == "src/pkg/mod.pyi"


@pytest.mark.parametrize("cython_module", ["src/pkg/mod.pxd", "src/pkg/mod.pyx"])
def test_a_python_package_wins_over_a_same_named_cython_module(cython_module: str) -> None:
    files = {"src/pkg/__init__.py", cython_module, "src/pkg/mod/__init__.py", "src/pkg/user.py", "tools/run.py"}
    assert resolve_import_specifier("pkg.mod", "tools/run.py", "py", files) == "src/pkg/mod/__init__.py"
    assert resolve_import_specifier(".mod", "src/pkg/user.py", "py", files) == "src/pkg/mod/__init__.py"
