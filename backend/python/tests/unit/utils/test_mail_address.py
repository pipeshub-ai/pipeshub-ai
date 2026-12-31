"""Golden corpus for the stored form of a mail address and domain.

Every stored value, index and backfill depends on these answers. A changed expectation here is a change of
the stored form: it raises MAIL_ADDRESS_FORM_VERSION and needs a pass over every stored mail.
"""

from __future__ import annotations

import ast
import time
from pathlib import Path

import pytest

from app.utils import mail_address
from app.utils.mail_address import (
    MAIL_ADDRESS_FORM_VERSION,
    MAIL_RECIPIENTS_STORED_MAX,
    mail_address_domain,
    mail_address_entries,
    mail_addresses,
    mail_domains,
    normalise_mail_address,
    normalise_mail_domain,
    parse_address_entries,
    parse_address_header,
    split_address_header,
)

LEGACY_DN = "/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP (FYDIBOHF23SPDLT)/CN=RECIPIENTS/CN=0A1B2C3D-JDOE"

# (raw value, stored address or None)
ADDRESS_CORPUS = [
    # ß is a letter of its own under UTS-46 non-transitional; IDNA 2003 would give fass.de, another domain.
    ("x@faß.de", "x@xn--fa-hia.de"),
    ("Faß <X@FAß.DE>", "x@xn--fa-hia.de"),
    ("a@Bücher.DE", "a@xn--bcher-kva.de"),
    ("info@例え.jp", "info@xn--r8jz45g.jp"),
    # An A-label as written is kept; it is not decoded and re-encoded.
    ("a@XN--BCHER-KVA.de", "a@xn--bcher-kva.de"),
    # Plus tags and dots are part of the stored address.
    ("Joe+Invoices@Example.com", "joe+invoices@example.com"),
    ("J.Doe@gmail.com", "j.doe@gmail.com"),
    # One trailing dot is removed from the domain.
    ("ops@example.com.", "ops@example.com"),
    ("Ops <ops@Example.COM.>", "ops@example.com"),
    ("MiXeD.CaSe@ExAmPlE.CoM", "mixed.case@example.com"),
    # A non-ASCII local part: NFC, then lower-case.
    ("A\u0308nne@example.de", "änne@example.de"),
    # An all-ASCII domain is only lower-cased, never validated.
    ("svc@build_host.Internal", "svc@build_host.internal"),
    # Gmail-shaped: the raw header value.
    ('"Doe, John" <John.Doe@Example.com>', "john.doe@example.com"),
    ("=?UTF-8?B?w4lsb2TDrWU=?= <elodie@example.org>", "elodie@example.org"),
    ("alice@example.com (Alice)", "alice@example.com"),
    # A comment inside the address and folding next to "@" are allowed by the RFC; the address is what is left.
    ("a(comment)@x.com", "a@x.com"),
    ("Team: a @ x.com;", "a@x.com"),
    # Several From mailboxes: the first.
    ("a@one.example, b@two.example", "a@one.example"),
    # Graph-shaped: emailAddress.address as Graph returns it.
    ("Megan.Bowen@Contoso.OnMicrosoft.com", "megan.bowen@contoso.onmicrosoft.com"),
    # Not addresses: unknown, never a guessed domain.
    (LEGACY_DN, None),
    (LEGACY_DN.lower(), None),
    ("undisclosed-recipients:;", None),
    ("John Doe", None),
    ("<>", None),
    ("@example.com", None),
    ("a@", None),
    ("a@.", None),
    ("a@exa mple.com", None),
    # A display name that reads like the joined guess does not vouch for it.
    ('"a@example.com" <a@exa mple.com>', None),
    # An angle bracket left open is not an address, though the parser would repair it.
    ("<a@x.com", None),
    ("Ann <a@x.com", None),
    # A comment left open is not an address either.
    ("bad@example.com (", None),
    # Whitespace in an unquoted local part is not folding; inside quotes it is part of the address.
    ("a b@x.com", None),
    ('"a b"@x.com', '"a b"@x.com'),
    ("a@-bad-.dé", None),
    ("", None),
    (None, None),
]


