"""A small GitHub world for the label adapter's conformance case: each repository's labels, as the labels listing
returns them, and issues' labels, as the issue listing returns them.

It is messy on purpose: one label name in two repositories, a label renamed between listings, a label an issue still
holds after it was removed from the repository, a repository with no labels, a repository whose catalog entry the
connector does not show to every reader, a label item with no id and an issue of a repository not in the scope.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from app.connectors.sources.github.issue_labels import (
    issue_record,
    repository_definition,
)

if TYPE_CHECKING:
    from tests.unit.connectors.attributes.conformance import World


def _label(label_id: int | None, name: str, *, default: bool = False) -> dict[str, Any]:
    return {"id": label_id, "node_id": f"LA_{label_id}", "name": name, "color": "ededed", "default": default,
            "description": None, "url": f"https://api.github.com/repos/o/r/labels/{name}"}


#: Not shown to every reader of the connector, so its attribute fails closed.
HIDDEN_REPO = "905"

REPOSITORIES = [
    repository_definition(901, "acme/api", [_label(11, "bug", default=True), _label(12, "needs triage"),
                                            _label(13, "P1")], shown_to_every_reader=True),
    repository_definition(902, "acme/web", [_label(21, "bug", default=True), _label(22, "Bug")],
                          shown_to_every_reader=True),
    repository_definition(903, "acme/empty", [], shown_to_every_reader=True),
    repository_definition(HIDDEN_REPO, "acme/secret", [_label(51, "embargo")], shown_to_every_reader=False),
    # Neither a repository id nor a label id: not an attribute, not an option.
    {"repository_id": None, "full_name": "acme/broken", "labels": [_label(61, "x")], "shown_to_every_reader": True},
    repository_definition(904, "acme/tools", [_label(None, "no id"), _label(41, "chore")], shown_to_every_reader=True),
]

ATTRIBUTE_IDS = frozenset({"901", "902", "903", "904", HIDDEN_REPO})
HIDDEN = {"repository_reader": frozenset({HIDDEN_REPO})}

ISSUES = [
    issue_record(901, {"labels": [_label(11, "bug"), _label(13, "P1")]}),
    issue_record(902, {"labels": [_label(22, "Bug")]}),
    # Removed from the repository after it was put on the issue: the issue still holds it.
    issue_record(901, {"labels": [_label(19, "wontfix")]}),
    issue_record(HIDDEN_REPO, {"labels": [_label(51, "embargo")]}),
    issue_record(HIDDEN_REPO, {"labels": [_label(51, "embargo")]}),
    issue_record(903, {"labels": []}),
    issue_record(904, {"labels": None}),
    issue_record(999, {"labels": [_label(91, "elsewhere")]}),
]


def renamed(definitions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for raw in definitions:
        d = copy.deepcopy(raw)
        d["full_name"] = f"{d['full_name']}-renamed"
        for label in d["labels"]:
            label["name"] = f"{label['name']} (renamed)"
        out.append(d)
    return out


def twin(world: World, field_ids: frozenset[str]) -> World:
    definitions, records = copy.deepcopy(world)
    for d in definitions:
        if str(d.get("repository_id")) in field_ids:
            d["full_name"] = f"twin/{d['repository_id']}"
            d["labels"] = [{**x, "id": (x["id"] or 0) + 10_000, "name": f"Twin {x['name']}"} for x in d["labels"]]
    seen: set[str] = set()
    for record in records:
        rid = record["repository_id"]
        if rid not in field_ids:
            continue
        if rid not in seen:
            seen.add(rid)
            record["labels"] = []
        else:
            record["labels"] = [{**x, "id": x["id"] + 10_000} for x in record["labels"]] or [{"id": 77_777}]
    return definitions, records
