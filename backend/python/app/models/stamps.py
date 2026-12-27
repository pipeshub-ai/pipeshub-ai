"""One clock reading for a new model's ``created_at`` and ``updated_at``."""

from typing import Self

from pydantic import BaseModel, model_validator


class StampedOnce(BaseModel):
    """A model whose ``created_at`` and ``updated_at`` default to now. Two default factories read the clock twice, so
    a new object could be updated a millisecond after it was created; when the caller passed neither, both hold the
    first reading. A value the caller passes is kept."""

    @model_validator(mode="after")
    def _one_clock_reading(self) -> Self:
        if not {"created_at", "updated_at"} & self.model_fields_set:
            # Not through setattr, which would mark it passed: Record reads model_fields_set to tell a time it was
            # given from a default.
            self.__dict__["updated_at"] = self.__dict__["created_at"]
        return self
