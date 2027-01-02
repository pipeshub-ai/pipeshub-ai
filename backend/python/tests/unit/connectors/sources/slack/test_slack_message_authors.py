"""Who wrote a Slack record's messages, as the authors its record names."""
from __future__ import annotations

from app.connectors.sources.slack.common.people import file_uploader, message_authors

EMAILS = {"U1": "ann@acme.com", "U2": "bob@acme.com"}
NAMES = {"U1": "Ann", "U2": "Bob"}


def test_each_writer_once_in_the_order_they_first_wrote() -> None:
    msgs = [{"user": "U2", "ts": "1"}, {"user": "U1", "ts": "2"}, {"user": "U2", "ts": "3"}, {"ts": "4"}]
    authors = message_authors(msgs, EMAILS, NAMES)
    assert [(a.source_id, a.email, a.display_name) for a in authors] == [
        ("U2", "bob@acme.com", "Bob"), ("U1", "ann@acme.com", "Ann"),
    ]
    assert all(a.identifiable for a in authors)


def test_apps_bots_and_slackbot_are_service_accounts() -> None:
    msgs = [
        {"user": "U9", "bot_id": "B1"}, {"user": "U8", "subtype": "bot_message"},
        {"user": "USLACKBOT"},
    ]
    assert [a.identifiable for a in message_authors(msgs, EMAILS, NAMES)] == [False] * 3


def test_a_user_id_is_opaque_so_its_first_letter_makes_no_service_account() -> None:
    (author,) = message_authors([{"user": "B2"}], EMAILS, NAMES)
    assert author.identifiable is True


def test_a_writer_missing_from_the_caches_keeps_their_id() -> None:
    (author,) = message_authors([{"user": "U7"}], EMAILS, NAMES)
    assert (author.source_id, author.email, author.display_name, author.identifiable) == ("U7", None, None, True)


def test_a_member_with_one_app_posted_and_one_typed_message_is_a_person() -> None:
    """A writer is a service account only when every message of theirs in the record was posted by an app."""
    for msgs in ([{"user": "U1", "bot_id": "B1"}, {"user": "U1"}], [{"user": "U1"}, {"user": "U1", "bot_id": "B1"}]):
        (author,) = message_authors(msgs, EMAILS, NAMES)
        assert (author.source_id, author.email, author.identifiable) == ("U1", "ann@acme.com", True)


def test_a_writer_whose_every_message_came_through_an_app_is_a_service_account() -> None:
    msgs = [{"user": "U9", "bot_id": "B1"}, {"user": "U9", "subtype": "bot_message"}]
    assert [a.identifiable for a in message_authors(msgs, EMAILS, NAMES)] == [False]


def test_a_file_uploaders_id_is_opaque_and_bot_id_marks_an_app_upload() -> None:
    assert file_uploader({"user": "B2"}, EMAILS, NAMES).is_service_account is False
    assert file_uploader({"user": "U9", "bot_id": "B1"}, EMAILS, NAMES).is_service_account is True
