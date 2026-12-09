"""The parsing and extraction services read settings through the edition's worker configuration service."""

from __future__ import annotations

import pytest
from dependency_injector import providers

from app import edition
from app.containers.extraction import ExtractionAppContainer
from app.containers.parsing import ParsingAppContainer
from tests.support.edition_defaults import WORKER_SETTINGS_PER_ORG

CONTAINERS = [ParsingAppContainer, ExtractionAppContainer]


@pytest.mark.parametrize("container_cls", CONTAINERS)
def test_the_config_service_is_the_hook_applied_to_the_raw_one(container_cls) -> None:
    assert container_cls.config_service.provides is edition.worker_config_service

    container = container_cls()
    raw = object()
    container.raw_config_service.override(providers.Object(raw))
    try:
        service = container.config_service()
    finally:
        container.raw_config_service.reset_override()

    expected = edition.worker_config_service(raw)
    assert type(service) is type(expected)
    if expected is raw:
        assert service is raw


def test_the_hook_wraps_the_raw_service_only_where_settings_are_per_org() -> None:
    raw = object()

    assert (edition.worker_config_service(raw) is not raw) is WORKER_SETTINGS_PER_ORG
