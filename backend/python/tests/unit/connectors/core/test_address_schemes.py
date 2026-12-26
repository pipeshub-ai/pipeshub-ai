"""Address schemes: one per address family, registered without overlap.

Two schemes reading one address would make which record a link joins depend on
registration order. Registration refuses an overlap on any sample address, and the
property below checks generated addresses no sample lists.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.config.constants.arangodb import Connectors
from app.connectors.core.interfaces.connector.addresses import (
    AddressParts,
    AddressRegistry,
    AddressScheme,
    AddressSchemeConflict,
    LinkTarget,
    address_parts,
)
from app.connectors.core.registry.address_families import (
    ADDRESS_FAMILIES,
    FAMILY_OF,
    NO_ADDRESS_FAMILY,
    REGISTRY,
)
from app.connectors.sources.atlassian.core.addresses import (
    ConfluenceScheme,
    JiraIssueKey,
    JiraScheme,
)
from app.connectors.sources.github_teams.addresses import GitHubScheme
from app.connectors.sources.slack.addresses import SlackScheme
from app.models.entities import RecordType

# ---------------------------------------------------------------------------
# Registration (L1)
# ---------------------------------------------------------------------------


class _JiraCopy(JiraScheme):
    family = "jira-copy"
    bare_key = None


class _NoSamples(AddressScheme):
    """Reads what Jira reads but lists no sample of its own."""

    family = "quiet-jira"

    def parse(self, parts: AddressParts) -> LinkTarget | None:
        return JiraScheme().parse(parts)


class _JiraOnOneHost(JiraScheme):
    """Reads Jira's shapes, but only on the one host it owns."""

    family = "one-host"
    host_bound = True
    bare_key = None
    samples = ("https://only.example/browse/PA-1",)

    def owns_host(self, host: str) -> bool:
        return host == "only.example"


class TestRegistration:
    def test_a_second_scheme_reading_a_registered_sample_is_refused(self) -> None:
        registry = AddressRegistry()
        registry.register(JiraScheme(), ["JIRA"])
        with pytest.raises(AddressSchemeConflict, match="both read"):
            registry.register(_JiraCopy(), ["OTHER"])
        assert "jira-copy" not in registry.families
        assert "OTHER" not in registry.family_of

    def test_a_scheme_reading_a_later_schemes_sample_is_refused(self) -> None:
        registry = AddressRegistry()
        registry.register(_NoSamples(), ["OTHER"])
        with pytest.raises(AddressSchemeConflict, match="both read"):
            registry.register(JiraScheme(), ["JIRA"])

    def test_a_host_bound_scheme_may_read_what_a_host_free_one_reads_on_its_own_hosts(self) -> None:
        # Asked first on its own hosts only, so it overlaps a host-free scheme there
        # and nowhere else.
        registry = AddressRegistry()
        registry.register(JiraScheme(), ["JIRA"])
        registry.register(_JiraOnOneHost(), ["X"])
        assert registry.readers(address_parts("https://only.example/browse/PA-1")) == ["one-host"]
        assert registry.readers(address_parts("https://acme.atlassian.net/browse/PA-1")) == ["atlassian-jira"]

    def test_a_host_bound_scheme_without_a_host_test_is_refused(self) -> None:
        class _Flagged(JiraScheme):
            family = "flagged"
            host_bound = True
            bare_key = None

        registry = AddressRegistry()
        registry.register(JiraScheme(), ["JIRA"])
        with pytest.raises(AddressSchemeConflict, match="no host test"):
            registry.register(_Flagged(), ["X"])
        assert "flagged" not in registry.families

    def test_a_host_bound_scheme_with_a_sample_off_its_hosts_is_refused(self) -> None:
        class _Stray(_JiraOnOneHost):
            family = "stray"
            samples = ("https://only.example/browse/PA-1", "https://elsewhere.example/browse/PA-2")

        with pytest.raises(AddressSchemeConflict, match="does not own"):
            AddressRegistry().register(_Stray(), ["X"])

    def test_a_host_bound_scheme_is_not_asked_off_its_hosts(self) -> None:
        registry = AddressRegistry()
        registry.register(_JiraOnOneHost(), ["X"])
        parts = address_parts("https://acme.atlassian.net/browse/PA-1")
        assert registry.readers(parts) == []
        assert registry.target(parts) is None

    def test_a_family_or_a_connector_type_is_registered_once(self) -> None:
        registry = AddressRegistry()
        registry.register(SlackScheme(), ["SLACK"])
        with pytest.raises(AddressSchemeConflict, match="already registered"):
            registry.register(SlackScheme(), ["OTHER"])
        with pytest.raises(AddressSchemeConflict, match="already have"):
            registry.register(ConfluenceScheme(), ["SLACK"])

    def test_a_scheme_must_read_its_own_samples(self) -> None:
        class _Wrong(ConfluenceScheme):
            family = "wrong"
            samples = ("https://example.com/not/a/page",)

        with pytest.raises(AddressSchemeConflict, match="own sample"):
            AddressRegistry().register(_Wrong(), ["X"])

    def test_only_one_family_reads_bare_keys(self) -> None:
        class _Keys(SlackScheme):
            family = "keys"
            bare_key = JiraIssueKey()

        registry = AddressRegistry()
        registry.register(JiraScheme(), ["JIRA"])
        with pytest.raises(AddressSchemeConflict, match="bare keys"):
            registry.register(_Keys(), ["X"])


