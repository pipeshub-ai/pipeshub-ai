"""Which endpoints may be declared local: every row of the shared fixture that Node's classifier also runs."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path

import pytest

from app.ai_mode import locality
from app.ai_mode.locality import endpoint_is_local
from app.utils import url_fetcher

FIXTURE = json.loads((Path(__file__).resolve().parents[5] / "contracts" / "ai-mode" / "locality-cases.json").read_text())


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["input"] or "<empty>")
def test_every_fixture_case(case: dict) -> None:
    assert endpoint_is_local(case["input"]) is case["local"]


def test_the_fixture_lists_are_the_ones_this_classifier_uses() -> None:
    assert sorted(str(address) for address in locality.METADATA_ADDRESSES) == sorted(FIXTURE["metadataAddresses"])
    assert sorted(locality.METADATA_LABELS) == FIXTURE["metadataLabels"]
    assert sorted(str(network) for network in locality.LOCAL_NETWORKS) == sorted(FIXTURE["localNetworks"])
    assert sorted(locality.LOCAL_NAME_SUFFIXES) == FIXTURE["localNameSuffixes"]


def test_the_metadata_lists_follow_the_fetchers_lists() -> None:
    """A metadata address or name the URL fetcher learns is refused here too, without a second list to update."""
    assert locality.METADATA_ADDRESSES == url_fetcher._CLOUD_METADATA_ADDRESSES
    for name in url_fetcher._BLOCKED_HOSTNAMES - {"localhost"}:
        assert not endpoint_is_local(f"http://{name}"), name
    assert endpoint_is_local("http://localhost")


def test_cgnat_is_local_except_its_metadata_address() -> None:
    """Negative control for the metadata exception: without it, 100.100.100.200 would read as local CGNAT."""
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    assert ipaddress.ip_address("100.100.100.200") in cgnat
    assert endpoint_is_local("http://100.100.100.199")
    assert not endpoint_is_local("http://100.100.100.200")


@pytest.mark.parametrize("address", sorted(str(a) for a in url_fetcher._CLOUD_METADATA_ADDRESSES))
def test_every_metadata_address_in_every_spelling_is_refused(address: str) -> None:
    ip = ipaddress.ip_address(address)
    spellings = [f"http://[{ip}]" if ip.version == 6 else f"http://{ip}"]
    if ip.version == 4:
        spellings += [f"http://{int(ip)}", f"http://{hex(int(ip))}", f"http://[::ffff:{ip}]"]
    for spelling in spellings:
        assert not endpoint_is_local(spelling), spelling


@pytest.mark.parametrize("address", ["fd00:ec2::254%eth0", "fd12:3456::1%eth0", "::1%lo", "::ffff:10.0.0.1%eth0"])
def test_a_zoned_address_is_never_local_even_past_the_url_text_checks(address: str) -> None:
    # The URL rules refuse a `%` in the authority first; this is the address rule a caller with a parsed address hits.
    assert locality._address_is_local(ipaddress.ip_address(address)) is False


OCTAL_LOCAL_ROWS = [case["input"] for case in FIXTURE["cases"] if case["local"] and case.get("why", "").startswith("octal")]


def test_the_octal_rows_read_as_local_are_urls_the_http_client_refuses() -> None:
    # Octal dotted addresses are read as the address they spell, which is private for these rows; the Python HTTP
    # client the model clients use refuses such a URL outright, so a model saved with one never gets a connection.
    import httpx

    assert len(OCTAL_LOCAL_ROWS) >= 6
    for row in OCTAL_LOCAL_ROWS:
        with pytest.raises(httpx.InvalidURL):
            httpx.URL(row)
