"""A Confluence page's or blog post's labels on its ``Webpage`` node, as the list property ``labels``.

Generation 1 of the webpages rule adds the property. The rule ships a release before any connector writes it, so a build
rolled back by one release still accepts a page that holds it. Every bound here is part of that rule's hash: changing one
is a new generation.

Absent means unknown; an empty list is the known answer "no labels", and the property is never written as null. Only
labels with the ``global`` prefix are kept (personal and team labels are not the page's own), deduplicated. A list the
source did not give in full is never stored cut: the writer leaves the property absent.
"""

from __future__ import annotations

from dataclasses import dataclass

PAGE_LABELS_PROPERTY = "labels"
# A page's labels beyond this count are not stored: the writer leaves the whole list absent.
PAGE_LABELS_STORED_MAX = 200
# Confluence refuses a label longer than 255 characters.
PAGE_LABEL_MAX_LENGTH = 255

# Whether the Confluence connector asks for and writes a page's labels, and runs their backfill. Off until the webpages
# rule with ``labels`` (generation 1) is in a release an install can roll back to.
PAGE_LABELS_WRITE = False
# The v1 content expansion that lists a page's labels.
PAGE_LABELS_EXPAND = "metadata.labels"
# The only prefix kept: ``my`` and ``team`` labels are a person's or a team's own, not the page's.
PAGE_LABEL_PREFIX = "global"


@dataclass(frozen=True)
class PageLabelsRead:
    """What a listed item says of its labels. ``asked``: the item holds the expansion, so the read was made; ``labels`` is
    None when it was made and cannot be kept whole (cut, or a label outside the bounds), which unsets the stored list."""

    asked: bool
    labels: list[str] | None


def read_page_labels(item: object) -> PageLabelsRead:
    """The labels of a v1 content item expanded with ``PAGE_LABELS_EXPAND``: ``metadata.labels`` is a page of labels
    (``results``, ``size``, ``limit``, ``_links.next``). A page that says more follow, that is full, or whose ``size`` is
    not the number of labels it lists may be cut, and a cut list is never stored."""
    metadata = item.get("metadata") if isinstance(item, dict) else None
    block = metadata.get("labels") if isinstance(metadata, dict) else None
    if block is None:
        return PageLabelsRead(asked=False, labels=None)
    results = block.get("results") if isinstance(block, dict) else None
    if not isinstance(results, list):
        return PageLabelsRead(asked=True, labels=None)
    links, limit, size = block.get("_links"), block.get("limit"), block.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size != len(results):
        # ``size`` is required on a LabelArray: a page that does not say it holds every label it lists is not whole.
        return PageLabelsRead(asked=True, labels=None)
    if (isinstance(links, dict) and links.get("next")) or (
            isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= len(results)):
        return PageLabelsRead(asked=True, labels=None)
    names: list[str] = []
    for label in results:
        if not isinstance(label, dict):
            return PageLabelsRead(asked=True, labels=None)
        if label.get("prefix") != PAGE_LABEL_PREFIX:
            continue
        name = label.get("name")
        if not isinstance(name, str) or not 1 <= len(name) <= PAGE_LABEL_MAX_LENGTH:
            return PageLabelsRead(asked=True, labels=None)
        if name not in names:
            names.append(name)
    return PageLabelsRead(asked=True, labels=names if len(names) <= PAGE_LABELS_STORED_MAX else None)
