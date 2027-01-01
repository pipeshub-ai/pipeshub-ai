"""A Confluence page's or blog post's labels on its ``Webpage`` node, as the list property ``labels``.

Generation 1 of the webpages rule adds the property. The rule ships a release before any connector writes it, so a build
rolled back by one release still accepts a page that holds it. Every bound here is part of that rule's hash: changing one
is a new generation.

Absent means unknown; an empty list is the known answer "no labels", and the property is never written as null. Only
labels with the ``global`` prefix are kept (personal and team labels are not the page's own), deduplicated. A list the
source did not give in full is never stored cut: the writer leaves the property absent.
"""

from __future__ import annotations

PAGE_LABELS_PROPERTY = "labels"
# A page's labels beyond this count are not stored: the writer leaves the whole list absent.
PAGE_LABELS_STORED_MAX = 200
# Confluence refuses a label longer than 255 characters.
PAGE_LABEL_MAX_LENGTH = 255
