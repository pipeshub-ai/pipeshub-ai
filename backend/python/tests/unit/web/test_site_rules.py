"""Site rules and the search queries built from them (``app.web.site_rules``)."""

import pytest

from app.web.site_rules import (
    EXCLUDED_PER_QUERY,
    MAX_SITE_QUERIES,
    SITES_PER_QUERY,
    SiteRule,
    excluding_query,
    normalize_path,
    site_domains,
    site_queries,
    url_parts,
)


class TestMatching:
    @pytest.mark.parametrize(("rule", "url", "covered"), [
        (SiteRule("example.com"), "https://example.com/", True),
        (SiteRule("example.com"), "https://docs.example.com/a", True),
        (SiteRule("example.com"), "https://notexample.com/", False),
        (SiteRule("example.com", subdomains_only=True), "https://example.com/", False),
        (SiteRule("example.com", subdomains_only=True), "https://www.example.com/", True),
        (SiteRule("gov", subdomains_only=True), "https://www.cdc.gov/flu", True),
        (SiteRule("example.com", path="/research"), "https://example.com/research/x", True),
        (SiteRule("example.com", path="/research"), "https://example.com/researchers", False),
        (SiteRule("example.com", path="/research"), "https://example.com/Research/../docs", False),
        (SiteRule("example.com"), "https://EXAMPLE.com.:443/", True),
    ])
    def test_matches(self, rule: SiteRule, url: str, covered: bool) -> None:
        parts = url_parts(url)
        assert parts is not None and rule.matches(*parts) is covered

    @pytest.mark.parametrize(("path", "expected"), [
        ("", ""), ("/", ""), ("/Research/", "/research"), ("/a/%2E%2E/b//c/", "/b/c"), ("/a/./b", "/a/b"),
    ])
    def test_normalize_path(self, path: str, expected: str) -> None:
        assert normalize_path(path) == expected

    def test_a_url_without_a_host_has_no_parts(self) -> None:
        assert url_parts("not a url") is None
        assert url_parts("https://") is None

    def test_an_internationalised_host_is_compared_in_its_ascii_form(self) -> None:
        assert url_parts("https://bücher.example/")[0] == "xn--bcher-kva.example"

    def test_endings(self) -> None:
        assert SiteRule("gov", subdomains_only=True).is_ending
        assert SiteRule("co.uk", subdomains_only=True).is_ending
        assert not SiteRule("bbc.co.uk").is_ending


class TestSiteQueries:
    def test_one_site(self) -> None:
        assert site_queries("flu", [SiteRule("cdc.gov")]) == ["flu site:cdc.gov"]

    def test_several_sites_are_ored(self) -> None:
        rules = [SiteRule("a.com"), SiteRule("b.com", path="/docs"), SiteRule("gov", subdomains_only=True)]
        assert site_queries("q", rules) == ["q (site:a.com OR site:b.com/docs OR site:gov)"]

    def test_many_sites_are_split_and_capped(self) -> None:
        rules = [SiteRule(f"s{i}.com") for i in range(SITES_PER_QUERY * MAX_SITE_QUERIES + 3)]
        queries = site_queries("q", rules)
        assert len(queries) == MAX_SITE_QUERIES
        assert all(q.count("site:") == SITES_PER_QUERY for q in queries)

    def test_same_site_term_is_not_repeated(self) -> None:
        assert site_queries("q", [SiteRule("a.com"), SiteRule("a.com", subdomains_only=True)]) == ["q site:a.com"]


class TestExcludingQuery:
    RULES = (SiteRule("mayo.example"), SiteRule("quora.com", subdomains_only=True),
             SiteRule("openping.in", path="/hello"), SiteRule("io", subdomains_only=True))

    def test_each_site_becomes_a_minus_site_operator(self) -> None:
        assert excluding_query("flu symptoms", self.RULES) == (
            "flu symptoms -site:mayo.example -site:quora.com -site:openping.in/hello -site:io"
        )

    def test_the_sites_a_query_names_go_first_when_there_are_too_many(self) -> None:
        rules = [SiteRule(f"site{i}.com") for i in range(20)] + [SiteRule("quora.com")]
        query = excluding_query("age of ravana quora", rules)
        assert query.startswith("age of ravana quora -site:quora.com -site:site0.com")
        assert query.count("-site:") == EXCLUDED_PER_QUERY

    def test_a_site_is_named_by_its_own_name_under_a_two_part_ending(self) -> None:
        rules = [SiteRule(f"site{i}.com") for i in range(20)] + [SiteRule("bbc.co.uk")]
        assert excluding_query("bbc weather", rules).split()[2] == "-site:bbc.co.uk"

    def test_endings_and_sections_are_not_plain_domains(self) -> None:
        assert site_domains(self.RULES) == ["mayo.example", "quora.com"]
