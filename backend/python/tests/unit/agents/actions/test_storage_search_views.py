"""The view a search command runs in: symbolic links to files the command was handed open, never a second name of a
stored file (the storage service refuses to serve a file that has one), and nothing in reach but these files."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.storage_search import landlock_exec
from app.agents.actions.storage_search import storage_search as ss
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.skipif(
    shutil.which("grep") is None or landlock_exec.abi_version() < 1, reason="needs grep and Landlock",
)


def vrid(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012x}"


def name(i: int) -> str:
    return f"{vrid(i)}/record_{vrid(i)}.json"


READABLE = (0, 1, 2)
SECRET = 7


@pytest.fixture(params=["memory", "disk"], autouse=True)
def views(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Where the views are made, both ways."""
    if request.param == "disk":
        monkeypatch.setattr(ss, "_MEMORY_DIR", str(tmp_path / "none"))
        yield tmp_path / "PipesHub" / ".pattern_match_views"
        return
    memory = Path("/dev/shm")
    if not memory.is_dir():
        pytest.skip("no /dev/shm")
    made = Path(tempfile.mkdtemp(prefix="test-views-", dir=memory))
    monkeypatch.setattr(ss, "_MEMORY_DIR", str(made))
    yield made / f"pipeshub-search-views-{os.getuid()}"
    shutil.rmtree(made)


@pytest.fixture
def records(tmp_path: Path) -> Path:
    """Connector c1 with four records; the person may read all but SECRET."""
    conn = tmp_path / "PipesHub" / "records" / "c1"
    for i in (*READABLE, SECRET):
        folder = conn / "Board only" / f"doc{i}"
        folder.mkdir(parents=True)
        (folder / f"record_{vrid(i)}.json").write_text(
            '{"data": "secret alpha"}' if i == SECRET else '{"data": "alpha ' + "x" * i + '"}')
    return conn


def stored(conn: Path, i: int) -> Path:
    return conn / "Board only" / f"doc{i}" / f"record_{vrid(i)}.json"


def view_of(conn: Path) -> ss._View:
    files = [f for f in ss._list_stored_files(str(conn)) or [] if f[1] != vrid(SECRET)]
    root = ss._memory_views_root() or ss._views_root(str(conn))
    return ss._view_of(os.path.join(root, f"v2-{time.monotonic_ns()}"), [(str(conn), "", files)])


async def run(conn: Path, command: str, **kwargs: object) -> tuple[bool, str]:
    view = view_of(conn)
    try:
        return await ss._run_subprocess(command, cwd=view.dir, confine_to=view.dir, view=view, **kwargs)
    finally:
        ss._remove_view(view.dir)


def tool(conn: Path) -> ss.StoragePatternMatch:
    graph = MagicMock()
    graph.filter_accessible_virtual_record_ids = AsyncMock(
        side_effect=lambda vrids, *_a, **_k: {v: f"rec-{v}" for v in vrids if v != vrid(SECRET)})
    graph.get_records_by_record_ids = AsyncMock(
        side_effect=lambda record_ids, **_k: [{"_key": r, "recordName": r} for r in record_ids])
    made = ss.StoragePatternMatch({"org_id": "o", "user_id": "u", "graph_provider": graph})
    made._resolve_connector_path = AsyncMock(return_value=(str(conn), None))
    return made


# ---- no second name ----

