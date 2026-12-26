"""The key grammar (``app.modules.attributes.keys``): the golden table pins every rule; changing one is a key-grammar
change and must change this table on purpose."""

from __future__ import annotations

import pytest

from app.modules.attributes import keys
from app.modules.attributes.definition import InvalidAttribute, attribute_key
from app.modules.attributes.keys import (
    InvalidKey,
    decode_part,
    encode_part,
    make_key,
    parse_key,
)

#: (scope, parts, version, pre_encoded) -> the key. One row per rule of the grammar.
GOLDEN = [
    (("jira-1", ("customfield_10016",), 1, False), "jira-1/customfield_10016"),
    (("*", ("severity",), 1, False), "*/severity"),
    (("@org", ("renewal_date",), 1, False), "@org/renewal_date"),
    (("sf-1", ("account", "industry"), 1, False), "sf-1/account:industry"),
    (("gh-1", ("PVT_kw1", "PVTF_x9"), 1, False), "gh-1/PVT_kw1:PVTF_x9"),
    (("n-1", ("ds 1", "%3AUPp"), 1, True), "n-1/ds%201:%3AUPp"),
    (("c-1", ("prop", "a/b=c~d#e%f g"), 1, False), "c-1/prop:a%2Fb%3Dc%7Ed%23e%25f%20g"),
    (("c-1", ("caf\u0065\u0301",), 1, False), "c-1/caf%C3%A9"),
    (("c-1", ("café",), 1, False), "c-1/caf%C3%A9"),
    (("c-1", ("x@v2",), 1, False), "c-1/x%40v2"),
    (("jira-1", ("customfield_10016",), 2, False), "jira-1/customfield_10016@v2"),
    (("*", ("support_desk.escalation_level",), 1, False), "*/support_desk.escalation_level"),
    (("z-1", ("Ünïcode",), 1, False), "z-1/%C3%9Cn%C3%AFcode"),
]


@pytest.mark.parametrize(("args", "expected"), GOLDEN)
def test_the_golden_keys_encode_and_read_back(args: tuple, expected: str) -> None:
    scope, parts, version, pre_encoded = args
    key = make_key(scope, *parts, version=version, pre_encoded=pre_encoded)
    assert key == expected
    parsed = parse_key(key)
    assert str(parsed) == key
    assert parsed.scope == scope and parsed.version == version


def test_a_colon_inside_a_part_never_reads_as_a_part_boundary() -> None:
    assert make_key("c", "a:b", "c") != make_key("c", "a", "b:c")
    assert parse_key(make_key("c", "a:b", "c")).parts == ("a:b", "c")
    assert parse_key(make_key("c", "a", "b:c")).parts == ("a", "b:c")


def test_a_pre_encoded_id_is_decoded_once_never_twice() -> None:
    assert make_key("n", "%3AUPp", pre_encoded=True) == make_key("n", ":UPp")
    assert make_key("n", "%3AUPp") == "n/%253AUPp"


@pytest.mark.parametrize("key", [
    "noscope", "jira 1/x", "jira-1/", "jira-1/a b", "jira-1/a%3a", "jira-1/%41", "jira-1/x@v1", "jira-1/x@v0",
    "jira-1/x@vx", "jira-1/a::b", "*/caf%C3", "jira-1/x=1",
])
def test_text_the_grammar_could_not_have_written_is_refused(key: str) -> None:
    with pytest.raises(InvalidKey):
        parse_key(key)
    assert not keys.is_well_formed(key)


def test_core_and_pack_keys_live_in_separate_namespaces() -> None:
    assert keys.core_key("severity") == "*/severity"
    assert parse_key(keys.core_key("severity")).pack is None
    assert keys.pack_key("support_desk", "severity") == "*/support_desk.severity"
    assert parse_key(keys.pack_key("support_desk", "severity")).pack == "support_desk"
    assert parse_key("jira-1/a.b").pack is None
    with pytest.raises(InvalidKey):
        keys.core_key("pack.field")
    with pytest.raises(InvalidKey):
        keys.pack_key("Bad Pack", "x")


def test_every_key_the_jira_adapter_writes_today_is_well_formed() -> None:
    for field_id in ("customfield_10016", "timetracking", "components", "issuetype"):
        assert keys.is_well_formed(f"jira-1/{field_id}")


def test_make_key_writes_no_version_parse_key_cannot_read() -> None:
    assert parse_key(make_key("c", "field", version=keys.MAX_VERSION)).version == keys.MAX_VERSION
    with pytest.raises(InvalidKey):
        make_key("c", "field", version=keys.MAX_VERSION + 1)


def test_a_part_keeps_its_plain_characters_and_encodes_every_other() -> None:
    plain = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
    for code in range(128):
        char = chr(code)
        assert encode_part(char) == (char if char in plain else f"%{code:02X}")
        assert decode_part(encode_part(char)) == char
    assert encode_part("a~é日") == "a%7E%C3%A9%E6%97%A5"
    assert encode_part("%zz%%41%c3%A9%", pre_encoded=True) == "%25zz%25A%C3%A9%25"      # a stray % stays, either case is read


def test_a_key_with_any_kind_of_space_in_it_is_refused() -> None:
    assert attribute_key("j-1", "status") == "j-1/status"
    for space in (" ", "\t", "\n", "\x1f", "\x85", "\u00a0", "\u2003", "\u3000"):
        for field_id in (f"{space}status", f"sta{space}tus", f"status{space}"):
            with pytest.raises(InvalidAttribute, match="not an attribute key"):
                attribute_key("j-1", field_id)
