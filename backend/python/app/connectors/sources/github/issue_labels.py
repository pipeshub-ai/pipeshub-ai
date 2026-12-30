"""GitHub issue labels as attribute catalog entries and record attribute values.

GitHub labels belong to a repository, so each repository's labels are one many-valued enum attribute: the key is the
repository's numeric id and each option is a label's numeric id, with its name shown. A renamed repository or label
changes the catalog and no record, and a filter by a label's name finds its option.

A value is the issue's own: whoever can read the issue can read its labels. The catalog, though, is shown to whoever
reads the connector, and it names the repository and its labels. So a repository's attribute is open only when the
connector says every reader of the connector may read that repository; any other one is restricted.

Organisation issue fields are not attributes yet: their definitions need a separate per-organisation call, and the API
is still in preview.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.connectors.core.attributes.kit import AttributeKit, read_definitions
from app.connectors.core.attributes.source import AttributeSource, FieldSpec
from app.connectors.sources.github.declaration import GITHUB_DECLARATION
from app.connectors.sources.github.proposed_mappings import PROPOSED_MAPPINGS
from app.modules.attributes.definition import AttributeType, Cardinality

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping

    from app.connectors.core.interfaces.connector.declaration import (
        ConnectorDeclaration,
    )

#: Part of every stored key: never change it.
KIND = "labels"
REPOSITORY_READER = "repository_reader"
LABELS_PAGE_SIZE = 100
#: An alias on every repository's attribute, so asking for "labels" finds each one.
ALIAS = "Labels"


def _option(label: object) -> tuple[str, str] | None:
    if not isinstance(label, dict) or label.get("id") in (None, ""):
        return None
    label_id = str(label["id"])
    return label_id, str(label.get("name") or "").strip() or label_id


class GitHubLabelsSource(AttributeSource):
    log_name = "github"
    record_audiences = frozenset({REPOSITORY_READER})
    proposed_mappings = PROPOSED_MAPPINGS

    def field_spec(self, raw: Mapping[str, Any]) -> FieldSpec | None:
        """``raw`` is an item of ``repository_definition``."""
        repo_id = str(raw.get("repository_id") or "")
        if not repo_id.isdigit():
            return None
        options = dict(o for o in (_option(x) for x in raw.get("labels") or ()) if o is not None)
        name = str(raw.get("full_name") or "").strip() or repo_id
        return FieldSpec(
            field_id=repo_id, label=f"Labels ({name})", type=AttributeType.ENUM,
            audiences=self.record_audiences if raw.get("shown_to_every_reader") is True else None,
            cardinality=Cardinality.MANY, aliases=(ALIAS,), enum_values=tuple(options.items()), kind=KIND,
        )

    def plain_value(self, raw: Any) -> Any:  # noqa: ANN401
        # The issue schema allows a label as a bare name string; a name is not the id the options are keyed by.
        option = _option(raw)
        return option[0] if option else None

    def field_order(self, field_id: str) -> tuple[Any, ...]:
        # By repository id: a newly created repository (a higher id) never pushes one already kept out of the fetched
        # window. One that joins the scope with a lower id (an older repository newly shared) can.
        return (int(field_id), field_id) if field_id.isdigit() else (2**63, field_id)

    def record_fields(self, record: Mapping[str, Any]) -> Mapping[str, Any]:
        """``record`` is an ``issue_record``."""
        return {str(record.get("repository_id") or ""): record.get("labels") or []}

    def declaration(self) -> ConnectorDeclaration:
        return GITHUB_DECLARATION


SOURCE = GitHubLabelsSource()


def attribute_kit_for(connector_id: str, connector_name: str) -> AttributeKit:
    return AttributeKit(SOURCE, connector_id, connector_name)


def repository_definition(repo_id: object, full_name: str, labels: Iterable[Mapping[str, Any]], *,
                          shown_to_every_reader: bool) -> dict[str, Any]:
    return {"repository_id": str(repo_id), "full_name": full_name, "labels": list(labels),
            "shown_to_every_reader": shown_to_every_reader}


def issue_record(repo_id: object, issue_payload: Mapping[str, Any]) -> dict[str, Any]:
    """An issue's labels as the issue listing returned them."""
    labels = issue_payload.get("labels")
    return {"repository_id": str(repo_id), "labels": labels if isinstance(labels, list) else []}


def labels_readable(issue_payload: Mapping[str, Any]) -> bool:
    """Whether every label on the issue carries its id. A label given only as a name cannot be stored, and storing
    the rest would read as the issue not holding it."""
    labels = issue_payload.get("labels")
    return labels is None or (isinstance(labels, list) and all(_option(x) is not None for x in labels))


class LabelsUnread(Exception):
    """A page of a repository's labels could not be read: its attribute would be saved short."""


async def read_repository_labels(list_page: Callable[[int], Awaitable[Any]]) -> list[Mapping[str, Any]]:
    """Every label of one repository, page by page with no cap, for as long as GitHub links a next page.
    ``list_page(page)`` answers a ``GitHubResponse``. A page that failed or is not a list of objects raises, since a
    short list would drop labels the repository has."""
    pages: list[object] = []
    page = 1
    while True:
        res = await list_page(page)
        if not res.success:
            raise LabelsUnread(res.status_code)
        batch = [getattr(x, "_rawData", x) for x in res.data] if isinstance(res.data, list) else res.data
        pages.append(batch)
        # GitHub's next link, not an empty or short page, says whether more follow.
        if not isinstance(batch, list) or res.has_next_page is not True:
            break
        page += 1
    return read_definitions(pages)
