"""``FollowerIO`` over the stage writers: the per-copy writes of the classify and entities stages."""

from collections.abc import Callable, Mapping
from typing import Any

from app.modules.pipeline.models import StageJob
from app.modules.pipeline.stage import StageIO
from app.modules.pipeline.stages.classify_io import GraphClassifyIO
from app.modules.pipeline.stages.entities_io import GraphEntitiesIO
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


class GraphFollowerIO:
    """Delegates to the stage IO the runtime builds for a job whose only bound record is the copy,
    so every write runs under the copy's lease and only while it is on the job's revision."""

    def __init__(self, io_for: Callable[[StageJob], StageIO], graph: IGraphDBProvider) -> None:
        super().__init__()
        self._io_for = io_for
        self._graph = graph

    def _classify(self, job: StageJob) -> GraphClassifyIO:
        io = self._io_for(job.model_copy(update={"stage": "classify"}))
        assert isinstance(io, GraphClassifyIO)
        return io

    def _entities(self, job: StageJob) -> GraphEntitiesIO:
        io = self._io_for(job.model_copy(update={"stage": "entities"}))
        assert isinstance(io, GraphEntitiesIO)
        return io

    async def write_classification(
        self, job: StageJob, copy_id: str, output: str, snapshot: Mapping[str, Any] | None
    ) -> bool:
        return await self._classify(job).write_for_copy(job, copy_id, output, dict(snapshot) if snapshot else None)

    async def write_mentions(self, job: StageJob, copy_id: str, snapshot: Mapping[str, Any]) -> bool:
        return await self._entities(job).write_for_copy(job, copy_id, dict(snapshot))

    async def copy_from_twin(self, job: StageJob, twin_id: str, copy_id: str, stage: str) -> bool:
        if stage == "classify":
            return await self._classify(job).copy_from_twin(job, twin_id, copy_id)
        return await self._entities(job).copy_from_twin(job, twin_id, copy_id)

    async def resolve_snapshot(self, job: StageJob, copy_id: str, output: str) -> dict[str, Any] | None:
        return await self._classify(job).resolve_for_copy(job, copy_id, output)

    async def persist_for_copy(self, job: StageJob, copy_id: str, output: str) -> bool:
        return await self._entities(job).persist_for_copy(job, copy_id, output)
