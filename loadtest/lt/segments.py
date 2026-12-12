"""Run the in-container sampler as a series of short segments.

Each segment is one `docker exec ... python3 -` with its own deadline. A host
that dies (SIGKILL) leaves at most one segment's agent behind, bounded by that
deadline; a container restart or an exec death is a `gap` record and a
relaunch, never an end of the run. The host reads the agent's rows and writes
them through one bounded writer.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .processes import payload


class BoundedWriter:
    """Appends JSON rows to one file up to `max_bytes`. Past the cap it writes a
    single `truncated` record and drops the rest; it never rotates, because the
    leak fit needs the oldest samples."""

    def __init__(self, path: Path, max_bytes: int) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.bytes = 0
        self.truncated = False
        self._lock = threading.Lock()
        self._fh = self.path.open("a", encoding="utf-8")

    def write(self, row: dict) -> bool:
        line = json.dumps(row, separators=(",", ":")) + "\n"
        with self._lock:
            if self.truncated:
                return False
            if self.bytes + len(line) > self.max_bytes:
                self.truncated = True
                self._fh.write(json.dumps({"type": "truncated", "t": time.time(), "bytes": self.bytes}) + "\n")
                self._fh.flush()
                return False
            self._fh.write(line)
            self.bytes += len(line)
            return True

    def flush(self) -> None:
        with self._lock:
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.close()
            except OSError:
                pass


class SegmentSupervisor(threading.Thread):
    """Keeps one agent running in one container until `stop` is set."""

    def __init__(
        self,
        target,
        container: str,
        sink: Callable[[dict], None],
        stop: threading.Event,
        *,
        interval_s: float,
        segment_s: float,
        stop_file: str,
        options: Optional[dict] = None,
        user: Optional[str] = None,
        now: Callable[[], float] = time.time,
        backoff: tuple = (1.0, 10.0),
        name: Optional[str] = None,
    ) -> None:
        super().__init__(name=name or f"seg-{container}", daemon=True)
        self.target = target
        self.container = container
        self.sink = sink
        self.stop_event = stop
        self.interval_s = interval_s
        self.segment_s = segment_s
        self.stop_file = stop_file
        self.options = options or {}
        self.user = user
        self.now = now
        self.backoff = backoff
        self.stream = None
        self.segments = 0
        self.pids: list = []  # every exec client pid started, for the cleanup check
        self._payload = payload()

    def close(self) -> None:
        stream = self.stream
        if stream is not None:
            stream.close()

    # Not `_stderr`: threading.Thread keeps its own attribute of that name.
    def _drain_stderr(self, stream) -> None:
        kept = 0
        for line in stream.lines("stderr"):
            if kept < 5:
                kept += 1
                self.sink({"type": "agent_stderr", "container": self.container, "t": self.now(), "line": line[:300]})

    def run(self) -> None:
        delay = self.backoff[0]
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                stream = self.target.exec_stream(
                    self.container,
                    [
                        "python3",
                        "-",
                        str(self.interval_s),
                        str(self.segment_s),
                        self.stop_file,
                        json.dumps(self.options),
                    ],
                    stdin=self._payload,
                    user=self.user,
                )
            except Exception as exc:  # the docker client itself would not start
                self.sink(
                    {
                        "type": "gap",
                        "container": self.container,
                        "t": self.now(),
                        "reason": f"start_failed: {exc}"[:200],
                    }
                )
                if self.stop_event.wait(delay):
                    return
                delay = min(delay * 2, self.backoff[1])
                continue
            self.stream = stream
            self.pids.append(stream.pid)
            self.segments += 1
            self.sink(
                {"type": "segment", "container": self.container, "t": self.now(), "pid": stream.pid, "user": self.user}
            )
            threading.Thread(target=self._drain_stderr, args=(stream,), daemon=True).start()
            for line in stream.lines("stdout"):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                row["container"] = self.container
                if row.get("type") == "clock":
                    row["host_t"] = self.now()
                self.sink(row)
            rc = stream.proc.poll()
            if rc is None:
                try:
                    rc = stream.proc.wait(timeout=2)
                except Exception:
                    rc = None
            stream.close()
            ran = time.monotonic() - started
            if self.stop_event.is_set():
                return
            if ran < self.segment_s * 0.9:
                self.sink(
                    {
                        "type": "gap",
                        "container": self.container,
                        "t": self.now(),
                        "reason": "exec_exit",
                        "rc": rc,
                        "ran_s": round(ran, 2),
                    }
                )
                if self.stop_event.wait(delay):
                    return
                delay = min(delay * 2, self.backoff[1])
            else:
                delay = self.backoff[0]
