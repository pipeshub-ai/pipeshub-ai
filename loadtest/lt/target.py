"""Locating the stack under test and talking to its container.

Both supported deployments (the prebuilt `docker-compose.yml` image and the
hot-reload dev compose) run every service as sibling processes inside a single
container, so per-container CPU/memory says nothing about connector-vs-indexing.
Everything here is therefore process-oriented, not container-oriented.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

from . import agent as agent_mod
from .processes import payload as build_payload

# Sibling containers worth sampling; the app container is sampled per-process
# by the in-container agent instead.
STATEFUL_CONTAINERS = ("arango", "neo4j", "qdrant", "redis", "mongodb", "kafka-1", "etcd")


class TargetError(RuntimeError):
    pass


@dataclass(frozen=True)
class ContainerRef:
    name: str
    service: str
    image: str
    id: str


@dataclass(frozen=True)
class State:
    restart_count: int
    oom_killed: bool
    exit_code: int
    running: bool
    started_at: str = ""
    id: str = ""


class Stream:
    """A child process whose output is read line by line and which can always be
    closed, by its recorded pid, whatever it is blocked on.

    stdout and stderr stay apart: `lines("stdout")` and `lines("stderr")` each
    block until their pipe closes. Callers read each in its own thread.
    """

    def __init__(self, proc: subprocess.Popen, stdin_text: str | None = None) -> None:
        self.proc = proc
        self.pid = proc.pid
        self._closed = threading.Event()
        if stdin_text is not None and proc.stdin is not None:
            threading.Thread(target=self._feed, args=(stdin_text,), daemon=True).start()

    def _feed(self, text: str) -> None:
        try:
            self.proc.stdin.write(text)
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass

    def lines(self, which: str = "stdout") -> Iterator[str]:
        pipe = self.proc.stdout if which == "stdout" else self.proc.stderr
        if pipe is None:
            return
        try:
            for line in pipe:
                yield line.rstrip("\r\n")
        except (OSError, ValueError):
            return

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def close(self, grace: float = 2.0) -> None:
        self._closed.set()
        proc = self.proc
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    pass
        # The watcher may have gone before its client did: end whatever is left of the process group.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except (OSError, ValueError):
                pass


@dataclass
class Target:
    base_url: str
    container: str
    docker: str = "docker"
    extra_containers: list[str] = field(default_factory=list)
    #: Starts a child process; tests swap it. The docker binary itself is also
    #: injectable (`docker=`), which is how the stub-docker tests work.
    popen: Callable[..., subprocess.Popen] = subprocess.Popen

    def run(self, args: list[str], *, timeout: int = 60, check: bool = True) -> str:
        proc = subprocess.run(
            [self.docker, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and proc.returncode != 0:
            raise TargetError(f"docker {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
        return proc.stdout

    def exec(self, args: list[str], *, privileged: bool = False, timeout: int = 60, check: bool = True) -> str:
        flags = ["exec"]
        if privileged:
            flags.append("--privileged")
        return self.run([*flags, self.container, *args], timeout=timeout, check=check)

    def copy_out(self, remote: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        self.run(["cp", f"{self.container}:{remote}", str(local)])

    def running_containers(self) -> list[str]:
        out = self.run(["ps", "--format", "{{.Names}}"])
        return [line.strip() for line in out.splitlines() if line.strip()]

    def stateful_containers(self) -> list[str]:
        running = set(self.running_containers())
        found = [c for c in STATEFUL_CONTAINERS if c in running]
        return found + [c for c in self.extra_containers if c in running and c not in found]

    def discover_processes(self) -> dict[int, str]:
        """pid -> service label, as seen from inside the app container."""
        script = build_payload()
        proc = subprocess.run(
            [self.docker, "exec", "-i", self.container, "python3", "-", "1", "0"],
            input=script,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise TargetError(f"process discovery failed: {proc.stderr.strip()}")
        for line in proc.stdout.splitlines():
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "discovery":
                return {int(k): v for k, v in payload["pids"].items()}
        raise TargetError("process discovery produced no result")

    # -- what a soak needs -------------------------------------------------

    def containers(self, label_filter: str | None = None) -> list[ContainerRef]:
        """Running containers, listed fresh each call (membership changes as
        services scale). `label_filter` is a `docker ps --filter` value."""
        args = [
            "ps",
            "--no-trunc",
            "--format",
            '{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Label "com.docker.compose.service"}}',
        ]
        if label_filter:
            args[1:1] = ["--filter", label_filter]
        out = self.run(args, timeout=30)
        refs = []
        for line in out.splitlines():
            parts = line.rstrip("\r").split("\t")
            if len(parts) < 4 or not parts[1]:
                continue
            refs.append(ContainerRef(name=parts[1], service=parts[3] or parts[1], image=parts[2], id=parts[0]))
        return refs

    #: The shell that runs the watcher. dash (Debian and Ubuntu's /bin/sh) gives a background command /dev/null for stdin
    #: *before* it applies the command's own redirections, so the payload has to be carried on another descriptor.
    SHELL = "sh"

    @staticmethod
    def _guarded(cmd: list[str]) -> list[str]:
        """Run `cmd` under a small watcher that ends it when this process is gone.

        A client left by a SIGKILLed host (`docker logs --follow`, `docker exec`) would otherwise live as long as
        its container. The watcher polls the parent's pid once a second and kills the client; a TERM to the
        watcher (Stream.close) kills it at once. Where there is no POSIX shell the command runs unwatched.
        """
        if os.name != "posix" or shutil.which(Target.SHELL) is None:
            return cmd
        script = (
            "P=$1; shift; exec 3<&0; \"$@\" <&3 3<&- & c=$!; exec 3<&-; trap 'kill $c 2>/dev/null; exit 0' TERM INT HUP; "
            'while kill -0 "$P" 2>/dev/null && kill -0 $c 2>/dev/null; do sleep 1; done; '
            "kill $c 2>/dev/null; wait $c 2>/dev/null"
        )
        return [Target.SHELL, "-c", script, "sh", str(os.getpid()), *cmd]

    def exec_stream(self, container: str, argv: list[str], stdin: str | None = None, user: str | None = None) -> Stream:
        cmd = [self.docker, "exec", "-i"]
        if user:
            cmd += ["--user", user]
        cmd += [container, *argv]
        proc = self.popen(
            self._guarded(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        return Stream(proc, stdin)

    def log_stream(self, container: str, since: str | None = None) -> Stream:
        cmd = [self.docker, "logs", "--timestamps", "--follow"]
        if since:
            cmd += ["--since", since]
        cmd.append(container)
        proc = self.popen(
            self._guarded(cmd),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        return Stream(proc)

    def read_cgroup(self, container: str, *, user: str | None = None) -> dict:
        """The container's cgroup v2 counters through a `cat`, for containers with
        no python3. Same parser as the agent's."""
        names = agent_mod.CGROUP_FILES
        script = "for f in {names}; do echo \"== $f\"; cat /sys/fs/cgroup/$f 2>/dev/null; done; echo '== inode'; stat -c %i /sys/fs/cgroup 2>/dev/null".format(
            names=" ".join(names)
        )
        args = ["exec"] + (["--user", user] if user else []) + [container, "sh", "-c", script]
        out = self.run(args, timeout=20)
        files: dict[str, str] = {}
        current = None
        for line in out.splitlines():
            line = line.rstrip("\r")
            if line.startswith("== "):
                current = line[3:]
                files[current] = ""
            elif current is not None:
                files[current] += line + "\n"
        inode = None
        try:
            inode = int(files.pop("inode", "").strip())
        except ValueError:
            pass
        return agent_mod.parse_cgroup(files, inode)

    def container_state(self, container: str) -> State:
        fmt = (
            "{{.RestartCount}}|{{.State.OOMKilled}}|{{.State.ExitCode}}|{{.State.Running}}|{{.State.StartedAt}}|{{.Id}}"
        )
        out = self.run(["inspect", "--format", fmt, container], timeout=20).strip()
        restart, oom, code, running, started, cid = (out.split("|") + [""] * 6)[:6]
        return State(int(restart or 0), oom == "true", int(code or 0), running == "true", started, cid)

    def has_python(self, container: str) -> Optional[bool]:
        """True if python3 runs there, False if the container has no interpreter, None if it could not be asked (a
        timeout, a container still starting, a busy daemon): only a missing interpreter makes a datastore."""
        try:
            self.run(["exec", container, "python3", "-c", "pass"], timeout=20)
            return True
        except subprocess.TimeoutExpired:
            return None
        except TargetError as exc:
            text = str(exc)
            return False if ("not found" in text or "(127)" in text or "(126)" in text) else None

    def reset_backend_timing(self) -> None:
        self.exec(["rm", "-f", "/tmp/lt-backend-timing.jsonl"], check=False)

    def collect_backend_timing(self, dest: Path) -> bool:
        try:
            self.copy_out("/tmp/lt-backend-timing.jsonl", dest)
            return dest.exists() and dest.stat().st_size > 0
        except TargetError:
            return False

    def count_log_matches(self, pattern: str, since_seconds: int) -> int:
        """Occurrences of `pattern` in the app container's log over the window.

        Used to spot upstream throttling: when a SaaS source rate-limits, the
        connector's CPU flattens out and that looks exactly like saturation.
        The distinction matters, so it is measured rather than assumed.
        """
        try:
            out = self.run(
                ["logs", "--since", f"{max(int(since_seconds), 1)}s", self.container],
                timeout=120,
                check=False,
            )
        except Exception:
            return -1
        import re

        return len(re.findall(pattern, out, flags=re.IGNORECASE))

    def preflight(self) -> list[str]:
        """Return a list of problems; empty means good to go."""
        problems: list[str] = []
        if shutil.which(self.docker) is None:
            return [f"`{self.docker}` not found on PATH"]
        try:
            running = self.running_containers()
        except TargetError as exc:
            return [f"cannot talk to the docker daemon: {exc}"]
        if self.container not in running:
            problems.append(f"container `{self.container}` is not running (running: {', '.join(running) or 'none'})")
            return problems
        try:
            found = self.discover_processes()
        except TargetError as exc:
            problems.append(str(exc))
            return problems
        if "connector" not in found.values():
            problems.append(
                "no connector service process found inside the container "
                "(looked for a process whose cmdline contains app.connectors_serve "
                "or app.connectors_main)"
            )
        return problems
