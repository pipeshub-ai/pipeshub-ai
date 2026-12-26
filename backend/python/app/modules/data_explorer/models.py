"""Request bodies of the explorer's routes. Every name a store sees is checked here against a plain pattern."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .settings import NEIGHBOURS_MAX, REASONS, SEARCH_MAX

NAME = r"^[A-Za-z][A-Za-z0-9_]{0,63}$"
FIELD = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
NODE_ID = Field(min_length=1, max_length=256)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionRequest(_Body):
    reason: Literal[REASONS]  # type: ignore[valid-type]
    minutes: int | None = Field(default=None, ge=5, le=480)


class Filter(_Body):
    field: str = Field(pattern=FIELD)
    op: Literal["eq", "prefix", "contains"] = "eq"
    value: str = Field(min_length=1, max_length=512)


class SearchRequest(_Body):
    collection: str = Field(pattern=NAME)
    filter: Filter | None = None
    limit: int = Field(default=50, ge=1, le=SEARCH_MAX)
    cursor: str | None = Field(default=None, max_length=256)


class NodeRequest(_Body):
    collection: str = Field(pattern=NAME)
    id: str = NODE_ID


class ExpandRequest(_Body):
    collection: str = Field(pattern=NAME)
    id: str = NODE_ID
    edgeCollection: str = Field(pattern=NAME)
    direction: Literal["out", "in"]
    limit: int = Field(default=100, ge=1, le=NEIGHBOURS_MAX)
    cursor: str | None = Field(default=None, max_length=1024)