@pytest.mark.parametrize("call", ["run_command", "find_records", "find_readable_records"])
async def test_no_stored_file_has_a_second_name_while_a_search_runs(records: Path, views: Path, call: str) -> None:
    most, stop = [0], threading.Event()

    def watch() -> None:
        while not stop.is_set():
            most[0] = max(most[0], *(stored(records, i).stat().st_nlink for i in READABLE))

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        for _ in range(3):
            if call == "run_command":
                ok, out = await tool(records).run_command("c1", 'grep -rl "alpha" .')
                assert ok
                found = set(re.findall(r"record_(\S+)\.json", out))
            elif call == "find_records":
                ok, out = await tool(records).find_records("c1", 'grep -rl "alpha" .', readable_only=True)
                assert ok
                found = set(re.findall(r'"virtual_record_id": "(.*?)"', out))
            else:
                batches = [b async for b in tool(records).find_readable_records({"c1": (str(records), None)}, 'grep -rl "alpha" .')]
                found = {r["virtual_record_id"] for b in batches for r in b["c1"]}
            assert found == {vrid(i) for i in READABLE}
    finally:
        stop.set()
        watcher.join()
    assert most == [1]
    assert views.is_dir()
    assert not os.listdir(views)


async def test_a_view_left_by_a_kill_leads_nowhere_and_says_nothing(records: Path) -> None:
    view = view_of(records)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import os,sys;sys.path.insert(0,sys.argv[1]);import landlock_exec as l\n"
        "d,g=l.read_list(0);os.makedirs(d);os.chdir(d)\n"
        "for fd in l.view_files(g,build=True): pass\n"
        "print('made',flush=True);import time;time.sleep(60)",
        os.path.dirname(landlock_exec.__file__), stdin=_as_file(view.listing), stdout=asyncio.subprocess.PIPE,
    )
    assert (await proc.stdout.readline()).strip() == b"made"
    proc.kill()
    await proc.wait()
    links = list(Path(view.dir).rglob("*.json"))
    assert len(links) == len(READABLE)
    assert all(link.is_symlink() and os.readlink(link).startswith("/proc/self/fd/") for link in links)
    assert all(stored(records, i).stat().st_nlink == 1 for i in READABLE)


def _as_file(data: bytes) -> int:
    fd = os.memfd_create("list")
    os.write(fd, data)
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


# ---- what a command may reach ----

@pytest.mark.parametrize("command", [
    "cat {secret}", "cat {link}/../../records/c1/Board*/x", "grep -r secret {records}", "ls {records}", "cat /etc/hostname",
    "cat /proc/self/environ", "find {records} -type f", "cat /proc/self/maps", "cat /proc/1/environ",
    "ls {views}",
])
async def test_a_command_past_the_validator_reads_nothing_else(records: Path, views: Path, command: str) -> None:
    command = command.format(views=views, secret=shlex_quote(str(stored(records, SECRET))), records=records, link=vrid(0))
    ok, out = await run(records, command)
    assert "secret alpha" not in out
    assert not ok, out


def shlex_quote(text: str) -> str:
    return f'"{text}"'


async def test_every_open_file_of_a_command_is_one_the_person_may_read(records: Path) -> None:
    ok, out = await run(records, "ls -l /proc/self/fd/")
    assert vrid(SECRET) not in out
    assert "view" not in out  # the list itself, with the stored paths, is closed
    for number in range(3, 80):
        ok, out = await run(records, f"cat /proc/self/fd/{number}")
        assert "secret" not in out
        assert "Board only" not in out


async def test_a_link_says_nothing_of_where_the_file_is(records: Path) -> None:
    for command in ("ls -lR .", "ls -lRH .", "find . -type f", "grep -rc alpha .", f"ls -l {name(0)}", "ls -laR --color=always ."):
        ok, out = await run(records, command)
        assert ok, out
        assert "Board only" not in out
        assert "->" not in out


