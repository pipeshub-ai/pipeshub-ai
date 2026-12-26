"""The LiveBus of an install without a Redis server: a run's live frames are posted to Node.

With ``REDIS_MODE=postgres`` or ``inprocess`` a stream written here stays in this process, where no reader is. Node's
internal listener takes the frames instead (``POST /runs/{runId}/live``, with the attempt's own token) and holds them
in memory for the streams it serves. A Node that does not name ``live_frames`` on the claim is sent none.

``publish`` only queues: one task per attempt and channel posts what gathered, one request at a time, so frames arrive in
order and neither the model's tokens nor a command's output ever wait for Node. Best effort, like ``RedisLiveBus``:
a failed or slow post loses its frames, the bus then stays quiet for a backoff period, and the journal supplies the text.
Command output that arrives in that period ends for the run (``BoundedCommandActivity`` stops at the first refused frame, on
Redis too); output that arrives only later goes on, with a gap. The command's result comes from the journal either way.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque
from typing import TYPE_CHECKING, Literal, cast

from app.core.org_context import spawn_detached
from app.harness.livebus import DOWN_BACKOFF_S, RedisLiveBus, encode_frame
from app.services.redis.connection_provider_factory import default_redis_mode
from harness_core.journal.live_rate import LiveRateCap
from harness_core.journal.types import OwnershipLost
from harness_core.logs import HarnessLog

if TYPE_CHECKING:
    from pydantic import JsonValue

    from app.harness.journal_node import NodeJournal
    from app.harness.journal_node.client import AttemptRoute
    from harness_core.journal.ports import LiveSinkPort
    from harness_core.journal.types import LiveFrame

Channel = Literal["live", "activity"]

# Nothing waits on a post, so it may take longer than a Redis write.
NODE_POST_TIMEOUT_S = 1.0
# At most ten posts a second for one run: a frame that follows another waits this long for company.
NODE_POST_INTERVAL_S = 0.1
# Under Node's ``MAX_LIVE_FRAMES_PER_POST`` and, once the frames' JSON is escaped again, its 1 MB body limit.
NODE_BATCH_FRAMES = 100
NODE_BATCH_BYTES = 400 * 1024
QUEUE_FRAMES = 1_000
QUEUE_BYTES = 4 * 1024 * 1024
MAX_LANES = 1_024
_NO_REDIS_SERVER = ("postgres", "inprocess")


class _Lane:
    """One attempt's frames on one channel, waiting for their post."""

    def __init__(self, route: AttemptRoute | None) -> None:
        self.route = route
        self.queue: deque[tuple[dict[str, str], int]] = deque()
        self.queued = 0
        self.task: asyncio.Task[None] | None = None
        self.refused = False
        self.dropped = False
        self.paused_until = 0.0

    def take(self) -> list[dict[str, str]]:
        batch: list[dict[str, str]] = []
        size = 0
        while self.queue and len(batch) < NODE_BATCH_FRAMES and size + self.queue[0][1] <= NODE_BATCH_BYTES:
            fields, taken = self.queue.popleft()
            batch.append(fields)
            size += taken
        self.queued -= size
        return batch

    def clear(self) -> None:
        self.queue.clear()
        self.queued = 0


