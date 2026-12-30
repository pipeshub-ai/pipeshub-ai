"""A record names a person that a connector's delete removed after the record's writer looked the person up."""

_SEEN: dict[tuple[str, str], None] = {}      # (record, person), oldest first
_MOST = 10_000


def look_up_again(links: set[tuple[str, str]]) -> bool:
    """Whether a save that misses these people is to run again from the look-up. Once per record and person: the look-up finds
    or makes another person, so one that is missing again is missing for good, and the record is saved without the link."""
    new = links - _SEEN.keys()
    _SEEN.update(dict.fromkeys(new))
    for old in list(_SEEN)[:max(len(_SEEN) - _MOST, 0)]:
        _SEEN.pop(old, None)
    return bool(new)
