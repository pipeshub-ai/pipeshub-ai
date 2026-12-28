"""A folder's conftest fixtures must reach its tests whatever order the test files are passed in.

pytest 9.1.1 rebuilt a subfolder's collectors when a file of the parent folder came between two of the
subfolder's files on the command line, and the conftest fixtures stayed on the first copy only: the later
files failed with ``fixture ... not found`` and lost their autouse fixtures. Sharded unit runs pass files in
any order, so the locked pytest has to keep this working.
"""

import pytest

pytest_plugins = ("pytester",)


def test_conftest_fixtures_survive_a_parent_file_between_subfolder_files(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        **{
            "pkg/sub/conftest.py": (
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def from_conftest():\n    return 1\n\n"
                "@pytest.fixture(autouse=True)\n"
                "def marks_the_test(request):\n    request.node.autouse_ran = True\n"
            ),
            "pkg/sub/test_a.py": "def test_a(from_conftest, request):\n    assert request.node.autouse_ran\n",
            "pkg/test_c.py": "def test_c():\n    pass\n",
            "pkg/sub/test_b.py": "def test_b(from_conftest, request):\n    assert request.node.autouse_ran\n",
        }
    )

    result = pytester.runpytest_inprocess(
        "-p", "no:cacheprovider", "pkg/sub/test_a.py", "pkg/test_c.py", "pkg/sub/test_b.py"
    )

    result.assert_outcomes(passed=3)