@pytest.mark.parametrize(("raw", "expected"), ADDRESS_CORPUS)
def test_the_stored_form_of_an_address(raw, expected) -> None:
    assert normalise_mail_address(raw) == expected


# (structured entries, stored addresses): a source that gives one mailbox per entry (Graph's recipients), so no
# entry's syntax reaches its neighbours. Each entry gets the same stored form as the header path above.
ENTRY_CORPUS = [
    # An open comment, quote or angle bracket drops only its own entry.
    (["bad@example.com (", "good@example.com"], ["good@example.com"]),
    (['"bad@example.com', "good@example.com"], ["good@example.com"]),
    (["<bad@example.com", "good@example.com"], ["good@example.com"]),
    (["bad@example.com )", "good@example.com"], ["good@example.com"]),
    # An entry is one mailbox: a comma inside it is not a separator, so two addresses in one entry are none.
    (["a@x.com, b@y.com"], []),
    # The same with display names: the parser would hand back the last mailbox, b@y.com.
    (["A <a@x.com>, B <b@y.com>"], []),
    (['"Doe, John" <j@x.com>, B <b@y.com>'], []),
    (["a@x.com;b@y.com"], []),
    (['"Doe, John" <John.Doe@Example.com>'], ["john.doe@example.com"]),
    (["Ops@Bücher.de", LEGACY_DN, "ops@bücher.de", "", None, "nobody"], ["ops@xn--bcher-kva.de"]),
    ([], []),
]


@pytest.mark.parametrize(("entries", "expected"), ENTRY_CORPUS)
def test_the_stored_form_of_structured_entries(entries, expected) -> None:
    assert mail_address_entries(entries) == expected


def test_an_entry_and_a_header_holding_only_it_give_the_same_address() -> None:
    # One normal form: the entry path and the header path differ only in where entries begin and end.
    for raw, expected in ADDRESS_CORPUS:
        if raw is not None and "," not in raw and ";" not in raw:
            assert mail_address_entries([raw]) == ([expected] if expected else []), raw


@pytest.mark.parametrize(
    ("entries", "addresses", "unparsed"),
    [
        ([LEGACY_DN], [], 1),
        (["bad@example.com (", "nobody"], [], 2),
        ([""], [], 1),  # a Graph recipient with no address is a recipient all the same
        ([LEGACY_DN, "good@example.com"], ["good@example.com"], 1),
        (["undisclosed-recipients:;"], [], 0),  # a group naming no one is a list said to be empty
        (['"Undisclosed recipients":;'], [], 0),  # its name may be a quoted string
        (['"Team, night" :;'], [], 0),
        (['"open:;'], [], 1),  # a quote left open is no group name
        (["a@x.com:;"], [], 1),
        (["Team (private:;"], [], 1),  # a comment left open swallows the colon: no group at all
        (["Team (a@x.com):;"], [], 0),  # a comment in the group name is not part of it
        (['Team (x) "y:;'], [], 1),
        ([], [], 0),
    ],
)
def test_entries_that_are_not_addresses_are_counted(entries, addresses, unparsed) -> None:
    parsed = parse_address_entries(entries)
    assert (parsed.addresses, parsed.unparsed) == (addresses, unparsed)


def test_a_list_of_only_non_addresses_is_unknown_not_empty() -> None:
    assert parse_address_entries([LEGACY_DN]).known() is None
    assert parse_address_header("John Doe").known() is None
    assert parse_address_entries([]).known() == []
    assert parse_address_header("undisclosed-recipients:;").known() == []
    assert parse_address_header('"Undisclosed recipients":;').known() == []
    assert parse_address_header("Team (a@x.com):;").known() == []
    assert parse_address_header("Team (private:;").known() is None
    assert parse_address_entries([LEGACY_DN, "a@x.com"]).known() == ["a@x.com"]


