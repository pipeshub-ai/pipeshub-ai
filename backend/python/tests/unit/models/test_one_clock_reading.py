"""A new model's created_at and updated_at come from one clock reading; a value the caller passes is kept."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import entities, permission
from app.models.entities import Anyone, AppRole, FileRecord, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from app.utils import time_conversion


class _Ticking(datetime):
    """A clock that moves on 1 ms at every read, so two reads never share a millisecond."""

    moment = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
        _Ticking.moment += timedelta(milliseconds=1)
        return _Ticking.moment if tz is not None else _Ticking.moment.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def ticking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time_conversion, "datetime", _Ticking)


def _new() -> list[BaseModel]:
    return [
        Permission(external_id="g-1", type=PermissionType.READ, entity_type=EntityType.GROUP),
        Anyone(name="anyone"),
        AppRole(app_name=Connectors.SLACK, connector_id="c-1", source_role_id="r-1", name="member", org_id="org-1"),
        FileRecord(
            org_id="org-1", record_name="a.pdf", record_type=RecordType.FILE, external_record_id="ext-1",
            version=1, origin=OriginTypes.UPLOAD, connector_name=Connectors.KNOWLEDGE_BASE, connector_id="kb-1",
            is_file=True,
        ),
    ]


@pytest.mark.parametrize("index", range(4), ids=["Permission", "Anyone", "AppRole", "FileRecord"])
def test_a_new_model_is_created_and_updated_at_the_same_instant(index: int) -> None:
    model = _new()[index]
    assert model.created_at == model.updated_at


def test_timestamps_the_caller_passes_are_kept() -> None:
    both = Permission(type=PermissionType.READ, entity_type=EntityType.USER, created_at=5, updated_at=7)
    created = Permission(type=PermissionType.READ, entity_type=EntityType.USER, created_at=5)
    updated = Permission(type=PermissionType.READ, entity_type=EntityType.USER, updated_at=7)

    assert (both.created_at, both.updated_at) == (5, 7)
    assert created.created_at == 5 and created.updated_at > 5  # the one not passed is still now
    assert updated.updated_at == 7 and updated.created_at > 7


def test_defaulted_timestamps_stay_unset() -> None:
    # Record tells an upload time it was given from a default by model_fields_set.
    for model in _new():
        assert {"created_at", "updated_at"}.isdisjoint(model.model_fields_set)
    assert "created_at" in Permission(type=PermissionType.READ, entity_type=EntityType.USER, created_at=5).model_fields_set


def test_every_model_stamping_both_takes_one_reading() -> None:
    from app.models.stamps import StampedOnce

    stamped = [
        cls for module in (entities, permission) for cls in vars(module).values()
        if isinstance(cls, type) and issubclass(cls, BaseModel)
        and all(
            name in cls.model_fields and cls.model_fields[name].default_factory is time_conversion.get_epoch_timestamp_in_ms
            for name in ("created_at", "updated_at")
        )
    ]
    assert len(stamped) >= 13
    assert [cls.__name__ for cls in stamped if not issubclass(cls, StampedOnce)] == []
