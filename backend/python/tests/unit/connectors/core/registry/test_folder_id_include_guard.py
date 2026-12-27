"""Every connector with the folder-ID scope declares the folder filter it reads, and says what it offers.

Until the found-outside removal looked under a moved folder kept only because it holds a chosen folder (PASS_THROUGH),
this file held every connector to Not in. That removal now walks those folders too
(``folder_id_scope.remove_found_outside``; ``registry/test_folder_id_scope.py`` pins it), so In is allowed. What stays
guarded: a ``FolderIdScoped`` connector that declares no filter under ``folder_scope_filter`` reads a filter the admin
cannot set, and the connectors that offer In are named here, so adding one is a reviewed change.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.registry.connector_builder import ConnectorBuilder
from app.connectors.core.registry.filters import FilterField, FilterOperator, FilterType
from app.connectors.core.registry.folder_id_scope import FolderIdScoped

if TYPE_CHECKING:
    import pytest


def _subclasses(cls: type) -> set[type]:
    found: set[type] = set()
    for sub in cls.__subclasses__():
        found |= {sub, *_subclasses(sub)}
    return found


def _declaring(cls: type) -> type:
    """The class whose declared filters ``cls`` uses: itself, or the connector it extends when it declares none."""
    return next((c for c in cls.__mro__ if vars(c).get("_connector_metadata") is not None), cls)


def _scoped_connectors() -> list[type]:
    """Every connector the product can construct, and every connector class in the app, that has the folder-ID scope.

    A subclass that declares no filters of its own offers its parent's, so it is counted as its parent.
    """
    registered = {
        *getattr(ConnectorFactory, "_connector_registry", {}).values(),
        *getattr(ConnectorFactory, "_beta_connector_definitions", {}).values(),
    }
    scoped = {cls for cls in registered if isinstance(cls, type) and issubclass(cls, FolderIdScoped)}
    scoped |= {
        cls for cls in _subclasses(FolderIdScoped)
        if cls.__module__.startswith("app.") and getattr(cls, "_connector_metadata", None) is not None
    }
    return sorted({_declaring(cls) for cls in scoped}, key=lambda cls: f"{cls.__module__}.{cls.__qualname__}")


def _offered(cls: type) -> set[str] | None:
    """The operators ``cls``'s folder filter offers, or None when it declares no folder filter."""
    filters: dict[str, Any] = (getattr(cls, "_connector_metadata", None) or {}).get("config", {}).get("filters", {})
    fields = [
        field for section in filters.values() if isinstance(section, dict)
        for field in section.get("schema", {}).get("fields", []) if field.get("name") == cls.folder_scope_filter
    ]
    if not fields:
        return None
    return {operator for field in fields for operator in field.get("operators", [])}


def _offering() -> dict[str, set[str] | None]:
    return {f"{cls.__module__}.{cls.__qualname__}": _offered(cls) for cls in _scoped_connectors()}


# The connectors that offer In on their folder filter. Box locates a chosen folder by reading it as its owner, Box
# Personal as the signed-in user, and SharePoint by reading it at the source; a new one must locate its scope each run
# before it offers In.
OFFER_INCLUDE = {
    "app.connectors.sources.box.connector.BoxConnector",
    "app.connectors.sources.box_personal.connector.BoxPersonalConnector",
    "app.connectors.sources.microsoft.sharepoint_online.connector.SharePointConnector",
}


def test_every_scoped_connector_declares_its_folder_filter() -> None:
    undeclared = sorted(name for name, offered in _offering().items() if offered is None)
    assert not undeclared, f"{undeclared}: FolderIdScoped, but no filter named by folder_scope_filter"


def test_the_connectors_that_offer_include_are_the_reviewed_ones() -> None:
    offering = _offering()
    include = {name for name, offered in offering.items() if offered and FilterOperator.IN in offered}
    assert include == OFFER_INCLUDE
    for name in OFFER_INCLUDE:
        assert offering[name] == {FilterOperator.IN, FilterOperator.NOT_IN}


def _probe(*fields: FilterField) -> type:
    builder = ConnectorBuilder("Folder scope guard probe").with_supported_auth_types("API_TOKEN")
    for field in fields:
        builder.configure(lambda config, field=field: config.add_filter_field(field))

    class Probe(FolderIdScoped, BaseConnector):
        pass

    return builder.build_decorator()(Probe)


def _folders(**options: object) -> FilterField:
    return FilterField(name="folder_ids", display_name="Folders", filter_type=FilterType.LIST, **options)


def test_the_guard_reads_what_a_folder_filter_offers() -> None:
    assert _offered(_probe(_folders(allowed_operators=[FilterOperator.NOT_IN]))) == {FilterOperator.NOT_IN}
    assert _offered(_probe(_folders())) == {FilterOperator.IN, FilterOperator.NOT_IN}
    assert _offered(_probe()) is None
    other = FilterField(name="file_types", display_name="Types", filter_type=FilterType.LIST)
    assert _offered(_probe(other)) is None


def test_a_connector_that_offers_include_or_no_folder_filter_is_caught_registered_or_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered = _probe(_folders())
    monkeypatch.setitem(ConnectorFactory._connector_registry, "folder-scope-guard-probe", registered)
    in_the_app = _probe()
    # Put back after the test, so the guard over the real classes never meets it.
    monkeypatch.setattr(in_the_app, "__module__", "app.connectors.sources.folder_scope_guard_probe")

    offering = _offering()

    assert offering[f"{registered.__module__}.{registered.__qualname__}"] == {FilterOperator.IN, FilterOperator.NOT_IN}
    assert offering[f"{in_the_app.__module__}.{in_the_app.__qualname__}"] is None


def test_a_subclass_counts_as_its_parent_until_it_declares_filters_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _probe(_folders(allowed_operators=[FilterOperator.NOT_IN]))

    class Extended(parent):
        pass

    monkeypatch.setitem(ConnectorFactory._connector_registry, "folder-scope-guard-probe", Extended)
    name, own = (f"{cls.__module__}.{cls.__qualname__}" for cls in (parent, Extended))

    assert _offering()[name] == {FilterOperator.NOT_IN}
    assert own not in _offering()

    Extended._connector_metadata = _probe(_folders())._connector_metadata
    assert _offering()[own] == {FilterOperator.IN, FilterOperator.NOT_IN}


def test_the_guard_walks_the_registry_the_product_reads() -> None:
    """A guard over an empty registry would pass whatever a connector offers."""
    registered = getattr(ConnectorFactory, "_connector_registry", {})
    assert len(registered) > 10 and all(isinstance(cls, type) for cls in registered.values())