def test_a_header_is_still_read_as_one_header() -> None:
    # A raw header (Gmail) has no entry boundaries but its own syntax: an open comment runs to its end.
    assert mail_addresses("bad@example.com (, good@example.com") == []


def test_structured_entries_are_deduplicated_and_cut_at_the_stored_maximum() -> None:
    entries = [f"u{i}@x.com" for i in range(MAIL_RECIPIENTS_STORED_MAX + 20)]
    found = mail_address_entries(["U0@X.com", *entries])
    assert len(found) == MAIL_RECIPIENTS_STORED_MAX
    assert found[-1] == f"u{MAIL_RECIPIENTS_STORED_MAX - 1}@x.com"
    assert len(mail_address_entries(entries, limit=None)) == MAIL_RECIPIENTS_STORED_MAX + 20


def test_the_form_version_is_one() -> None:
    assert MAIL_ADDRESS_FORM_VERSION == 1


def test_a_domain_with_sharp_s_is_not_folded_to_ss() -> None:
    assert normalise_mail_domain("faß.de") == "xn--fa-hia.de"
    assert normalise_mail_domain("faß.de") != normalise_mail_domain("fass.de")


def test_python_builtin_idna_codec_would_fold_sharp_s() -> None:
    # Why the idna package is used: the stdlib codec is IDNA 2003.
    assert "faß.de".encode("idna") == b"fass.de"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Example.COM", "example.com"),
        ("example.com.", "example.com"),
        ("Bücher.de", "xn--bcher-kva.de"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
        ("", None),
        (".", None),
        ("a@b.com", None),
        ("exa mple.com", None),
        (None, None),
    ],
)
def test_the_stored_form_of_a_domain(raw, expected) -> None:
    assert normalise_mail_domain(raw) == expected


def test_a_recipient_header_keeps_a_quoted_name_with_a_comma_as_one_address() -> None:
    assert mail_addresses('"Doe, John" <j@x.com>, b@y.com') == ["j@x.com", "b@y.com"]


def test_a_list_an_older_parser_split_inside_a_quoted_name_joins_back() -> None:
    assert mail_addresses(['"Doe', 'John" <j@x.com>', "b@y.com"]) == ["j@x.com", "b@y.com"]


def test_group_syntax_gives_only_its_members() -> None:
    assert mail_addresses("undisclosed-recipients:;") == []
    assert mail_addresses("Team: a@x.com, b@x.com;") == ["a@x.com", "b@x.com"]


def test_a_malformed_entry_drops_only_itself() -> None:
    # Parsed as one header, the malformed entry made the parser return nothing for the whole list.
    assert mail_addresses(["a@x.com", "bad@@x.com", "b@y.com"]) == ["a@x.com", "b@y.com"]
    assert mail_addresses("a@x.com, bad@@x.com, b@y.com") == ["a@x.com", "b@y.com"]


def test_another_entry_does_not_vouch_for_a_guessed_address() -> None:
    assert mail_addresses('"b@example.com" <b@exa mple.com>, c@y.com') == ["c@y.com"]
    assert mail_addresses("b@example.com (b@example.com), b@exa mple.com") == ["b@example.com"]


def test_deeply_nested_comments_drop_only_their_entry() -> None:
    # The stdlib parser recurses once per level and raises past about a thousand.
    deep = "a" + "(" * 1100 + "x" + ")" * 1100 + "@x.com"
    assert mail_addresses(["a@x.com", deep, "b@y.com"]) == ["a@x.com", "b@y.com"]
    assert normalise_mail_address("a(((c)))@x.com") == "a@x.com"


def _fastest(raw: str) -> float:
    times = []
    for _ in range(3):
        started = time.perf_counter()
        assert mail_addresses(raw) == []
        times.append(time.perf_counter() - started)
    return min(times)