class NodeLiveBus:
    """``LiveSinkPort`` over Node's internal route."""

    def __init__(
        self,
        journal: NodeJournal,
        *,
        channel: Channel = "live",
        timeout_s: float = NODE_POST_TIMEOUT_S,
        backoff_s: float = DOWN_BACKOFF_S,
        interval_s: float = NODE_POST_INTERVAL_S,
        cap: LiveRateCap | None = None,
    ) -> None:
        self._journal = journal
        self._channel: Channel = channel
        self._timeout_s = timeout_s
        self._backoff_s = backoff_s
        self._interval_s = interval_s
        self.cap = cap or LiveRateCap()
        self._lanes: OrderedDict[tuple[str, int], _Lane] = OrderedDict()
        self._tasks: set[asyncio.Task[None]] = set()
        self._down_until = 0.0
        self._log = HarnessLog.named("app.harness.livebus", channel=channel)

    async def publish(self, frame: LiveFrame) -> None:
        if not self.cap.admit(frame.run_id):
            return
        lane = self._lane(frame)
        if time.monotonic() < max(self._down_until, lane.paused_until):
            raise ConnectionError("live bus backing off after a failure")
        if lane.route is None:
            return
        if lane.refused:
            raise ConnectionError("Node refused this attempt's live frames")
        fields = encode_frame(frame)
        size = len(fields["d"].encode())
        if size > NODE_BATCH_BYTES or len(lane.queue) >= QUEUE_FRAMES or lane.queued + size > QUEUE_BYTES:
            if not lane.dropped:
                lane.dropped = True
                self._log.warning("live.frames_dropped", runId=frame.run_id, reasonCode="live_queue", size=size)
            return
        lane.queue.append((fields, size))
        lane.queued += size
        if lane.task is None:
            lane.task = spawn_detached(self._post(frame.run_id, lane, lane.route), name="live-frames")
            self._tasks.add(lane.task)
            lane.task.add_done_callback(self._tasks.discard)

    def _lane(self, frame: LiveFrame) -> _Lane:
        # Per attempt: a superseded attempt still in this process must not take turns with its successor over one lane.
        key = (frame.run_id, frame.fence)
        lane = self._lanes.get(key)
        if lane is None:
            lane = self._lanes[key] = _Lane(self._journal.live_route(frame.run_id, frame.fence))
            while len(self._lanes) > MAX_LANES:
                _ = self._lanes.popitem(last=False)
        self._lanes.move_to_end(key)
        return lane

    async def _post(self, run_id: str, lane: _Lane, route: AttemptRoute) -> None:
        try:
            while lane.queue:
                frames = cast("list[JsonValue]", lane.take())
                async with asyncio.timeout(self._timeout_s):
                    response = await route.post(
                        "/live", body={"channel": self._channel, "frames": frames}, operation="live.publish"
                    )
                if response.status_code >= 500:
                    raise ConnectionError(f"Node answered {response.status_code}")
                if response.is_error:
                    # This attempt's alone (its token has expired): the other runs' frames go on.
                    lane.refused = True
                    lane.clear()
                    self._log.warning("live.frames_refused", runId=run_id, status=response.status_code)
                    return
                await asyncio.sleep(self._interval_s)
        except OwnershipLost:
            lane.refused = True
            lane.clear()
        except TimeoutError:
            # One slow answer says nothing about the other runs' posts; each has its own time limit.
            lane.paused_until = time.monotonic() + self._backoff_s
            lane.clear()
            self._log.warning("live.post_failed", runId=run_id, errorType="TimeoutError")
        except Exception as exc:
            self._down_until = time.monotonic() + self._backoff_s
            for waiting in self._lanes.values():
                waiting.clear()
            lane.clear()
            self._log.warning("live.post_failed", runId=run_id, errorType=type(exc).__name__)
        finally:
            lane.task = None

    async def aclose(self) -> None:
        """What is still queued is dropped: its runs have left this process, and the journal holds their text."""
        tasks = list(self._tasks)
        for task in tasks:
            _ = task.cancel()
        _ = await asyncio.gather(*tasks, return_exceptions=True)


class LiveSinks:
    """Where a process's runs publish: their chat deltas (``chat``) and their command output (``activity()``)."""

    def __init__(self, live: RedisLiveBus | None, journal: NodeJournal) -> None:
        self._redis = live
        self._node: tuple[NodeLiveBus, NodeLiveBus] | None = None
        if default_redis_mode() in _NO_REDIS_SERVER:
            self._node = (NodeLiveBus(journal), NodeLiveBus(journal, channel="activity"))
        self.chat: LiveSinkPort | None = self._node[0] if self._node is not None else live

    @property
    def transport(self) -> str:
        if self._node is not None:
            return "node"
        return "redis" if self._redis is not None else "none"

    def activity(self) -> LiveSinkPort | None:
        if self._node is not None:
            return self._node[1]
        return self._redis.activity_bus() if self._redis is not None else None

    async def aclose(self) -> None:
        """Before the journal closes: a post goes through it. A Redis bus is its creator's to close."""
        for bus in self._node or ():
            await bus.aclose()


__all__ = ["LiveSinks", "NodeLiveBus"]
