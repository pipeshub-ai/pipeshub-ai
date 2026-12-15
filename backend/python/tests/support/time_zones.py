"""Hostile and non-zone inputs for a client- or tool-supplied IANA time zone, shared by the time zone tests."""

import pytest

BAD_ZONE_NAMES = [
    "../../etc/passwd",
    "Not/AZone",
    "UTC\x00",
    "A" * 5000,
    "America",  # a directory, not a zone
    ".",
    "/etc/passwd",
    "IST",
]
NON_STRING_ZONES = [5, 1.5, ["UTC"], {"a": 1}, True]

bad_zone_name = pytest.mark.parametrize("bad", BAD_ZONE_NAMES, ids=lambda v: repr(v)[:30])