class TestFamiliesOfConnectorTypes:
    def test_every_connector_type_has_a_family_or_is_listed_without_one(self) -> None:
        every = {c.value for c in Connectors}
        assert set(FAMILY_OF) | NO_ADDRESS_FAMILY == every
        assert not set(FAMILY_OF) & NO_ADDRESS_FAMILY

    def test_families_registered_today(self) -> None:
        assert set(ADDRESS_FAMILIES) == {"slack", "atlassian-jira", "atlassian-confluence", "github"}
        assert {FAMILY_OF[t] for t in (Connectors.JIRA.value, Connectors.JIRA_DATA_CENTER_PERSONAL.value)} == {
            "atlassian-jira"
        }
        assert FAMILY_OF[Connectors.GITHUB_TEAMS.value] == "github"

    def test_the_link_holder_and_bare_key_connector_types_are_unchanged(self) -> None:
        assert REGISTRY.link_holder_connector_types() == [
            Connectors.SLACK_WORKSPACE.value, Connectors.SLACK.value,
        ]
        assert REGISTRY.bare_key_connector_types() == [
            Connectors.JIRA.value,
            Connectors.JIRA_PERSONAL.value,
            Connectors.JIRA_CLOUD_PERSONAL.value,
            Connectors.JIRA_DATA_CENTER.value,
            Connectors.JIRA_DATA_CENTER_PERSONAL.value,
        ]

    def test_every_registered_sample_is_read_by_its_own_family_only(self) -> None:
        for family, scheme in ADDRESS_FAMILIES.items():
            for sample in scheme.samples:
                assert REGISTRY.readers(address_parts(sample)) == [family], sample


class TestBareKey:
    def test_address_and_site_of_a_key(self) -> None:
        key = JiraIssueKey()
        assert key.address_at("https://acme.atlassian.net", "PA-1") == "https://acme.atlassian.net/browse/PA-1"
        assert key.site_of("https://jira.corp.example/jira/browse/OPS-9") == "https://jira.corp.example/jira"
        assert key.site_of("https://example.com/x") is None
        assert key.site_of(None) is None
        assert key.is_on_site("https://a.example/browse/K-1", "https://a.example")
        assert not key.is_on_site("https://a.example/jira/browse/K-1", "https://a.example")


# ---------------------------------------------------------------------------
# Disjointness over generated addresses (L2)
# ---------------------------------------------------------------------------

_HOSTS = st.sampled_from([
    "github.com", "api.github.com", "github.corp.example", "acme.atlassian.net",
    "jira.corp.example", "wiki.corp.example", "gitlab.com", "docs.example.com", "slack.com",
])
_WORDS = st.sampled_from([
    "acme", "api", "browse", "spaces", "pages", "pull", "issues", "wiki", "jira", "files",
    "PA-12", "OPS-9", "ENG", "123", "7", "-", "merge_requests", "archives", "Release+plan",
])
_TAILS = st.sampled_from([
    "", "/browse/PA-12", "/spaces/ENG/pages/123", "/spaces/ENG/pages/123/Title",
    "/pull/7", "/issues/7/files", "/", "/x",
])


@st.composite
def _addresses(draw: st.DrawFn) -> AddressParts:
    host = draw(_HOSTS)
    path = "/" + "/".join(draw(st.lists(_WORDS, max_size=6))) + draw(_TAILS)
    return AddressParts(f"{draw(st.sampled_from(['https', 'http']))}://{host}", path)


def _overlap(registry: AddressRegistry, parts: AddressParts) -> list[str]:
    readers = registry.readers(parts)
    return readers if len(readers) > 1 else []


class TestDisjointness:
    @settings(max_examples=200, deadline=None, derandomize=True)
    @given(_addresses())
    def test_no_address_is_read_by_two_registered_schemes(self, parts: AddressParts) -> None:
        assert _overlap(REGISTRY, parts) == []

    def test_the_property_finds_a_duplicated_scheme(self) -> None:
        # Planted past registration, which would refuse it on Jira's samples: the
        # property must find an overlap on its own, for shapes no sample lists.
        registry = AddressRegistry()
        for scheme, types in ((JiraScheme(), ["JIRA"]), (GitHubScheme(), ["GITHUB"])):
            registry.register(scheme, types)
        registry.families["quiet-jira"] = _NoSamples()

        found: list[list[str]] = []

        @settings(max_examples=200, deadline=None, derandomize=True)
        @given(_addresses())
        def probe(parts: AddressParts) -> None:
            if overlap := _overlap(registry, parts):
                found.append(overlap)

        probe()
        assert found and set(found[0]) == {"atlassian-jira", "quiet-jira"}


class TestReadingByGroup:
    def test_a_github_address_with_an_atlassian_tail_stays_github(self) -> None:
        parts = address_parts("https://github.com/acme/api/pull/7/browse/PA-1")
        scheme, target = REGISTRY.target(parts)
        assert scheme.family == "github"
        assert target.record_type is RecordType.PULL_REQUEST

    def test_a_non_github_path_on_a_github_host_is_read_by_the_host_free_schemes(self) -> None:
        parts = address_parts("https://github.corp.example/jira/browse/PA-1")
        scheme, _ = REGISTRY.target(parts)
        assert scheme.family == "atlassian-jira"
