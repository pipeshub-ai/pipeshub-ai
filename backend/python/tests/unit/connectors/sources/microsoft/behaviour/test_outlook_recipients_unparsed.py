"""One Outlook sync round counts the To and Cc entries that are not addresses, in one line with no address in it."""
from __future__ import annotations

import logging

import pytest

import tests.unit.connectors.sources.microsoft.behaviour.test_outlook_sync_behaviour as behaviour
from app.connectors.sources.microsoft.outlook import connector as team_module
from app.connectors.sources.microsoft.outlook_individual import (
    connector as personal_module,
)
from tests.support.log_capture import (
    assert_event_absent,
    assert_not_logged,
    logged_line,
)
from tests.unit.connectors.sources.microsoft.behaviour.ms_graph_fakes import page
from tests.unit.connectors.sources.microsoft.behaviour.test_outlook_sync_behaviour import (  # noqa: F401 - the fixtures
    ANA,
    api,
    connector,
    db,
    delta_url,
    fresh_notification_backoff,
    me_delta_url,
    message,
    serve_delta,
    serve_me_delta,
)

EVENT = "mail_fields.recipients_unparsed"
# What an entry holds that a log line must never carry: its address, its DN, its display name and its domain.
SECRET_DOMAIN = "hidden-sentinel-domain.example"
SECRET_ADDRESS = f"jo.sentinel@{SECRET_DOMAIN}"
SECRET_NAME = "Josefina Sentinelova"
SECRET_DN = "/O=SENTINELORG/OU=EXCHANGE ADMINISTRATIVE GROUP (FYDIBOHF23SPDLT)/CN=RECIPIENTS/CN=SENTINELJO"
SECRETS = (SECRET_ADDRESS, SECRET_DOMAIN, "Josefina", "Sentinelova", "SENTINELORG", "SENTINELJO")

pytestmark = pytest.mark.asyncio


def partial_message(message_id: str, subject: str, change_key: str = "ck1") -> dict:
    """A mail whose To holds a legacy DN and a malformed entry beside a good address, and whose Cc is a recipient
    with no address; each entry carries the sentinels."""
    mail = message(message_id, subject, change_key=change_key)
    mail["toRecipients"] = [
        {"emailAddress": {"address": SECRET_DN, "name": SECRET_NAME}},
        {"emailAddress": {"address": f"{SECRET_ADDRESS} (", "name": SECRET_NAME}},
        *mail["toRecipients"],
    ]
    mail["ccRecipients"] = [{"emailAddress": {"address": "", "name": SECRET_NAME}}]
    return mail


async def fail_filter_load(*_args: object, **_kwargs: object) -> None:
    raise RuntimeError("config store unavailable")


def lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == EVENT]


class TestTheTeamConnector:
    async def test_a_round_with_unparsed_entries_logs_one_count_line_and_marks_the_mail(self, connector, api, db, caplog) -> None:  # noqa: F811
        caplog.set_level(logging.INFO)
        serve_delta(api, {None: page([partial_message("m1", "Plan"), message("m2", "Notes")], delta_link=delta_url("D1"))})

        await connector.run_sync()

        line = logged_line(caplog.records, logging.INFO, EVENT)
        assert (line.mails_read, line.mails_partial, line.entries_legacy_dn, line.entries_no_address, line.entries_malformed) == (2, 1, 1, 1, 1)
        assert_not_logged(caplog.records, *SECRETS)
        assert db.records["m1"].recipients_partial is True
        assert db.records["m1"].to_addresses == ["bo@contoso.com"]

    async def test_a_round_where_every_entry_parsed_logs_nothing(self, connector, api, db, caplog) -> None:  # noqa: F811
        caplog.set_level(logging.INFO)
        serve_delta(api, {None: page([message("m1", "Plan")], delta_link=delta_url("D1"))})

        await connector.run_sync()

        assert_event_absent(caplog.records, EVENT)

    async def test_a_round_that_fails_before_reading_mail_does_not_repeat_the_last_rounds_counts(
        self, connector, api, db, caplog, monkeypatch,  # noqa: F811
    ) -> None:
        caplog.set_level(logging.INFO)
        serve_delta(api, {None: page([partial_message("m1", "Plan")], delta_link=delta_url("D1"))})
        await connector.run_sync()
        assert len(lines(caplog)) == 1

        monkeypatch.setattr(team_module, "load_connector_filters", fail_filter_load)
        with pytest.raises(RuntimeError):
            await connector.run_sync()

        assert len(lines(caplog)) == 1

    async def test_a_reindex_does_not_add_to_the_rounds_counts(self, connector, api, db) -> None:  # noqa: F811
        serve_delta(api, {None: page([message("m1", "Plan")], delta_link=delta_url("D1"))})
        await connector.run_sync()
        before = connector._recipient_tally.counts()
        api.on("GET", "/v1.0/users/u-ana/messages/m1", partial_message("m1", "Plan, edited", change_key="ck2"))

        fetched = await connector._check_and_fetch_updated_email(connector.data_entities_processor.org_id, "u-ana", ANA, db.records["m1"])

        assert fetched is not None and fetched[0].recipients_partial is True
        assert connector._recipient_tally.counts() == before


class TestThePersonalConnector:
    # Imported through the module: a class imported by name would run its tests here too.
    personal_api = behaviour.TestOutlookPersonal.personal_api
    personal = behaviour.TestOutlookPersonal.personal

    async def test_a_round_with_unparsed_entries_logs_one_count_line(self, personal, personal_api, caplog) -> None:
        caplog.set_level(logging.INFO)
        serve_me_delta(personal_api, {None: page([partial_message("m1", "Plan")], delta_link=me_delta_url("D1"))})

        await personal.run_sync()

        line = logged_line(caplog.records, logging.INFO, EVENT)
        assert (line.mails_read, line.mails_partial, line.entries_legacy_dn, line.entries_no_address, line.entries_malformed) == (1, 1, 1, 1, 1)
        assert_not_logged(caplog.records, *SECRETS)

    async def test_a_round_that_fails_before_reading_mail_does_not_repeat_the_last_rounds_counts(
        self, personal, personal_api, caplog, monkeypatch,
    ) -> None:
        caplog.set_level(logging.INFO)
        serve_me_delta(personal_api, {None: page([partial_message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        await personal.run_sync()
        assert len(lines(caplog)) == 1

        monkeypatch.setattr(personal_module, "load_connector_filters", fail_filter_load)
        with pytest.raises(RuntimeError):
            await personal.run_sync()

        assert len(lines(caplog)) == 1

    async def test_a_reindex_does_not_add_to_the_rounds_counts(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        await personal.run_sync()
        before = personal._recipient_tally.counts()
        personal_api.on("GET", "/v1.0/users/u-ana/messages/m1", partial_message("m1", "Plan, edited", change_key="ck2"))

        fetched = await personal._check_and_fetch_updated_email(personal.data_entities_processor.org_id, ANA, self.db.records["m1"])

        assert fetched is not None and fetched[0].recipients_partial is True

        assert personal._recipient_tally.counts() == before
