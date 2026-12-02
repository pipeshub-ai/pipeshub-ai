"""Sites as search engines and access gates name them: a rule for a domain, its subdomains, a domain
ending or a section of a site, the ``site:`` / ``-site:`` queries that restrict a search to such sites or
away from them, and the scope a gate gives searches (``SearchScope``). Nothing here decides access: an
access gate (``app.web.ports.WebAccessGate``) does, and may use these to say which sites it prefers or
leaves out."""

import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

# Endings shared by many unrelated sites: "co.uk" names no single site, any more than "com" does.
MULTI_LABEL_SUFFIXES = frozenset({
    "ac.uk", "co.uk", "gov.uk", "ltd.uk", "me.uk", "net.uk", "nhs.uk", "org.uk", "plc.uk", "police.uk", "sch.uk",
    "com.au", "edu.au", "gov.au", "net.au", "org.au", "asn.au", "id.au",
    "co.nz", "govt.nz", "net.nz", "org.nz", "ac.nz",
    "co.in", "net.in", "org.in", "gov.in", "ac.in", "edu.in", "nic.in", "res.in", "firm.in", "gen.in", "ind.in",
    "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp", "ad.jp", "ed.jp", "gr.jp", "lg.jp",
    "co.kr", "ne.kr", "or.kr", "go.kr", "ac.kr", "re.kr",
    "com.br", "net.br", "org.br", "gov.br", "edu.br",
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "com.mx", "org.mx", "gob.mx", "edu.mx",
    "co.za", "org.za", "gov.za", "ac.za",
    "com.sg", "edu.sg", "gov.sg", "org.sg", "net.sg",
    "com.hk", "org.hk", "gov.hk", "edu.hk", "net.hk",
    "com.tw", "org.tw", "gov.tw", "edu.tw", "net.tw",
    "com.ar", "com.tr", "gov.tr", "edu.tr", "com.my", "gov.my", "com.ph", "gov.ph", "com.pk", "gov.pk",
    "com.sa", "gov.sa", "com.eg", "gov.eg", "co.il", "gov.il", "ac.il", "co.id", "go.id", "ac.id",
    "com.vn", "gov.vn", "com.ng", "gov.ng", "co.ke", "go.ke", "com.ua", "gov.ua", "com.pl", "gov.pl",
    "co.th", "go.th", "ac.th", "or.th", "com.co", "gov.co", "com.pe", "gob.pe", "com.ve", "gob.ve",
})


def ascii_host(host: str) -> str | None:
    """``host`` with each internationalised label in its ``xn--`` form, so a lookalike spelled with
    another alphabet's letters is a different host, never a match for the real one; None when a label
    cannot be encoded."""
    labels = host.split(".")
    try:
        return ".".join(label.encode("idna").decode("ascii") if not label.isascii() else label for label in labels)
    except UnicodeError:
        return None


def normalize_path(path: str) -> str:
    """``path`` as rules compare it: decoded, lowercase, ``.``/``..`` and repeated slashes resolved,
    without a trailing slash; ``""`` for the site's root. ``/Research/%2E%2E/Docs//`` is ``/docs``."""
    decoded = unquote(path or "").lower()
    if not decoded.strip("/"):
        return ""
    resolved = posixpath.normpath("/" + decoded.lstrip("/"))
    resolved = re.sub(r"/{2,}", "/", resolved)
    return "" if resolved in ("/", ".") else resolved.rstrip("/")


@dataclass(frozen=True)
class SiteRule:
    host: str  # ASCII, lowercase, no "www.", no trailing dot
    subdomains_only: bool = False  # "*.example.com": not example.com itself
    path: str = ""  # "/research": that section and everything under it

    @property
    def entry(self) -> str:
        """The rule as written: ``*.`` for subdomains only, then the host and any section."""
        return f"{'*.' if self.subdomains_only else ''}{self.host}{self.path}"

    @property
    def is_ending(self) -> bool:
        """A domain ending such as ``*.gov``, which names no single site."""
        return "." not in self.host or self.host in MULTI_LABEL_SUFFIXES

    def matches(self, host: str, path: str) -> bool:
        """Whether a page at ``host`` (normalised by ``url_parts``) and ``path`` (normalised) is covered."""
        if self.subdomains_only:
            host_ok = host.endswith("." + self.host)
        else:
            host_ok = host == self.host or host.endswith("." + self.host)
        if not host_ok:
            return False
        return not self.path or path == self.path or path.startswith(self.path + "/")

    @property
    def site_term(self) -> str:
        """The rule as a ``site:`` operand: a search engine cannot express "subdomains only", so a
        wildcard rule searches the whole domain and the gate drops the extra pages."""
        return f"{self.host}{self.path}"