async def test_a_file_put_in_the_place_of_a_readable_one_is_not_read(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored path now leads to the secret, by a link, a linked folder or a second name of it in the list."""
    view = view_of(records)
    stored(records, 0).unlink()
    stored(records, 0).symlink_to(stored(records, SECRET))
    shutil.rmtree(stored(records, 1).parent)
    other = records.parent / "elsewhere"
    other.mkdir()
    (other / f"record_{vrid(1)}.json").write_text("secret alpha")
    stored(records, 1).parent.symlink_to(other)
    try:
        ok, out = await ss._run_subprocess("grep -r alpha .", cwd=view.dir, confine_to=view.dir, view=view)
    finally:
        ss._remove_view(view.dir)
    assert ok, out
    assert "secret" not in out
    assert re.findall(r"record_(\S+)\.json", out) == [vrid(2)]


def test_a_link_with_a_records_name_is_not_listed(records: Path) -> None:
    (records / f"record_{vrid(9)}.json").symlink_to(stored(records, SECRET))
    (records / "linked").symlink_to(records.parent)
    assert sorted(v for _path, v in ss._list_stored_files(str(records))) == [vrid(i) for i in (*READABLE, SECRET)]


async def test_a_path_out_of_the_connector_is_not_followed(records: Path) -> None:
    (records.parent / "c2").mkdir()
    (records.parent / "c2" / f"record_{vrid(9)}.json").write_text("secret alpha")
    view = ss._view_of(view_of(records).dir, [(str(records), "", [(f"../c2/record_{vrid(9)}.json", vrid(9))])])
    try:
        _ok, out = await ss._run_subprocess("grep -r alpha .", cwd=view.dir, confine_to=view.dir, view=view)
    finally:
        ss._remove_view(view.dir)
    assert out == "No matches found."


async def test_a_folder_or_a_pipe_with_a_records_name_is_left_out(records: Path) -> None:
    view = view_of(records)
    for i in (0, 1):
        stored(records, i).unlink()
    stored(records, 0).mkdir()
    (stored(records, 0) / "inner.json").write_text("secret alpha")
    os.mkfifo(stored(records, 1))
    try:
        ok, out = await ss._run_subprocess("grep -rl alpha .", cwd=view.dir, confine_to=view.dir, view=view, timeout=10)
    finally:
        ss._remove_view(view.dir)
    assert ok
    assert out.split() == [f"./{name(2)}"]


async def test_record_text_cannot_send_xargs_out_of_the_view(records: Path) -> None:
    lines = [str(stored(records, SECRET)), "../../records", "-exec", "/proc/self/environ", f"./{name(0)}", vrid(1), "nothing"]
    view = view_of(records)
    kept = ss._sanitize_xargs_input("\n".join(lines).encode(), view.dir, view)
    assert kept.split(b"\0") == [f"./{name(0)}".encode(), vrid(1).encode()]


# ---- the same answers as on the files themselves ----

COMMANDS = [
    'grep -rl "alpha" .', "grep -Rl alpha .", "grep --recurs -l alpha .", "grep -drecurse -l alpha .", "grep -d recurse -l alpha .",
    "grep --directories=recurse -l alpha .", "grep -rc alpha .", "grep -rlZ alpha . | xargs -0 grep -l xx",
    "grep -rl -e -r .", "find . -type f", "find . -type l", "find . -name '*.json' | xargs ls -l", "find . -newer {first} -type f",
    "find . -samefile {first}", "find . -type f -links 1", "find . -type f -size -2", "ls -lR .", "ls -i {first}", "wc -c {first}",
    "cat {first} | wc -c", "grep -l alpha {first}", "grep -l alpha .", "find . -type f | wc -l", "grep -r nothing .",
    "echo {first} | xargs cat", "find . -type d | xargs ls",
    "rg -l alpha .", "rg -c alpha .", "rg --files .", "rg -l alpha {first}",
    # Options that would leave the links unfollowed, in every form the program takes, and values that look like "--".
    "rg --no-follow -l alpha .", "rg -l alpha . --no-follow", "rg --no-follow -l -e alpha -g -- .", "find . -type f | xargs rg --no-follow -l alpha",
    "grep --di recurse -l alpha .", "grep --di=rec -l alpha .", "grep -l alpha . --dir recurse", "grep -ld recurse alpha .",
    "grep --exclude -- -rl alpha .", "grep -rl -d skip alpha .",
    "ls -lRH .", "ls -lR . -H", "ls -lR --dereference-command-line .", "ls -lR --dereference-command-line-s .", "ls -lR -I -- .", "ls -lR --ignore -- .",
    "find . -type f | xargs -I l -n 2 ls -l", "find . -type f | xargs -I l -n +1 ls -l", "find . -type d | xargs -I FILE grep -rl alpha FILE",
    "find . -type f | xargs -I f rg -l alpha f", "find . -type d | xargs -I{{}} find {{}} -type f",
    "ls -lR . -I", "ls -lR . --hide", "find . -type d | xargs ls -lH", "file -h {first}", "file --no-d {first}", "file -F -- {first}",
]


@pytest.mark.parametrize("command", COMMANDS)
async def test_a_command_gives_what_it_gives_on_the_files_themselves(records: Path, tmp_path: Path, command: str) -> None:
    if any(shutil.which(name) is None and re.search(rf"(^|xargs ){name} ", command) for name in ("rg", "file")):
        pytest.skip("not installed")
    for age, i in enumerate(READABLE):
        os.utime(stored(records, i), (1_700_000_000 + age, 1_700_000_000 + age))
    plain = tmp_path / "plain"
    for i in READABLE:
        (plain / vrid(i)).mkdir(parents=True)
        os.rename(stored(records, i), plain / name(i))
    command = command.format(first=name(0))
    expected = await ss._run_subprocess(command, cwd=str(plain), confine_to=str(plain))
    for i in READABLE:
        os.rename(plain / name(i), stored(records, i))
    ok, out = await run(records, command)

    def lines(text: str) -> list[str]:  # a folder's own size is that of the file system it is on
        return sorted(re.sub(r"^(d.{9} +\d+ \S+ +\S+ +)\d+", r"\1-", line) for line in text.splitlines() if not line.startswith("total"))

    assert (ok, lines(out)) == (expected[0], lines(expected[1]))


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("command", [
    "ls -lR -I -- .", "ls -lRH .", "ls -lR . --hide", "ls -lR . -I", "ls --hyperlink=always -R .", "ls -R --hyp .", "ls -lR --deref-command-line .",
    "ls -lH {folder}", "find . -type d | xargs ls -lH", "file -h {first}", "rg --color always --hyperlink-format default -l alpha .",
    "rg --color=always --hyperlink-format=file://{{host}}{{path}} alpha .", "rg --no-follow --files .",
])
async def test_no_option_shows_where_a_file_is_stored(
    records: Path, monkeypatch: pytest.MonkeyPatch, command: str, held: bool,
) -> None:
    if not held:  # so few open files allowed that the links name the stored files
        real = asyncio.create_subprocess_exec
        few = (
            "import os,resource,sys;resource.setrlimit(resource.RLIMIT_NOFILE,(200,200));os.execv(sys.executable,[sys.executable,*sys.argv[1:]])"
        )
        monkeypatch.setattr(ss.asyncio, "create_subprocess_exec", lambda exe, *args, **kwargs: real(exe, "-c", few, *args, **kwargs))
    _ok, out = await run(records, command.format(first=name(0), folder=vrid(0)))
    assert "Board" not in out
    assert "doc0" not in out
    assert "->" not in out


@pytest.mark.parametrize(("command", "becomes"), [
    ("rg --no-follow -l x .", "rg -L -l x ."),
    ("rg --no-foll x .", "rg -L --no-foll x ."),  # ripgrep takes whole names only, and says so
    ("rg -e --no-follow .", "rg -L -e --no-follow ."),
    ("rg -l x -- --no-follow", "rg -L -l x -- --no-follow"),
    ("rg --hyperlink-format default x .", "rg -L x ."),
    ("ls -lHR .", "ls -L -lR ."),
    ("ls -H .", "ls -L ."),
    ("ls -IH .", "ls -L -IH ."),
    ("ls -I --hyperlink .", "ls -L -I --hyperlink ."),
    ("ls --h .", "ls -L --h ."),  # ambiguous: ls refuses it
    ("file -bh a", "file -L -b a"),
    ("file -F -h a", "file -L -F -h a"),
    ("xargs -0 rg --no-follow x", "xargs -0 rg -L x"),
    ("wc -l a", "wc -l a"),
    ("xargs -I {} ls {}", "xargs -I {} ls -L {}"),
    ("xargs -I FILE grep -r x FILE", "xargs -I FILE grep -R -r x FILE"),
    ("xargs -I f rg -l f x", "xargs -I f rg -L -l f x"),
    ("xargs -I x xargs ls x", "xargs -I x xargs ls -L x"),
])
def test_what_would_undo_following_a_link_is_taken_out(command: str, becomes: str) -> None:
    assert ss._following_links(command.split()) == becomes.split()


@pytest.mark.parametrize("replace", ["L", "-L", "R", "-R", "-"])
@pytest.mark.parametrize("option", ["-I {}", "-I{}", "--replace={}", "-i{}", "-I x -I {}", "-0 -I {} -n 1", "-I {} -n +1", "-n 2 xargs -I {}"])
def test_an_xargs_replace_string_that_is_part_of_an_added_option_is_refused(option: str, replace: str) -> None:
    """xargs would put the path into that option; whether it replaces at all depends on options of its own."""
    ok, why = ss._validate_command(f"find . -type d | xargs {option.format(replace)} ls -l x")
    assert not ok
    assert "replace string" in why or (option == "-i{}" and replace.startswith("-"))


@pytest.mark.parametrize("option", ["-I {}", "-I% -n 1", "-I FILE", "-I f", "-i", "--replace=X", "-IL1", "-L 1", "-n 1"])
def test_other_replace_strings_stay(option: str) -> None:
    assert ss._validate_command(f"find . -type d | xargs {option} ls -l x") == (True, "")


def test_every_added_option_is_one_the_xargs_check_knows() -> None:
    assert {rule.flag for rule in ss._LINK_RULES.values()} == set(ss._LINK_FLAGS)


@pytest.mark.parametrize("command", [
    "find -P {} -type f", "find -H {} -type f", "find -PL {}", "find {} -printf %l", "find {} -ls", "find {} -lname x", "find {} -xtype l",
    "xargs find {} -printf %l", "find -D stat {}", "find -files0-from x",
])
def test_a_find_behind_xargs_passes_the_checks_of_one_in_front(command: str) -> None:
    for whole in (f"find . -type d -print0 | xargs -0 -I{{}} {command}", command.replace("xargs ", "")):
        ok, why = ss._validate_command(whole)
        assert not ok
        assert "allowlist" in why
    assert ss._validate_command("find . -type d -print0 | xargs -0 -I{} find {} -maxdepth 1 -mtime -1 -name x")[0]


@pytest.mark.parametrize(("args", "walks"), [
    ("-rl x .", True), ("-lR x .", True), ("--recursive x", True), ("--dereference-rec x", True), ("-l x f", False),
    ("-e r f", False), ("-er f", False), ("-e -r f", False), ("-- -r f", False), ("-d skip x", False), ("-dskip x", False),
    ("--directories read x", False), ("--regexp -r f", False), ("--regexp=-r f", False), ("-A 3 -r x", True), ("-m1 -r x", True),
    ("--di recurse x", True), ("--di=rec x", True), ("--di re x", False), ("--exclude -r x f", False), ("--exclude=x -r x", True),
    ("--devices=skip x f", False), ("--de x f", False), ("--der x", True), ("-ld recurse x", True), ("-dread x", False),
])
def test_a_recursive_grep_is_recognised(args: str, walks: bool) -> None:
    assert (ss._following_links(["grep", *args.split()]) != ["grep", *args.split()]) is walks


# ---- files that change meanwhile ----

async def test_a_record_removed_since_it_was_listed_is_skipped(records: Path) -> None:
    view = view_of(records)
    stored(records, 1).unlink()
    try:
        ok, out = await ss._run_subprocess("grep -rl alpha .", cwd=view.dir, confine_to=view.dir, view=view)
    finally:
        ss._remove_view(view.dir)
    assert ok
    assert sorted(out.split()) == [f"./{name(0)}", f"./{name(2)}"]


async def test_a_record_removed_between_two_stages_is_no_failure(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = ss._sanitize_xargs_input

    def removed_first(*args: object) -> bytes:
        stored(records, 1).unlink()
        return real(*args)

    monkeypatch.setattr(ss, "_sanitize_xargs_input", removed_first)
    ok, out = await run(records, "grep -rlZ alpha . | xargs -0 grep -l alpha")
    assert ok, out
    assert sorted(out.split()) == [f"./{name(0)}", f"./{name(2)}"]


@pytest.mark.parametrize("held", [True, False])
async def test_a_record_removed_between_two_stages_is_not_one_without_the_text(
    records: Path, monkeypatch: pytest.MonkeyPatch, held: bool,
) -> None:
    """``grep -L`` lists the files that do not hold the text; one that is gone is not among them."""
    real = ss._sanitize_xargs_input

    def removed_first(*args: object) -> bytes:
        stored(records, 1).unlink()
        return real(*args)

    monkeypatch.setattr(ss, "_sanitize_xargs_input", removed_first)
    if not held:
        monkeypatch.setattr(ss, "_LANDLOCK_EXEC", str(_without_held_files(records)))
    _ok, out = await run(records, "grep -rlZ alpha . | xargs -0 grep -L alpha")
    assert out == "No matches found."
    ok, out = await run(records, "grep -rl alpha . | grep -c json")
    assert (ok, out.strip()) == (True, "2")


def _without_held_files(records: Path) -> Path:
    """The wrapper as it runs where not all files may be open at once."""
    source = Path(landlock_exec.__file__).read_text().replace("    hold = os.path", "    hold = False and os.path")
    assert "hold = False" in source
    copy = records.parents[2] / "landlock_exec.py"
    copy.write_text(source)
    return copy


@pytest.mark.parametrize("command", ["grep -rl alpha . | wc -l", "grep -rl alpha . | sort | head -3", "grep -rl alpha ."])
async def test_a_view_that_cannot_be_finished_fails_the_whole_pipeline(
    records: Path, monkeypatch: pytest.MonkeyPatch, command: str,
) -> None:
    """Later commands would run in the unfinished folder, and ``wc -l`` would answer 0."""
    broken = records.parents[2] / "landlock_exec.py"
    source = Path(landlock_exec.__file__).read_text().replace(
        "                os.symlink(", "                if number > FIRST_FILE_FD:\n                    raise OSError(28, 'No space left on device')\n                os.symlink(")
    assert "No space" in source
    broken.write_text(source)
    monkeypatch.setattr(ss, "_LANDLOCK_EXEC", str(broken))
    ok, out = await run(records, command)
    assert not ok
    assert out.startswith("Command failed (exit 126)")
    assert "No space left on device" in out
    assert "Board" not in out


async def test_few_open_files_allowed_still_searches(records: Path) -> None:
    """Where the process may not hold all files open, the links name the files; the answer and the limits are the same."""
    view = view_of(records)
    code = (
        "import os,resource,sys;resource.setrlimit(resource.RLIMIT_NOFILE,(200,200));"
        "os.execv(sys.executable,[sys.executable,'-I','-S',*sys.argv[1:]])"
    )
    fd = _as_file(view.listing)
    try:
        for command in (["grep", "-Rl", "alpha", "."], ["cat", str(stored(records, SECRET))]):
            out = subprocess.run(
                [sys.executable, "-c", code, landlock_exec.__file__, f"--view={fd}", *(["--build"] if command[0] == "grep" else []),
                 "--", *command], capture_output=True, text=True, pass_fds=(fd,), check=False,
            )
            if command[0] == "grep":
                assert sorted(out.stdout.split()) == [f"./{name(i)}" for i in READABLE], out.stderr
            else:
                assert out.returncode
                assert "secret" not in out.stdout
    finally:
        ss._remove_view(view.dir)
        os.close(fd)


async def test_a_view_that_cannot_be_made_fails_the_command_without_a_path(records: Path, views: Path) -> None:
    if "shm" in str(views):
        pytest.skip("falls back to the disk")
    Path(ss._views_root(str(records))).write_text("in the way")
    ok, out = await tool(records).run_command("c1", "grep -r alpha .")
    assert not ok
    assert "cannot use the record view" in out
    assert str(records.parent.parent) not in out


async def test_a_memory_folder_of_somebody_else_is_not_used(records: Path, views: Path, tmp_path: Path) -> None:
    if "shm" not in str(views):
        pytest.skip("about the memory folder")
    views.symlink_to(tmp_path)
    assert ss._memory_views_root() is None
    ok, _out = await tool(records).run_command("c1", "grep -r alpha .")
    assert ok
    assert not list(tmp_path.glob("v2-*"))


async def test_a_cancelled_command_leaves_no_view(records: Path, views: Path) -> None:
    task = asyncio.create_task(tool(records).run_command("c1", f"tail -f {name(0)}"))  # stays until it is ended
    for _ in range(500):
        if views.is_dir() and os.listdir(views):
            break
        await asyncio.sleep(0.002)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not os.listdir(views)


# ---- what an older version left ----

def _hard_link_view(conn: Path, view_name: str, age: float) -> Path:
    made = Path(ss._views_root(str(conn))) / view_name
    (made / vrid(0)).mkdir(parents=True)
    os.link(stored(conn, 0), made / name(0))
    os.utime(made, (time.time() - age,) * 2)
    return made


def test_hard_links_of_an_older_version_go_once_no_command_can_use_them(records: Path) -> None:
    root = ss._views_root(str(records))
    in_use = _hard_link_view(records, "a" * 32, 5)
    left = _hard_link_view(records, "b" * 32, ss._STALE_HARD_LINK_VIEW_SECS + 5)
    own = Path(root) / "v2-own"
    own.mkdir()
    os.utime(own, (time.time() - 200,) * 2)
    assert ss._sweep_stale_views(root) is True
    assert in_use.exists()
    assert not left.exists()
    assert own.exists()
    os.utime(in_use, (1, 1))
    assert ss._sweep_stale_views(root) is False
    assert stored(records, 0).stat().st_nlink == 1
    assert stored(records, 0).read_text()


async def test_after_a_start_the_sweep_looks_again_until_none_is_left(records: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mount = records.parents[2]
    shutil.move(str(mount / "PipesHub"), str(mount / "mount" / "org" / "PipesHub")) if (mount / "mount" / "org").mkdir(parents=True) is None else None
    conn = mount / "mount" / "org" / "PipesHub" / "records" / "c1"
    fresh = _hard_link_view(conn, "a" * 32, 0)
    graph = MagicMock(get_all_orgs=AsyncMock(return_value=[{"_key": "org"}]))
    monkeypatch.setattr(ss, "is_local_storage", lambda _cfg: True)
    monkeypatch.setattr(ss, "_stored_mount_name", lambda _cfg: "mount")
    monkeypatch.setattr(ss, "_resolve_mount_root", lambda _name: str(mount / "mount"))
    monkeypatch.setattr(ss, "_STALE_HARD_LINK_VIEW_SECS", 0.3)
    monkeypatch.setattr(ss, "_STARTUP_SWEEP_EVERY_SECS", 0.1)
    await settle(ss.sweep_orphan_views_at_startup(MagicMock(get_config=AsyncMock(return_value={})), graph))
    assert not fresh.exists()
    assert stored(conn, 0).stat().st_nlink == 1
