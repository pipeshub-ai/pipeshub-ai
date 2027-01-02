"""The mark of a partly parsed recipient list (``recipientsPartial``) and the count of entries that are not addresses.

A To or Cc list can name an entry that is not an address (a legacy Exchange DN, a recipient with no address, a malformed
entry). Its good addresses are kept, and the mail is marked, so a recipient the lists do not hold is read as unknown,
never as a miss. Bcc never sets the mark. The counts are logged once per sync round, with no address in them.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.connectors.sources.microsoft.common.outlook_folders import mail_core_fields
from app.models import mail_fields
from app.models.entities import MailRecord, RecordType
from app.models.mail_fields import (
    MAIL_FIELD_PROPERTIES,
    RecipientParseTally,
    address_fields,
)
from tests.support.log_capture import (
    assert_event_absent,
    assert_not_logged,
    logged_line,
)

LEGACY_DN = "/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP (FYDIBOHF23SPDLT)/CN=RECIPIENTS/CN=0A1B2C3D-JDOE"
EVENT = "mail_fields.recipients_unparsed"
# What an entry holds that a log line must never carry: its address, its DN, its display name and its domain.
SECRET_DOMAIN = "hidden-sentinel-domain.example"
SECRET_ADDRESS = f"jo.sentinel@{SECRET_DOMAIN}"
SECRET_NAME = "Josefina Sentinelova"
SECRET_DN = "/O=SENTINELORG/OU=EXCHANGE ADMINISTRATIVE GROUP (FYDIBOHF23SPDLT)/CN=RECIPIENTS/CN=SENTINELJO"
SECRETS = (SECRET_ADDRESS, SECRET_DOMAIN, "Josefina", "Sentinelova", "SENTINELORG", "SENTINELJO")


class TestTheMark:
    def test_a_dn_beside_a_good_address_keeps_the_address_and_marks_the_mail(self) -> None:
        fields = address_fields("a@x.com", [LEGACY_DN, "good@x.com"], ["c@z.com"])
        assert fields["to_addresses"] == ["good@x.com"]
        assert fields["recipients_partial"] is True

    def test_two_clean_lists_mark_it_complete(self) -> None:
        assert address_fields("a@x.com", ["b@y.com"], [])["recipients_partial"] is False

    def test_a_list_with_no_address_in_it_stays_unknown_and_marks_the_mail(self) -> None:
        fields = address_fields("a@x.com", [LEGACY_DN], [])
        assert fields["to_addresses"] is None
        assert fields["recipients_partial"] is True

    @pytest.mark.parametrize(("to", "cc"), [(None, None), (["b@y.com"], None), (None, [])])
    def test_no_mark_unless_both_lists_were_read_or_one_was_partial(self, to: list[str] | None, cc: list[str] | None) -> None:
        assert address_fields("a@x.com", to, cc)["recipients_partial"] is None

    def test_an_unread_list_beside_a_partial_one_still_marks_it(self) -> None:
        assert address_fields("a@x.com", None, [""])["recipients_partial"] is True

    def test_a_header_with_one_bad_entry_marks_it(self) -> None:
        assert address_fields("a@x.com", "John Doe, good@x.com", "")["recipients_partial"] is True

    def test_bcc_never_sets_it(self) -> None:
        def recipient(address: str) -> SimpleNamespace:
            return SimpleNamespace(email_address=SimpleNamespace(address=address))

        message = SimpleNamespace(
            from_=recipient("a@x.com"), to_recipients=[recipient("b@y.com")], cc_recipients=[],
            bcc_recipients=[recipient(LEGACY_DN), recipient("")], has_attachments=False, is_draft=False, received_date_time=None,
        )
        tally = RecipientParseTally()
        assert mail_core_fields(message, None, tally)["recipients_partial"] is False
        assert tally.counts() == {
            "mails_read": 1, "mails_partial": 0, "mails_recipients_unknown": 0,
            "entries_legacy_dn": 0, "entries_no_address": 0, "entries_malformed": 0,
        }


class TestTheStore:
    def _record(self, connector: Connectors = Connectors.OUTLOOK, **fields: object) -> MailRecord:
        return MailRecord(
            id="r1", org_id="o1", record_name="s", record_type=RecordType.MAIL, external_record_id="m1", version=0,
            origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="c1", **fields,
        )

    def test_the_mark_is_a_shared_mail_field_written_only_by_a_listed_writer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
        assert MAIL_FIELD_PROPERTIES["recipients_partial"] == "recipientsPartial"
        fields = address_fields("a@x.com", [LEGACY_DN, "good@x.com"], [])
        assert "recipientsPartial" not in self._record(Connectors.GOOGLE_MAIL, **fields).to_arango_record()
        assert self._record(**fields).to_arango_record()["recipientsPartial"] is True
        assert "recipientsPartial" not in self._record(**address_fields("a@x.com", None, None)).to_arango_record()


class TestTheCountLine:
    def _tally(self) -> RecipientParseTally:
        tally = RecipientParseTally()
        address_fields("a@x.com", [LEGACY_DN, "good@x.com", ""], ["bad@x.com ("], tally=tally)
        address_fields("a@x.com", [LEGACY_DN], [], tally=tally)
        address_fields("a@x.com", ["b@y.com"], [], tally=tally)
        address_fields("a@x.com", None, None, tally=tally)
        return tally

    def test_it_counts_mails_and_entries_by_kind(self) -> None:
        # The first mail's Cc and the second mail's To hold no address at all, so each of them has a list unknown.
        assert self._tally().counts() == {
            "mails_read": 3, "mails_partial": 2, "mails_recipients_unknown": 2,
            "entries_legacy_dn": 2, "entries_no_address": 1, "entries_malformed": 1,
        }

    def test_one_line_with_counts_only(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO)
        tally = RecipientParseTally()
        address_fields(SECRET_ADDRESS, [SECRET_DN, f"{SECRET_NAME} <{SECRET_ADDRESS}", ""], [SECRET_ADDRESS], tally=tally)
        tally.log(logging.getLogger("test.mail"), "conn-1")

        line = logged_line(caplog.records, logging.INFO, EVENT)
        assert line.connector_id == "conn-1"
        assert (line.entries_legacy_dn, line.entries_no_address, line.entries_malformed, line.mails_partial) == (1, 1, 1, 1)
        assert_not_logged(caplog.records, *SECRETS)

    def test_nothing_is_logged_when_every_entry_parsed(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO)
        tally = RecipientParseTally()
        address_fields("a@x.com", ["b@y.com"], ["c@z.com"], tally=tally)
        tally.log(logging.getLogger("test.mail"), "conn-1")
        assert_event_absent(caplog.records, EVENT)