@pytest.mark.parametrize(
    "make",
    [
        lambda n: "a" + '\\"' * n + "@x.com",  # escaped quotes with no closing quote
        lambda n: "a" + " " * n + "b@x.com",  # a whitespace run next to neither "@" nor "."
        lambda n: '"' + "a" * n,  # a quote left open
    ],
    ids=["escaped-quotes", "whitespace-run", "open-quote"],
)
def test_a_long_malformed_entry_is_read_in_linear_time(make) -> None:
    # The same input at four times the length is the control: one pass takes about four times as long, a quadratic
    # scan about sixteen. Timed against each other, not against a clock, so a slow worker does not fail it.
    small, large = _fastest(make(5_000)), _fastest(make(20_000))
    assert large < 8 * max(small, 1e-4)


def test_non_addresses_are_left_out_of_a_list() -> None:
    assert mail_addresses([LEGACY_DN, "Bob <bob@x.com>", "nobody"]) == ["bob@x.com"]


def test_a_list_is_deduplicated_in_order() -> None:
    assert mail_addresses("B@x.com, a@x.com, b@X.com.") == ["b@x.com", "a@x.com"]


def test_a_list_is_cut_at_the_stored_maximum() -> None:
    header = ", ".join(f"u{i}@x.com" for i in range(MAIL_RECIPIENTS_STORED_MAX + 20))
    found = mail_addresses(header)
    assert len(found) == MAIL_RECIPIENTS_STORED_MAX
    assert found[-1] == f"u{MAIL_RECIPIENTS_STORED_MAX - 1}@x.com"


def test_the_stored_maximum_is_graphs_recipient_limit() -> None:
    assert MAIL_RECIPIENTS_STORED_MAX == 500


def test_domains_of_stored_addresses() -> None:
    assert mail_address_domain("joe+tag@xn--fa-hia.de") == "xn--fa-hia.de"
    assert mail_address_domain("no-at") is None
    assert mail_address_domain(None) is None
    assert mail_domains(["a@x.com", "b@y.com", "c@x.com"]) == ["x.com", "y.com"]


@pytest.mark.parametrize(
    ("header", "entries"),
    [
        ('"Doe, John" <j@x.com>, b@y.com', ['"Doe, John" <j@x.com>', "b@y.com"]),
        ("a@x.com,,  b@y.com ,", ["a@x.com", "b@y.com"]),
        ("(Ops, night) ops@x.com, c@y.com", ["(Ops, night) ops@x.com", "c@y.com"]),
        ('"Say \\"hi\\", Bob" <bob@x.com>, c@y.com', ['"Say \\"hi\\", Bob" <bob@x.com>', "c@y.com"]),
        ("<odd,local@x.com>, c@y.com", ["<odd,local@x.com>", "c@y.com"]),
        ("", []),
        (None, []),
    ],
)
def test_a_header_splits_only_on_commas_between_entries(header, entries) -> None:
    assert split_address_header(header) == entries


def test_the_builtin_idna_codec_is_not_used() -> None:
    tree = ast.parse(Path(mail_address.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value.lower() != "idna", "use the idna package (UTS-46), not the built-in codec"


@pytest.mark.parametrize(
    ("entries", "kinds"),
    [
        ([LEGACY_DN], (1, 0, 0)),
        (["", "   "], (0, 2, 0)),  # a Graph recipient with no address
        (["bad@example.com (", "nobody", "a@x.com, b@y.com"], (0, 0, 3)),
        ([LEGACY_DN, "", "nobody", "good@example.com"], (1, 1, 1)),
        (["undisclosed-recipients:;", "good@example.com"], (0, 0, 0)),
    ],
)
def test_an_entry_that_is_not_an_address_is_counted_by_its_kind(entries, kinds) -> None:
    parsed = parse_address_entries(entries, limit=None)
    assert (parsed.legacy_dn, parsed.no_address, parsed.malformed) == kinds
    assert parsed.unparsed == sum(kinds)


def test_a_header_entry_that_is_not_an_address_is_malformed() -> None:
    parsed = parse_address_header("John Doe, good@example.com", limit=None)
    assert (parsed.legacy_dn, parsed.no_address, parsed.malformed) == (0, 0, 1)
