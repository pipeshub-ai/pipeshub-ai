"""A page of accounts, contacts or leads is saved whole, or else without the rows the store refuses."""

from __future__ import annotations

import pytest

from app.connectors.sources.salesforce.people_companies import save_rows
from app.schema.node_validator import SchemaValidationError
from app.services.graph_db.errors import UniqueConstraintViolation

PAGE = list(range(16))
ADDRESS = "office@acme.example"
SCHEMA = SchemaValidationError("people", "at 'phone': value is too long")
ODD = RuntimeError(f"cannot store the value of {ADDRESS}")


class _Store:
    """Saves the rows of one call, or none of them when it refuses one."""

    def __init__(self, refused: dict[int, Exception]) -> None:
        self.refused = refused
        self.asked: list[list[int]] = []
        self.saved: list[int] = []
        self.skipped: dict[int, Exception] = {}

    async def save(self, rows: list[int]) -> None:
        self.asked.append(list(rows))
        for row in rows:
            if row in self.refused:
                raise self.refused[row]
        self.saved += rows

    async def take(self, page: list[int]) -> None:
        await save_rows(page, self.save, self.skipped.__setitem__)


async def test_a_page_the_store_takes_is_saved_at_once() -> None:
    store = _Store({})
    await store.take(PAGE)
    assert (store.asked, store.skipped) == ([PAGE], {})


@pytest.mark.parametrize("refused", [{5}, {0, 15}, {4, 5, 6, 7}, set(range(1, 16))], ids=["one", "the ends", "a quarter", "all but one"])
async def test_only_the_rows_it_refuses_are_left_out(refused: set[int]) -> None:
    store = _Store(dict.fromkeys(refused, ODD))
    await store.take(PAGE)
    assert store.saved == [row for row in PAGE if row not in refused]
    assert store.skipped.keys() == refused
    if len(refused) == 1:
        assert len(store.asked) <= 9, "by halves, not row by row"


@pytest.mark.parametrize("error", [
    SCHEMA,
    UniqueConstraintViolation("people"),
    RuntimeError("{neo4j_code: Neo.ClientError.Schema.ConstraintValidationFailed} {message: Node(7) already exists}"),
], ids=["the schema", "a unique rule", "a unique rule in the words of the store"])
async def test_a_page_of_rows_that_cannot_be_stored_does_not_end_the_sync(error: Exception) -> None:
    store = _Store(dict.fromkeys(PAGE, error))
    await store.take(PAGE)
    assert store.skipped.keys() == set(PAGE)


async def test_a_store_that_refuses_one_row_after_the_other_is_at_fault() -> None:
    store = _Store(dict.fromkeys(PAGE, ODD))
    with pytest.raises(RuntimeError) as raised:
        await store.take(PAGE)
    assert raised.value is ODD
    assert store.skipped == {}, "no row is to blame"

    few = _Store(dict.fromkeys(PAGE, ODD))
    await few.take(PAGE[:9])
    assert few.skipped.keys() == set(PAGE[:9])


@pytest.mark.parametrize("error", [ConnectionError("gone"), TimeoutError(), TypeError("unexpected argument"), AttributeError("x")],
                         ids=lambda error: type(error).__name__)
async def test_what_no_row_is_to_blame_for_is_raised_at_once(error: Exception) -> None:
    store = _Store({5: error})
    with pytest.raises(type(error)):
        await store.take(PAGE)
    assert (store.asked, store.skipped) == ([PAGE], {})


async def test_what_is_told_of_a_row_holds_nothing_the_store_said() -> None:
    """It goes to the log, and the store can quote an address. The schema's error names a field and a rule only."""
    store = _Store({3: ODD, 4: SCHEMA})
    await store.take(PAGE)
    told = store.skipped[3]
    assert ADDRESS not in str(told)
    assert (told.__cause__, told.__context__) == (None, None)
    assert store.skipped[4] is SCHEMA


class _SlowStore(_Store):
    """Runs out of time with more than ``most`` rows in one call; such rows may be written again so many times."""

    def __init__(self, most: int, again: int) -> None:
        super().__init__({})
        self.most, self.again = most, again

    async def save(self, rows: list[int]) -> None:
        if len(rows) > self.most:
            self.asked.append(list(rows))
            raise TimeoutError
        await super().save(rows)

    async def may_write_again(self, error: Exception, rows: int) -> bool:
        assert (type(error), rows) == (TimeoutError, len(self.asked[-1]))
        self.again -= 1
        return self.again >= 0

    async def take(self, page: list[int]) -> None:
        await save_rows(page, self.save, self.skipped.__setitem__, self.may_write_again)


LONG_PAGE = list(range(250))


async def test_a_long_page_is_saved_in_parts() -> None:
    store = _Store({205: ODD})
    await store.take(LONG_PAGE)
    assert [len(rows) for rows in store.asked[:3]] == [100, 100, 50]
    assert store.saved == [row for row in LONG_PAGE if row != 205]
    assert store.skipped.keys() == {205}


async def test_one_that_runs_out_of_time_is_saved_in_smaller_parts_and_so_are_those_after_it() -> None:
    store = _SlowStore(most=30, again=2)
    await store.take(LONG_PAGE)
    assert [len(rows) for rows in store.asked] == [100, 50, *[25] * 10]
    assert (store.saved, store.skipped) == (LONG_PAGE, {})


async def test_one_that_still_does_ends_the_sync() -> None:
    store = _SlowStore(most=10, again=2)
    with pytest.raises(TimeoutError):
        await store.take(LONG_PAGE)
    assert [len(rows) for rows in store.asked] == [100, 50, 25]
    assert (store.saved, store.skipped) == ([], {}), "no row is to blame"


async def test_a_row_on_its_own_is_tried_again_too() -> None:
    store = _SlowStore(most=0, again=1)
    with pytest.raises(TimeoutError):
        await store.take([1])
    assert store.asked == [[1], [1]]
