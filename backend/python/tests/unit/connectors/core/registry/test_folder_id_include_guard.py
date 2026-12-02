"""No connector offers Include (In) on its folder-ID filter yet.

Under In, a folder that moves but stays in scope, as it holds a chosen folder, can hold stored records the filter now
leaves out. Neither removal looks under such a folder yet, so those records would keep the access of the folder they
left. Until the found-outside removal walks those folders too, every connector that opts into ``FolderIdScoped``
offers only Not in on that filter. Change this test together with that fix.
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


def _scoped_connectors() -> list[type]:
    """Every connector the product can construct, and every connector class in the app, that has the folder-ID scope."""
    registered = {
        *getattr(ConnectorFactory, "_connector_registry", {}).values(),
        *getattr(ConnectorFactory, "_beta_connector_definitions", {}).values(),
    }
    scoped = {cls for cls in registered if isinstance(cls, type) and issubclass(cls, FolderIdScoped)}
    scoped |= {
        cls for cls in _subclasses(FolderIdScoped)
        if cls.__module__.startswith("app.") and getattr(cls, "_connector_metadata", None) is not None
    }
    return sorted(scoped, key=lambda cls: f"{cls.__module__}.{cls.__qualname__}")


def _why_not_exclude_only(cls: type) -> str | None:
    """Why ``cls``'s folder filter offers more than Not in, or None when it offers Not in alone."""
    filters: dict[str, Any] = (getattr(cls, "_connector_metadata", None) or {}).get("config", {}).get("filters", {})
    fields = [
        field for section in filters.values() if isinstance(section, dict)
        for field in section.get("schema", {}).get("fields", []) if field.get("name") == cls.folder_scope_filter
    ]
    if not fields:
        return f"it declares no {cls.folder_scope_filter!r} filter"
    offered = {operator for field in fields for operator in field.get("operators", [])}
    if offered != {FilterOperator.NOT_IN}:
        return f"its {cls.folder_scope_filter!r} filter offers {sorted(offered)}"
    return None


def _offending() -> dict[str, str]:
    return {f"{cls.__module__}.{cls.__qualname__}": why for cls in _scoped_connectors()
            if (why := _why_not_exclude_only(cls))}


def test_no_connector_offers_include_on_its_folder_filter() -> None:
    offending = _offending()
    assert not offending, (
        f"{offending}: offer only {FilterOperator.NOT_IN!r} (FilterField.allowed_operators). Under In, records under a "
        "folder that moved but stays in scope are not removed yet (folder_id_scope.FolderIdScoped)."
    )


def _probe(*fields: FilterField) -> type:
    builder = ConnectorBuilder("Folder scope guard probe").with_supported_auth_types("API_TOKEN")
    for field in fields:
        builder.configure(lambda config, field=field: config.add_filter_field(field))

    class Probe(FolderIdScoped, BaseConnector):
        pass

    return builder.build_decorator()(Probe)


def _folders(**options: object) -> FilterField:
    return FilterField(name="folder_ids", display_name="Folders", filter_type=FilterType.LIST, **options)


def test_the_guard_tells_include_from_exclude() -> None:
    assert _why_not_exclude_only(_probe(_folders(allowed_operators=[FilterOperator.NOT_IN]))) is None
    assert "offers ['in', 'not_in']" in _why_not_exclude_only(_probe(_folders()))
    assert "offers ['in']" in _why_not_exclude_only(_probe(_folders(allowed_operators=[FilterOperator.IN])))
    assert "declares no 'folder_ids' filter" in _why_not_exclude_only(_probe())
    other = FilterField(name="file_types", display_name="Types", filter_type=FilterType.LIST)
    assert "declares no 'folder_ids' filter" in _why_not_exclude_only(_probe(other))


def test_a_connector_that_offers_include_is_caught_registered_or_not(monkeypatch: pytest.MonkeyPatch) -> None:
    registered = _probe(_folders())
    monkeypatch.setitem(ConnectorFactory._connector_registry, "folder-scope-guard-probe", registered)
    in_the_app = _probe(_folders(allowed_operators=[FilterOperator.IN]))
    # Put back after the test, so the guard over the real classes never meets it.
    monkeypatch.setattr(in_the_app, "__module__", "app.connectors.sources.folder_scope_guard_probe")

    offending = _offending()

    assert offending[f"{registered.__module__}.{registered.__qualname__}"].endswith("offers ['in', 'not_in']")
    assert offending[f"{in_the_app.__module__}.{in_the_app.__qualname__}"].endswith("offers ['in']")


def test_the_guard_walks_the_registry_the_product_reads() -> None:
    """A guard over an empty registry would pass whatever a connector offers."""
    registered = getattr(ConnectorFactory, "_connector_registry", {})
    assert len(registered) > 10 and all(isinstance(cls, type) for cls in registered.values())
