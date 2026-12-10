from ..backend import NOOP

JANITOR_RUNS = NOOP
JANITOR_ITEMS = NOOP
JANITOR_BATCH_SECONDS = NOOP
JANITOR_BACKLOG = NOOP


def record_janitor_run(task: str, outcome: str) -> None:
    return None


def record_janitor_items(task: str, result: str, n: int, *, dry_run: bool) -> None:
    return None


def observe_janitor_batch(task: str, seconds: float) -> None:
    return None


def set_janitor_backlog(task: str, n: int) -> None:
    return None
