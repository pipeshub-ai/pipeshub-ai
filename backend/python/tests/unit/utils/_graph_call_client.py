"""A stand-in graph client for test_graph_call_metrics: its frames are the "client" the statement-name walk skips."""
from app.utils import graph_call_metrics

SKIP = (__name__,)


class FakeGraphClient:
    def __init__(self, behaviour) -> None:
        self.behaviour = behaviour

    @graph_call_metrics.measured("fakedb", "run", skip=SKIP)
    async def run(self, query: str, params: dict | None = None) -> list:
        call = graph_call_metrics.current_call()
        if call is not None:
            call.note_server(2.0, 1.0)
        return await self.behaviour()
