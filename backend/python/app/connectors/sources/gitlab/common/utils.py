"""Shared utility helpers for the GitLab connector."""

from __future__ import annotations

import re

# The item part always closes the URL, after the group and project path, so only the
# tail is read: a group or project named ``issues`` (or a numeric subgroup) is never mistaken
# for the item.
_ITEM_SUFFIX = re.compile(r"(?:/-)?/(?:issues|work_items|merge_requests)/(\d+)/?$")


def parse_item_id_from_url(url: str) -> int:
    """Return the numeric item ID from a GitLab web URL.

    GitLab uses these URL shapes depending on version / feature flags:
      - Classic issues:  ...<project>/-/issues/<id>
      - Work items:      ...<project>/-/work_items/<id>
      - Merge requests:  ...<project>/-/merge_requests/<id>
      - Older form without the ``/-/`` separator.

    Raises ``ValueError`` if the URL does not end in one of these.
    """
    path = (url or "").split("#", 1)[0].split("?", 1)[0]
    match = _ITEM_SUFFIX.search(path)
    if match is None:
        raise ValueError(f"Cannot parse item ID from GitLab URL: {url}")
    return int(match.group(1))