def url_parts(url: str) -> tuple[str, str] | None:
    """``(host, path)`` of ``url`` as rules compare them, or None when it has no usable host."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return None
    if not host or (host := ascii_host(host)) is None:
        return None
    return host, normalize_path(parts.path)


@dataclass(frozen=True)
class SearchScope:
    """How an access gate shapes a search. ``within``: sites searched as well as the wider web and
    ranked first, or alone when ``only``. ``excluded``: sites search providers are asked to leave out.
    Both are hints to the providers: the gate still checks every result. Empty: a plain search."""

    within: tuple[SiteRule, ...] = ()
    only: bool = False
    excluded: tuple[SiteRule, ...] = ()


# OR'd site: terms past this make engines drop the restriction or the query: Google limits a query to
# about 32 words, and every site: term is one.
SITES_PER_QUERY = 8
MAX_SITE_QUERIES = 3


def site_queries(query: str, rules: Sequence[SiteRule]) -> list[str]:
    """``query`` restricted to ``rules`` with ``site:`` operators, at most ``SITES_PER_QUERY`` sites a
    query and ``MAX_SITE_QUERIES`` queries; sites past that are found only by the general search."""
    terms = list(dict.fromkeys(rule.site_term for rule in rules))
    chunks = [terms[i:i + SITES_PER_QUERY] for i in range(0, len(terms), SITES_PER_QUERY)][:MAX_SITE_QUERIES]
    queries = []
    for chunk in chunks:
        sites = " OR ".join(f"site:{term}" for term in chunk)
        queries.append(f"{query} ({sites})" if len(chunk) > 1 else f"{query} {sites}")
    return queries


# Sites one query leaves out with ``-site:`` operators, for engines without an exclude-domains option:
# each is a word of the engine's limit (about 32 for Google), and the question needs the rest.
EXCLUDED_PER_QUERY = 8


def _named_in(query: str, rule: SiteRule) -> bool:
    """Whether ``query`` names ``rule``'s site ("example" for example.com): the excluded site a search is
    most likely to bring back."""
    if rule.is_ending:
        return False
    text = query.lower()
    labels = rule.host.split(".")
    # The site's own name: the label before its ending, "bbc" for bbc.co.uk as for bbc.com.
    ending = 2 if ".".join(labels[-2:]) in MULTI_LABEL_SUFFIXES and len(labels) > 2 else 1
    return rule.host in text or labels[-1 - ending] in re.findall(r"[a-z0-9-]+", text)


def exclusion_rules(query: str, rules: Sequence[SiteRule], limit: int) -> list[SiteRule]:
    """Up to ``limit`` of ``rules`` to ask a search provider to leave out, those ``query`` names first.
    The provider only gets a hint: the access gate still checks every result it returns."""
    named = [rule for rule in rules if _named_in(query, rule)]
    return list(dict.fromkeys([*named, *rules]))[:limit]


def site_domains(rules: Sequence[SiteRule]) -> list[str]:
    """The sites ``rules`` cover as plain domains, for a provider's include or exclude list: a section
    rule and a domain ending name no single domain and are left out. A subdomains-only rule is sent as
    its domain, which a provider cannot narrow further."""
    return list(dict.fromkeys(rule.host for rule in rules if not rule.path and not rule.is_ending))


def excluding_query(query: str, rules: Sequence[SiteRule]) -> str:
    """``query`` with a ``-site:`` operator for each of the excluded ``rules`` most likely to answer it."""
    terms = list(dict.fromkeys(rule.site_term for rule in exclusion_rules(query, rules, EXCLUDED_PER_QUERY)))
    return " ".join([query, *(f"-site:{term}" for term in terms)])
