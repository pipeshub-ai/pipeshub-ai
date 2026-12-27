"""``tests.support.cursor_config``: the configuration and the reader the cursor tests share."""

from __future__ import annotations

import pytest

from app.config.constants.service import config_node_constants
from tests.support.cursor_config import cursor_config, printed_cursor


@pytest.mark.parametrize(("secret", "held"), [("s3", {"scopedJwtSecret": "s3"}), (None, {})])
async def test_it_answers_the_secret_and_every_other_keys_default(secret: str | None, held: dict) -> None:
    config = cursor_config(secret)
    assert await config.get_config(config_node_constants.SECRET_KEYS.value, use_cache=True) == held
    assert await config.get_config("another key", default={"a": 1}) == {"a": 1}


def test_printed_cursor_reads_the_continue_call() -> None:
    assert printed_cursor('More records may exist: find(id="t1", cursor="abc")') == "abc"
    with pytest.raises(IndexError):
        printed_cursor("That was the last page.")
