"""``harness_core.repos.git_cli``: the shared hardened-git primitives (config, environment, parsers, kill, drain, classifier)."""

from __future__ import annotations

import asyncio
import http.server
import os
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

import pytest

from harness_core.repos import fetch, git_cli
from harness_core.repos.git_cli import (
    GitFailure,
    classify_failure,
    config_names_a_remote,
    config_pairs,
    descendants,
    drain_stderr,
    git_env,
    iter_ls_tree,
    kill_group,
    session_members,
    without_remote_lines,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

GIT = "/usr/bin/git"


def test_fetch_reexports_the_moved_names() -> None:
    for name in ("git_env", "git_version", "MIN_GIT"):
        assert getattr(fetch, name) is getattr(git_cli, name)
    assert fetch.git_config_args("1.2.3.4", "h", None)[: 2 * len(config_pairs())] == [
        part for k, v in config_pairs() for part in ("-c", f"{k}={v}")
    ]


def test_a_fetch_may_use_https_and_a_read_may_use_no_transport() -> None:
    assert ("protocol.https.allow", "always") in config_pairs()
    assert ("protocol.https.allow", "never") in config_pairs(reads=True)
    assert ("protocol.https.allow", "always") not in config_pairs(reads=True)
    assert all(k != "protocol.https.allow" for k, _ in git_cli.HARDENED_BASE)


def test_the_environment_is_built_from_nothing_and_reads_close_the_protocol_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    fetch_env, read_env = git_env(tmp_path), git_env(tmp_path, reads=True)
    assert "HTTPS_PROXY" not in fetch_env and "GITHUB_TOKEN" not in fetch_env
    assert fetch_env["GIT_ALLOW_PROTOCOL"] == "https" and "GIT_NO_LAZY_FETCH" not in fetch_env
    # GIT_ALLOW_PROTOCOL overrides protocol.*.allow, so a read's is empty, not "https".
    assert read_env["GIT_ALLOW_PROTOCOL"] == "" and read_env["GIT_NO_LAZY_FETCH"] == "1"


def test_ls_tree_is_parsed_from_chunks_cut_anywhere_and_keeps_raw_names() -> None:
    data = b"040000 tree aa\tdir\x00100644 blob bb\tdir/a b.txt\x00120000 blob cc\tl\x00100644 blob dd\tbad\xff.txt\x00junk\x00"
    whole = list(iter_ls_tree([data]))
    for cut in range(1, len(data)):
        assert list(iter_ls_tree([data[:cut], data[cut:]])) == whole
    assert [(e.mode, e.kind, e.sha, e.path) for e in whole] == [
        (b"040000", b"tree", b"aa", b"dir"),
        (b"100644", b"blob", b"bb", b"dir/a b.txt"),
        (b"120000", b"blob", b"cc", b"l"),
        (b"100644", b"blob", b"dd", b"bad\xff.txt"),
    ]
    assert whole[1].decoded_path() == "dir/a b.txt" and whole[3].decoded_path() is None
    assert list(iter_ls_tree([])) == []


def test_ls_tree_reads_the_sizes_a_long_listing_adds() -> None:
    data = b"040000 tree aa       -\td\x00100644 blob bb       1\td/a b\x00100644 blob cc 1234567\tc\x00100644 blob dd       0\te\x00"
    assert [(e.path, e.size) for e in iter_ls_tree([data])] == [(b"d", 0), (b"d/a b", 1), (b"c", 1234567), (b"e", 0)]
    assert fetch.tree_bytes(data) == 4096 + 302 * 4096


def test_the_harness_listing_keeps_lossy_decoding() -> None:
    tree = fetch.parse_tree_listing(b"040000 tree aa\td\x00100644 blob bb\td/f\xff\x00")
    assert tree.folders == frozenset({"d"}) and tree.files == frozenset({"d/f�"})


@pytest.mark.parametrize(
    ("stderr", "code", "kind", "detail"),
    [
        ("fatal: unable to access 'x': The requested URL returned error: 302", None, "redirect", None),
        ("fatal: unable to access 'x': The requested URL returned error: 404", None, "not_found", None),
        ("fatal: repository 'https://x/y.git/' not found", None, "not_found", None),
        ("error: unable to read askpass response from '/bin/false'\nfatal: could not read Username for 'https://x': terminal prompts disabled", 128, "auth", None),
        ("fatal: Authentication failed for 'https://x/'", 128, "auth", None),
        ("fatal: Remote branch nope not found in upstream origin", 128, "ref_not_found", None),
        ("fatal: remote error: upload-pack: not our ref 0123456789abcdef0123456789abcdef01234567", 128, "not_our_ref", None),
        ("error: object 0123abcd: badTimezone: invalid author/committer line\nfatal: fsck error in packed object", 128, "fsck", "badTimezone"),
        ("fatal: fsck error in packed object", 128, "fsck", None),
        ("fatal: unable to access 'x': SSL certificate problem", 128, "tls", None),
        ("fatal: write error: No space left on device", 128, "disk", None),
        ("whatever", -25, "disk", None),
        ("fatal: index-pack died of signal 25", 128, "disk", None),
        ("fatal: unable to create thread: Cannot allocate memory", 128, "memory", None),
        ("remote: refused\nfatal: unable to access 'x': The requested URL returned error: 429", 128, "http_status", "429"),
        ("", -9, "stopped", "9"),
        ("fatal: unable to access 'https://x/': Could not resolve host: github.com", 128, "transport", None),
        ("fatal: unable to access 'https://x/': Failed to connect to x port 443 after 3 ms: Couldn't connect to server", 128, "transport", None),
        ("fatal: unable to access 'https://x/': Recv failure: Connection reset by peer", 128, "transport", None),
        ("remote: Connection refused\nfatal: early EOF", 128, "other", None),
        ("something else", 1, "other", None),
    ],
)
def test_the_classifier_works_from_git_text_not_only_from_numbers(stderr: str, code: int | None, kind: str, detail: str | None) -> None:
    assert classify_failure(stderr, code) == GitFailure(kind, detail)


def test_the_classifier_returns_a_class_never_the_hosts_text() -> None:
    failure = classify_failure("remote: SECRET-BANNER\nfatal: unable to access 'x': The requested URL returned error: 429")
    assert "SECRET" not in repr(failure)
    assert without_remote_lines("remote: a\nfatal: b\nremote: c") == "fatal: b"


def test_the_harness_adapter_keeps_its_mapping() -> None:
    cases = {
        "returned error: 302": "repository_redirect",
        "returned error: 401": "repository_not_found",
        "returned error: 403": "repository_not_found",
        "returned error: 404": "repository_not_found",
        "could not read Username": "repository_not_found",
        "Remote branch x not found in upstream origin": "repository_not_found",
        "fsck error": "repository_corrupt",
        "bad object": "repository_corrupt",
        "malformed": "repository_corrupt",
        "SSL connect error": "repository_tls_failed",
        "returned error: 429": "repository_fetch_failed",
        "not our ref abc": "repository_fetch_failed",
        "boom": "repository_fetch_failed",
    }
    assert {text: fetch.failure_of(text).reason for text in cases} == cases


async def test_kill_group_ends_the_group_and_a_member_that_left_it(tmp_path: Path) -> None:
    pidfile = tmp_path / "escaped.pid"
    # The child leaves the process group (setpgrp) but stays in the session, and sleeps; so does the parent.
    child = tmp_path / "child.py"
    child.write_text(f"import os, time\nos.setpgrp()\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    code = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}])\ntime.sleep(60)\n"
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, start_new_session=True)
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        await asyncio.sleep(0.05)
    escaped = int(pidfile.read_text())
    assert escaped in session_members(process.pid)
    kill_group(process.pid)
    await asyncio.wait_for(process.wait(), 5)
    for _ in range(100):
        if escaped not in session_members(process.pid):
            break
        await asyncio.sleep(0.05)
    assert escaped not in session_members(process.pid)
    kill_group(process.pid)  # already gone: no error


def _gone(pid: int) -> bool:
    """Not running: no /proc entry, or a zombie waiting for its (dead or foreign) parent."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            return handle.read().decode().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


async def test_kill_group_also_ends_a_child_that_called_setsid_and_its_own_children(tmp_path: Path) -> None:
    """A child that called setsid leaves the group and the session (git's detached gc does): only the parent-pid
    tree reaches it, and its grandchildren with it."""
    pidfile = tmp_path / "pids"
    grand = "import time\ntime.sleep(60)\n"
    child = tmp_path / "child.py"
    child.write_text(
        "import os, subprocess, sys, time\n"
        "os.setsid()\n"
        f"g = subprocess.Popen([sys.executable, '-c', {grand!r}])\n"
        f"open({str(pidfile)!r}, 'w').write(f'{{os.getpid()}} {{g.pid}}')\n"
        "time.sleep(60)\n"
    )
    code = f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}])\ntime.sleep(60)\n"
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, start_new_session=True)
    # the children are Python start-ups: wait for their pid file as long as the host takes, not for a fixed 5 s
    deadline = time.monotonic() + 120
    while not (pidfile.exists() and pidfile.read_text().count(" ")) and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.05)
    escaped, grandchild = (int(x) for x in pidfile.read_text().split())
    assert escaped not in session_members(process.pid)  # the session scan alone cannot see it
    assert {escaped, grandchild} <= set(descendants(process.pid))
    kill_group(process.pid)
    await asyncio.wait_for(process.wait(), 60)
    deadline = time.monotonic() + 60
    while not all(_gone(p) for p in (escaped, grandchild)) and time.monotonic() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.05)
    assert _gone(escaped) and _gone(grandchild)


async def test_stderr_is_drained_past_the_pipe_buffer_with_a_bounded_tail() -> None:
    code = "import sys\nfor i in range(20000): sys.stderr.write('progress %d\\r' % i)\nsys.stderr.write('fatal: the end\\n')"
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", code, stderr=asyncio.subprocess.PIPE)
    assert process.stderr is not None
    seen: list[str] = []
    tail = await asyncio.wait_for(drain_stderr(process.stderr, tail_bytes=100, on_progress=seen.append), 20)
    await process.wait()
    assert tail.total > 64 * 1024 and len(tail.data) == 100 and tail.text().endswith("fatal: the end\n")
    assert seen[0] == "progress 0" and "fatal: the end" in seen[-1] + "fatal: the end"


class _Counting(http.server.BaseHTTPRequestHandler):
    hits: list[str]

    def do_GET(self) -> None:
        type(self).hits.append(self.path)
        self.send_response(404)
        self.end_headers()

    do_POST = do_GET

    def log_message(self, *args: object) -> None:  # silent
        pass


def _promisor_repo_with_a_missing_blob(root: Path, url: str, *, url_in_config: bool) -> tuple[Path, str]:
    repo = root / "r.git"
    env = {**git_env(root), "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x"}

    def run(*args: str, stdin: bytes | None = None) -> str:
        return subprocess.run([GIT, "--git-dir", str(repo), *args], input=stdin, env=env, check=True, capture_output=True).stdout.decode().strip()

    subprocess.run([GIT, "init", "-q", "--bare", str(repo)], env=env, check=True)
    blob = run("hash-object", "-w", "--stdin", stdin=b"payload")
    tree = run("mktree", stdin=f"100644 blob {blob}\tf\n".encode())
    run("commit-tree", tree, "-m", "c")
    run("config", "core.repositoryformatversion", "1")
    run("config", "extensions.partialclone", "origin")
    run("config", "remote.origin.promisor", "true")
    if url_in_config:
        run("config", "remote.origin.url", url)
    (repo / "objects" / blob[:2] / blob[2:]).unlink()
    return repo, blob


def _cat_file(repo: Path, blob: str, env: dict[str, str], extra: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([GIT, *extra, "--git-dir", str(repo), "cat-file", "-p", blob], env=env, capture_output=True, timeout=30)


@pytest.fixture
def counting_server() -> Iterator[tuple[str, list[str]]]:
    _Counting.hits = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Counting)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/x.git", _Counting.hits
    server.shutdown()
    thread.join(5)
    server.server_close()


def test_a_read_cannot_lazily_fetch_even_with_the_no_lazy_fetch_switch_ignored(tmp_path: Path, counting_server) -> None:
    url, hits = counting_server
    repo, blob = _promisor_repo_with_a_missing_blob(tmp_path, url, url_in_config=True)
    assert config_names_a_remote(repo)
    # The negative control: with the protocol let through, the lazy fetch does reach the server.
    control = {**git_env(tmp_path, reads=True), "GIT_ALLOW_PROTOCOL": "http"}
    control.pop("GIT_NO_LAZY_FETCH")
    _cat_file(repo, blob, control, [])
    assert hits, "the control never reached the server: the probe proves nothing"
    hits.clear()
    # The second layer alone: the switch removed from the environment, the URL still in the repository's config.
    read = git_env(tmp_path, reads=True)
    read.pop("GIT_NO_LAZY_FETCH")
    result = _cat_file(repo, blob, read, config_cli_reads())
    assert result.returncode != 0 and hits == []


def test_a_read_in_a_repository_without_a_remote_url_reaches_nothing(tmp_path: Path, counting_server) -> None:
    url, hits = counting_server
    repo, blob = _promisor_repo_with_a_missing_blob(tmp_path, url, url_in_config=False)
    assert not config_names_a_remote(repo)
    control = {**git_env(tmp_path, reads=True), "GIT_ALLOW_PROTOCOL": "http"}
    control.pop("GIT_NO_LAZY_FETCH")
    _cat_file(repo, blob, control, [])
    assert hits == []  # no URL: nothing to dial, even with the protocol open
    # And the fetch side can still be given the URL on its command line.
    assert git_cli.remote_url_args(url) == ["-c", f"remote.origin.url={url}"]


def config_cli_reads() -> list[str]:
    return git_cli.config_args(config_pairs(reads=True))


def test_the_no_url_config_check_is_false_without_a_config(tmp_path: Path) -> None:
    assert not config_names_a_remote(tmp_path)
    assert os.path.isdir(tmp_path)


def test_a_file_limit_breach_git_reports_only_as_invalid_index_pack_output_is_a_disk_failure() -> None:
    """Git reports an index-pack lost to SIGXFSZ as exit 128 "invalid index-pack output": with a file stopped at the
    ulimit it is a disk breach; without that evidence it stays "other" (a corrupt pack is not a size problem)."""
    text = "fatal: fetch-pack: invalid index-pack output"
    assert classify_failure(text, 128, hit_file_limit=True) == GitFailure("disk")
    assert classify_failure(text, 128) == GitFailure("other")


def test_imports_where_the_platform_has_no_sigxfsz(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows has no SIGXFSZ: the module must still import (it crashed every service there), and a git killed by
    signal 25 is still a disk breach. A fresh copy is loaded, so the module the other tests imported is untouched."""
    import importlib.util
    import signal

    monkeypatch.delattr(signal, "SIGXFSZ", raising=False)
    spec = importlib.util.spec_from_file_location("git_cli_without_sigxfsz", git_cli.__file__)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert module.classify_failure("", -25) == module.GitFailure("disk")
