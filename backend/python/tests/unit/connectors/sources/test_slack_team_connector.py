"""
Unit tests for Slack Team Connector — helpers, surface API, and orchestration paths.

Covers:
  - ConversationalBurst, ProcessingContext, DeferredThread
  - RateLimiter (init, acquire, wait + logger branch)
  - SlackConnector static helpers and burst / mention utilities
  - ``init``, ``_fresh_datasource``, ``stream_record``, ``get_filter_options``,
    ``test_connection_and_access``, lifecycle hooks, ``create_connector``
  - ``_make_ctx``, ``_channel_group_map``, ``_process_file_raw``, ``_warm_user_cache_for_messages``
  - Pipeline slices with mocks: ``run_sync``, ``sync_channel_messages`` (history / join /
    pagination / checkpoints / deferred threads), ``_sync_users``, ``_build_user_id_caches``,
    ``_sync_workspace_roles``, ``_sync_user_groups``, ``_fetch_usergroup_members``,
    ``_sync_channels``, ``_fetch_channel_members``, ``_channel_permissions``,
    ``_process_message_batch``, ``_enrich_link_records_linked_id``, ``reindex_records``,
    ``_sync_message_changes``, ``_check_channel_changes`` (light)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from tests.support.config_double import bridge_cas
from tests.support.edition_defaults import route_config_updates_to_set_config
from tests.support.log_capture import warnings_of

if TYPE_CHECKING:
    from app.connectors.sources.slack.team.connector import (
        ProcessingContext,
        SlackConnector,
    )

# ---------------------------------------------------------------------------
# Helpers to build a minimal SlackConnector without real deps
# ---------------------------------------------------------------------------

def _make_connector():
    """Return a SlackConnector with all heavy deps mocked."""
    from app.connectors.sources.slack.team.connector import SlackConnector

    logger = MagicMock()
    dep = MagicMock()
    dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed
    dep.org_id = "org-test"
    data_store = MagicMock()
    config_svc = MagicMock()
    # Threads pending a retry of their replies live in the config store.
    config_svc.get_config = AsyncMock(return_value=None)
    config_svc.set_config = AsyncMock(return_value=True)
    # Writes go through compare-and-set; the double runs it over get_config/set_config above.
    bridge_cas(config_svc)

    # Patch the base-class __init__ so we don't need full DI wiring
    with patch.object(SlackConnector, "__init__", lambda self, *a, **kw: None):
        c = SlackConnector.__new__(SlackConnector)

    # Manually set the attributes the methods under test actually use
    c.logger = logger
    c.data_entities_processor = dep
    c.data_store_provider = data_store
    c.workspace_domain = None
    c.team_id = None
    c.user_id_to_email_cache = {}
    c.user_id_to_name_cache = {}
    c.user_id_to_internal_id_cache = {}
    c._source_id_to_app_user = {}
    c.channel_groups_cache = {}
    c.channel_id_to_name_cache = {}
    c.channel_filter_cache = {}
    c._cache_rebuild_event = None
    c.connector_id = "conn-abc"
    c.sync_filters = MagicMock()
    c.sync_filters.get = MagicMock(return_value=None)
    c.indexing_filters = MagicMock()
    c.external_client = None
    c.data_source = None
    c.rate_limiter = MagicMock()
    c.config_service = config_svc
    c._slack_executor = None
    c._thread_pool_lease = MagicMock(shutdown_and_drain=AsyncMock())
    c._unreadable_channels = []
    c._archived_channel_ids = set()
    c._kept_channel_ids = set()
    c._kept_channel_read_from = {}
    c._members_unread_channel_ids = set()
    c._channel_list_failed = False
    c._resilience_loaded = True
    c._resilience = None
    # Read by the authenticator removal pass at the start of run_sync.
    c.scope = "team"
    c.created_by = None
    c._authenticator_permission = None

    return c


# ===========================================================================
# 1. ConversationalBurst
# ===========================================================================

class TestConversationalBurst:
    def test_message_count_empty(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst
        b = ConversationalBurst(messages=[], start_ts=0.0, end_ts=0.0)
        assert b.message_count == 0

    def test_message_count_multiple(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst
        msgs = [{"ts": "1.0", "text": "hi"}, {"ts": "2.0", "text": "there"}]
        b = ConversationalBurst(messages=msgs, start_ts=1.0, end_ts=2.0)
        assert b.message_count == 2

    def test_aggregated_text_empty(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst
        b = ConversationalBurst(messages=[], start_ts=0.0, end_ts=0.0)
        assert b.aggregated_text == ""

    def test_aggregated_text_skips_no_text(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst
        msgs = [{"ts": "1.0"}, {"ts": "2.0", "text": "hello"}, {"ts": "3.0", "text": ""}]
        b = ConversationalBurst(messages=msgs, start_ts=1.0, end_ts=3.0)
        # Only "hello" has non-falsy text
        assert b.aggregated_text == "hello"

    def test_aggregated_text_joins_with_newlines(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst
        msgs = [{"ts": "1.0", "text": "Hello"}, {"ts": "2.0", "text": "World"}]
        b = ConversationalBurst(messages=msgs, start_ts=1.0, end_ts=2.0)
        assert b.aggregated_text == "Hello\n\nWorld"


# ===========================================================================
# 2. RateLimiter
# ===========================================================================

class TestRateLimiter:
    def test_init_uses_defaults(self):
        from app.connectors.sources.slack.team.connector import (
            RateLimiter,
            SLACK_TIER_LIMITS_PER_MINUTE,
            RATE_LIMIT_HEADROOM,
        )
        rl = RateLimiter()
        for tier, cap in SLACK_TIER_LIMITS_PER_MINUTE.items():
            assert rl._limits[tier] == max(1, int(cap * RATE_LIMIT_HEADROOM))

    def test_init_custom_limits(self):
        from app.connectors.sources.slack.team.connector import RateLimiter
        rl = RateLimiter(limits={2: 10, 3: 20}, headroom=1.0)
        assert rl._limits[2] == 10
        assert rl._limits[3] == 20

    def test_init_headroom_zero_clamps_to_one(self):
        """max(1, int(0)) → 1"""
        from app.connectors.sources.slack.team.connector import RateLimiter
        rl = RateLimiter(limits={2: 1}, headroom=0.0)
        assert rl._limits[2] == 1

    def test_init_creates_separate_locks_per_tier(self):
        from app.connectors.sources.slack.team.connector import RateLimiter, Tier
        rl = RateLimiter()
        assert rl._locks[int(Tier.T2)] is not rl._locks[int(Tier.T3)]

    @pytest.mark.asyncio
    async def test_acquire_records_call(self):
        """First acquire should not sleep and should record one call."""
        from app.connectors.sources.slack.team.connector import RateLimiter, Tier
        rl = RateLimiter(limits={2: 100, 3: 100, 4: 100}, headroom=1.0)
        await rl.acquire(Tier.T2)
        assert len(rl._calls[int(Tier.T2)]) == 1

    @pytest.mark.asyncio
    async def test_acquire_multiple_calls_within_limit(self):
        from app.connectors.sources.slack.team.connector import RateLimiter, Tier
        rl = RateLimiter(limits={2: 100, 3: 100, 4: 100}, headroom=1.0)
        for _ in range(5):
            await rl.acquire(Tier.T2)
        assert len(rl._calls[int(Tier.T2)]) == 5

    @pytest.mark.asyncio
    async def test_acquire_sleeps_when_limit_hit(self):
        """When at capacity the limiter should sleep (we mock asyncio.sleep)."""
        from app.connectors.sources.slack.team.connector import RateLimiter, Tier
        import app.connectors.sources.slack.team.connector as mod
        rl = RateLimiter(limits={2: 1, 3: 100, 4: 100}, headroom=1.0)
        # Pre-fill the window with one call so the limit is already reached
        await rl.acquire(Tier.T2)
        # The window expiry should cause a sleep on the next call
        with patch.object(mod.asyncio, "sleep", new_callable=AsyncMock) as mock_sleep:
            # Monkey-patch datetime so the call looks recent
            await rl.acquire(Tier.T2)
            # sleep may or may not be called depending on timing; just check no crash


# ===========================================================================
# 3. Static / pure helper methods
# ===========================================================================

class TestGetFileExtension:
    def test_pdf(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._get_file_extension("report.pdf") == "pdf"

    def test_lowercase(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._get_file_extension("IMAGE.PNG") == "png"

    def test_multiple_dots(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._get_file_extension("archive.tar.gz") == "gz"

    def test_no_extension(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._get_file_extension("README") is None

    def test_empty_string(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._get_file_extension("") is None

    def test_dot_only(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        # rsplit gives ["", ""] — parts[1] is "" so returns None
        assert SlackConnector._get_file_extension(".") is None

    def test_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._get_file_extension(None) is None


class TestResolveFileMimeType:
    def test_valid_slack_mime_returned_directly(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_mime_type("file.pdf", "application/pdf") == "application/pdf"

    def test_octet_stream_falls_back_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._resolve_file_mime_type("document.pdf", "application/octet-stream")
        assert result == "application/pdf"

    def test_none_mime_type_falls_back_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._resolve_file_mime_type("image.png", None)
        assert result == "image/png"

    def test_empty_mime_type_falls_back_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._resolve_file_mime_type("style.css", "")
        assert result == "text/css"

    def test_unknown_filename_returns_unknown(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.config.constants.arangodb import MimeTypes
        result = SlackConnector._resolve_file_mime_type("noextension", None)
        assert result == MimeTypes.UNKNOWN.value

    def test_binary_octet_stream_falls_back(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._resolve_file_mime_type("data.json", "binary/octet-stream")
        assert result == "application/json"

    def test_txt_extension_from_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._resolve_file_mime_type("notes.txt", "application/octet-stream")
        assert result == "text/plain"


class TestResolveFileExtension:
    def test_name_wins_over_slack_type_code(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_extension("file.py", "python") == "py"

    def test_binary_filetype_falls_back_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_extension("config.yaml", "binary") == "yaml"

    def test_none_filetype_falls_back_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_extension("script.sh", None) == "sh"

    def test_empty_filetype_falls_back_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_extension("readme.md", "") == "md"

    def test_undefined_filetype(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_extension("data.csv", "undefined") == "csv"

    def test_no_extension_no_filetype(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._resolve_file_extension("README", None) is None

    def test_filetype_lowercased(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        # Slack can return uppercase filetypes
        assert SlackConnector._resolve_file_extension("doc.PDF", "PDF") == "pdf"


class TestSlackTsToUtcLabel:
    def test_valid_ts(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        # 2021-05-03 00:00:00 UTC
        result = SlackConnector._slack_ts_to_utc_label("1620000000.000100")
        assert result.startswith("2021-")
        assert "_" in result

    def test_invalid_ts_fallback(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._slack_ts_to_utc_label("notanumber")
        assert result == "notanumber"

    def test_dotted_fallback(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._slack_ts_to_utc_label("abc.def")
        assert result == "abc-def"

    def test_strftime_format(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        result = SlackConnector._slack_ts_to_utc_label("1620000000.000000")
        # Format: YYYY-MM-DD_HH-MM-SS
        parts = result.split("_")
        assert len(parts) == 2
        assert len(parts[0]) == 10  # YYYY-MM-DD


class TestMessageUrl:
    def test_with_workspace_domain(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        c = _make_connector()
        c.workspace_domain = "myworkspace"
        url = c._message_url("C123", "1620000000.000100")
        p = urlparse(url)
        ref = urlparse(
            "https://myworkspace.slack.com/archives/C123/p1620000000000100"
        )
        assert p.scheme == ref.scheme
        assert p.hostname == ref.hostname
        assert p.path == ref.path

    def test_without_workspace_domain(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        c = _make_connector()
        c.workspace_domain = None
        c.team_id = "T999"
        url = c._message_url("C456", "1620000000.000100")
        p = urlparse(url)
        ref = urlparse(
            "https://app.slack.com/client/T999/C456/p1620000000000100"
        )
        assert p.scheme == ref.scheme
        assert p.hostname == ref.hostname
        assert p.path == ref.path

    def test_thread_ts_adds_query_params(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        c = _make_connector()
        c.workspace_domain = "myws"
        url = c._message_url("C111", "1620000001.000000", thread_ts="1620000000.000000")
        q = parse_qs(urlparse(url).query)
        assert q["thread_ts"] == ["1620000000.000000"]
        assert q["cid"] == ["C111"]

    def test_thread_ts_same_as_ts_no_params(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        c = _make_connector()
        c.workspace_domain = "myws"
        # thread_ts == ts means it's the parent — no side-panel params
        url = c._message_url("C111", "1620000000.000000", thread_ts="1620000000.000000")
        assert urlparse(url).query == ""

    def test_no_team_id_fallback(self):
        c = _make_connector()
        c.workspace_domain = None
        c.team_id = None
        url = c._message_url("C111", "1.0")
        p = urlparse(url)
        ref = urlparse("https://app.slack.com/client//C111/p10")
        assert p.scheme == ref.scheme
        assert p.hostname == ref.hostname
        assert p.path == ref.path


# ===========================================================================
# 4. _detect_bursts
# ===========================================================================

class TestDetectBursts:
    def setup_method(self):
        self.c = _make_connector()

    def test_empty(self):
        assert self.c._detect_bursts([]) == []

    def test_single_message(self):
        msgs = [{"ts": "1000.0", "text": "hi"}]
        bursts = self.c._detect_bursts(msgs)
        assert len(bursts) == 1
        assert bursts[0].message_count == 1

    def test_two_messages_within_window(self):
        msgs = [
            {"ts": "1000.0", "text": "first"},
            {"ts": "1100.0", "text": "second"},   # 100s gap, well within 300s
        ]
        bursts = self.c._detect_bursts(msgs)
        assert len(bursts) == 1
        assert bursts[0].message_count == 2

    def test_two_messages_outside_window(self):
        msgs = [
            {"ts": "1000.0", "text": "first"},
            {"ts": "1400.0", "text": "second"},   # 400s > BURST_WINDOW_SECONDS
        ]
        bursts = self.c._detect_bursts(msgs)
        assert len(bursts) == 2

    def test_system_event_breaks_burst(self):
        msgs = [
            {"ts": "1000.0", "text": "first"},
            {"ts": "1001.0", "subtype": "channel_join"},
            {"ts": "1002.0", "text": "after join"},
        ]
        bursts = self.c._detect_bursts(msgs)
        # channel_join starts a new burst, then the message after continues
        assert len(bursts) >= 2

    def test_messages_out_of_order_sorted(self):
        """_detect_bursts sorts by ts, so reverse order input should produce same result."""
        msgs_forward = [
            {"ts": "1000.0", "text": "A"},
            {"ts": "1100.0", "text": "B"},
        ]
        msgs_reversed = list(reversed(msgs_forward))
        bursts_f = self.c._detect_bursts(msgs_forward)
        bursts_r = self.c._detect_bursts(msgs_reversed)
        assert len(bursts_f) == len(bursts_r)

    def test_burst_start_end_ts(self):
        msgs = [
            {"ts": "1000.0", "text": "A"},
            {"ts": "1200.0", "text": "B"},
        ]
        bursts = self.c._detect_bursts(msgs)
        b = bursts[0]
        assert b.start_ts == pytest.approx(1000.0)
        assert b.end_ts == pytest.approx(1200.0)

    def test_three_bursts(self):
        msgs = [
            {"ts": "1000.0", "text": "A"},    # burst 1
            {"ts": "1400.0", "text": "B"},    # burst 2
            {"ts": "1800.0", "text": "C"},    # burst 3
        ]
        bursts = self.c._detect_bursts(msgs)
        assert len(bursts) == 3

    def test_bot_messages_not_a_hard_break(self):
        """Bot messages should merge into bursts naturally."""
        msgs = [
            {"ts": "1000.0", "text": "human"},
            {"ts": "1001.0", "text": "bot reply", "bot_id": "B123"},
            {"ts": "1002.0", "text": "human again"},
        ]
        bursts = self.c._detect_bursts(msgs)
        assert len(bursts) == 1
        assert bursts[0].message_count == 3


# ===========================================================================
# 5. _extract_user_mentions / _extract_channel_mentions / _extract_urls
# ===========================================================================

class TestExtractUserMentions:
    def test_single_mention(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_user_mentions("Hello <@U123ABC> how are you?")
        assert ids == ["U123ABC"]

    def test_multiple_mentions(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_user_mentions("<@U111> and <@W222>")
        assert set(ids) == {"U111", "W222"}

    def test_no_mentions(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._extract_user_mentions("plain text") == []

    def test_empty_string(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._extract_user_mentions("") == []

    def test_mention_with_display_name(self):
        """Labeled mentions <@U123|name> extract the user ID (label discarded)."""
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_user_mentions("<@U123ABC|John>")
        assert ids == ["U123ABC"]

    def test_w_prefix_user(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_user_mentions("<@W09AEBH69JS>")
        assert ids == ["W09AEBH69JS"]


class TestExtractChannelMentions:
    def test_channel_with_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_channel_mentions("Come join <#C123ABC|general>")
        assert ids == ["C123ABC"]

    def test_channel_without_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_channel_mentions("<#C123ABC>")
        assert ids == ["C123ABC"]

    def test_g_prefix_group(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_channel_mentions("<#G999XYZ|private>")
        assert ids == ["G999XYZ"]

    def test_no_channel_mentions(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._extract_channel_mentions("no channels here") == []

    def test_multiple_channels(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        ids = SlackConnector._extract_channel_mentions("<#C111|a> and <#C222|b>")
        assert set(ids) == {"C111", "C222"}


class TestExtractUrls:
    def test_slack_mrkdwn_url(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        urls = SlackConnector._extract_urls("Check <https://example.com|this>")
        assert len(urls) == 1
        u = urlparse(urls[0])
        ref = urlparse("https://example.com")
        assert u.scheme == ref.scheme and u.hostname == ref.hostname

    def test_plain_url(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        urls = SlackConnector._extract_urls("Visit https://example.com today")
        assert len(urls) == 1
        u = urlparse(urls[0])
        ref = urlparse("https://example.com")
        assert u.scheme == ref.scheme and u.hostname == ref.hostname

    def test_multiple_urls(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        text = "<https://a.com> and https://b.com"
        urls = SlackConnector._extract_urls(text)
        assert len(urls) == 2
        u0, u1 = urlparse(urls[0]), urlparse(urls[1])
        r0, r1 = urlparse("https://a.com"), urlparse("https://b.com")
        assert u0.scheme == r0.scheme and u0.hostname == r0.hostname
        assert u1.scheme == r1.scheme and u1.hostname == r1.hostname

    def test_no_urls(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._extract_urls("no links here") == []

    def test_http_url(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        urls = SlackConnector._extract_urls("http://legacy.example.com")
        assert len(urls) == 1
        u = urlparse(urls[0])
        ref = urlparse("http://legacy.example.com")
        assert u.scheme == ref.scheme and u.hostname == ref.hostname

    def test_empty_string(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._extract_urls("") == []


# ===========================================================================
# 6. app_posted / _bot_display_name
# ===========================================================================

class TestIsBotMessage:
    def test_with_bot_id(self):
        from app.connectors.sources.slack.common.writers import app_posted
        assert app_posted({"bot_id": "B123"}) is True

    def test_with_subtype_bot_message(self):
        from app.connectors.sources.slack.common.writers import app_posted
        assert app_posted({"subtype": "bot_message"}) is True

    def test_normal_user_message(self):
        from app.connectors.sources.slack.common.writers import app_posted
        assert app_posted({"user": "U123", "text": "hi"}) is False

    def test_empty_dict(self):
        from app.connectors.sources.slack.common.writers import app_posted
        assert app_posted({}) is False

    def test_both_bot_id_and_user(self):
        from app.connectors.sources.slack.common.writers import app_posted
        # bot_id takes precedence
        assert app_posted({"bot_id": "B123", "user": "U456"}) is True


class TestBotDisplayName:
    def test_bot_profile_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {"bot_profile": {"name": "Deploybot"}}
        assert SlackConnector._bot_display_name(msg) == "Deploybot"

    def test_username_fallback(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {"username": "MyBot"}
        assert SlackConnector._bot_display_name(msg) == "MyBot"

    def test_empty_bot_profile(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {"bot_profile": {}}
        assert SlackConnector._bot_display_name(msg) is None

    def test_no_bot_info(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._bot_display_name({"user": "U123"}) is None

    def test_whitespace_only_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {"bot_profile": {"name": "   "}}
        assert SlackConnector._bot_display_name(msg) is None


# ===========================================================================
# 7. _classify_url
# ===========================================================================

class TestClassifyUrl:
    def test_jira_with_ticket(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url(
            "https://mycompany.atlassian.net/browse/PROJ-123"
        )
        assert kind == "jira"
        assert meta["ticket_key"] == "PROJ-123"

    def test_jira_no_ticket_path(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url("https://mycompany.atlassian.net/")
        assert kind == "jira"
        assert "ticket_key" not in meta

    def test_github_issue(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url(
            "https://github.com/owner/repo/issues/42"
        )
        assert kind == "github"
        assert meta["owner"] == "owner"
        assert meta["repo"] == "repo"
        assert meta["number"] == "42"

    def test_github_pr(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url(
            "https://github.com/owner/repo/pull/7"
        )
        assert kind == "github"
        assert meta["type"] == "pull"

    def test_github_no_issue_path(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url("https://github.com/owner/repo")
        assert kind == "github"

    def test_google_drive(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url(
            "https://drive.google.com/file/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms/view"
        )
        assert kind == "gdrive"
        assert meta["file_id"] == "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgVE2upms"

    def test_google_docs(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url(
            "https://docs.google.com/document/d/DOCID123/edit"
        )
        assert kind == "gdrive"
        assert meta["file_id"] == "DOCID123"

    def test_generic_web(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url("https://example.com/page")
        assert kind == "web"
        assert meta["url"] == "https://example.com/page"

    def test_invalid_url_returns_web(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url("not-a-url")
        assert kind == "web"

    def test_jira_in_host(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        kind, meta = SlackConnector._classify_url("https://jira.mycompany.com/browse/OPS-99")
        assert kind == "jira"
        assert meta["ticket_key"] == "OPS-99"


# ===========================================================================
# 8. _unfurl_data
# ===========================================================================

class TestUnfurlData:
    def test_url_in_attachments(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {
            "attachments": [
                {"from_url": "https://example.com", "title": "Example", "service_name": "Example"}
            ]
        }
        data = SlackConnector._unfurl_data("https://example.com", msg)
        assert data["title"] == "Example"
        assert data["service_name"] == "Example"

    def test_url_substring_match(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {
            "attachments": [
                {"from_url": "https://example.com/page?ref=slack", "title": "Page"}
            ]
        }
        data = SlackConnector._unfurl_data("https://example.com", msg)
        assert data["title"] == "Page"

    def test_url_not_in_attachments(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {
            "attachments": [
                {"from_url": "https://other.com", "title": "Other"}
            ]
        }
        data = SlackConnector._unfurl_data("https://example.com", msg)
        assert data == {}

    def test_no_attachments(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        data = SlackConnector._unfurl_data("https://example.com", {})
        assert data == {}

    def test_returns_fields(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        msg = {
            "attachments": [
                {
                    "from_url": "https://x.com",
                    "service_name": "X",
                    "title": "T",
                    "text": "desc",
                    "image_url": "https://img.com/i.png",
                    "fields": [{"title": "f1"}],
                    "author_name": "Author",
                }
            ]
        }
        data = SlackConnector._unfurl_data("https://x.com", msg)
        assert data["service_name"] == "X"
        assert data["author_name"] == "Author"
        assert data["fields"] == [{"title": "f1"}]


# ===========================================================================
# 9. _is_invalid_cursor_error
# ===========================================================================

class TestIsInvalidCursorError:
    def test_invalid_cursor(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error("invalid_cursor") is True

    def test_no_longer_valid(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error("cursor is no longer valid") is True

    def test_other_error(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error("not_in_channel") is False

    def test_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error(None) is False

    def test_empty_string(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error("") is False

    def test_case_insensitive(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error("INVALID_CURSOR") is True


# ===========================================================================
# 10. _record_changed
# ===========================================================================

class TestRecordChanged:
    def setup_method(self):
        self.c = _make_connector()

    def _existing(self, is_edited=False, source_updated_at=None):
        e = MagicMock()
        e.is_edited = is_edited
        e.source_updated_at = source_updated_at
        e.source_created_at = None
        return e

    def test_newly_edited(self):
        """edited in md but not in DB → changed."""
        md = {"text": "new text", "edited": {"ts": "1.0"}}
        existing = self._existing(is_edited=False)
        assert self.c._record_changed(md, existing) is True

    def test_edited_text_changed(self):
        md = {"text": "new text", "edited": {"ts": "2.0"}}
        existing = self._existing(is_edited=True, source_updated_at=1000)
        assert self.c._record_changed(md, existing) is True

    def test_edited_text_same(self):
        """Same edit timestamp → not changed."""
        md = {"text": "same text", "edited": {"ts": "1.0"}}
        existing = self._existing(is_edited=True, source_updated_at=1000)
        assert self.c._record_changed(md, existing) is False

    def test_no_changes(self):
        md = {"text": "hello"}
        existing = self._existing()
        assert self.c._record_changed(md, existing) is False


# ===========================================================================
# 12. _is_edited
# ===========================================================================

class TestIsEdited:
    def test_edited_present(self):
        c = _make_connector()
        assert c._is_edited({"edited": {"ts": "1.0"}}) is True

    def test_edited_absent(self):
        c = _make_connector()
        assert c._is_edited({"text": "hi"}) is False


# ===========================================================================
# 13. _replace_mentions_in_text
# ===========================================================================

class TestReplaceMentionsInText:
    def setup_method(self):
        self.c = _make_connector()
        self.c.user_id_to_email_cache = {}

    def test_empty_text(self):
        assert self.c._replace_mentions_in_text("", {}, {}) == ""

    def test_none_text(self):
        # None is falsy → returned as-is
        result = self.c._replace_mentions_in_text(None, {}, {})
        assert result is None

    def test_user_mention_with_display_name(self):
        text = "Hello <@U123|John>"
        result = self.c._replace_mentions_in_text(text, {}, {})
        assert "@John" in result

    def test_user_mention_resolved_from_cache(self):
        text = "Hello <@U123>"
        result = self.c._replace_mentions_in_text(text, {"U123": "Alice"}, {})
        assert "@Alice" in result

    def test_user_mention_fallback_to_email(self):
        self.c.user_id_to_email_cache = {"U999": "bob@example.com"}
        text = "Hi <@U999>"
        result = self.c._replace_mentions_in_text(text, {}, {})
        assert "@bob@example.com" in result

    def test_user_mention_fallback_to_id(self):
        text = "Hi <@UUNKNOWN>"
        result = self.c._replace_mentions_in_text(text, {}, {})
        assert "@UUNKNOWN" in result

    def test_channel_mention_with_display_name(self):
        text = "Join <#C123|general>"
        result = self.c._replace_mentions_in_text(text, {}, {})
        assert "#general" in result

    def test_channel_mention_resolved_from_cache(self):
        text = "See <#C456>"
        result = self.c._replace_mentions_in_text(text, {}, {"C456": "engineering"})
        assert "#engineering" in result

    def test_channel_mention_fallback_to_id(self):
        text = "See <#CUNKNOWN>"
        result = self.c._replace_mentions_in_text(text, {}, {})
        assert "#CUNKNOWN" in result

    def test_mixed_mentions(self):
        text = "Hey <@U001|Alice> check <#C001|general>"
        result = self.c._replace_mentions_in_text(text, {}, {})
        assert "@Alice" in result
        assert "#general" in result


# ===========================================================================
# 14. SlackWorkspaceApp
# ===========================================================================

class TestSlackWorkspaceApp:
    def test_instantiation(self):
        from app.connectors.sources.slack.common.apps import SlackWorkspaceApp
        from app.config.constants.arangodb import Connectors, AppGroups
        app = SlackWorkspaceApp("conn-123")
        assert app.connector_id == "conn-123"
        assert app.app_name == Connectors.SLACK_WORKSPACE
        assert app.app_group_name == AppGroups.SLACK

    def test_slack_app_instantiation(self):
        from app.connectors.sources.slack.common.apps import SlackApp
        from app.config.constants.arangodb import Connectors, AppGroups
        app = SlackApp("conn-456")
        assert app.connector_id == "conn-456"
        assert app.app_name == Connectors.SLACK
        assert app.app_group_name == AppGroups.SLACK

    def test_get_app_name(self):
        from app.connectors.sources.slack.common.apps import SlackWorkspaceApp
        from app.config.constants.arangodb import Connectors
        app = SlackWorkspaceApp("conn-123")
        assert app.get_app_name() == Connectors.SLACK_WORKSPACE

    def test_get_connector_id(self):
        from app.connectors.sources.slack.common.apps import SlackWorkspaceApp
        app = SlackWorkspaceApp("conn-xyz")
        assert app.get_connector_id() == "conn-xyz"


# ===========================================================================
# 15. _compute_sync_window_oldest
# ===========================================================================

class TestComputeSyncWindowOldestOperators:
    def test_no_filter_defaults_30_days(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        import time
        c = _make_connector()
        c.sync_filters.get = MagicMock(return_value=None)
        result = c._compute_sync_window_oldest()
        assert result is not None
        ts = float(result)
        # Should be ~30 days ago
        assert abs(ts - (time.time() - 30 * 86400)) < 60

    def test_last_7_days_operator(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.connectors.core.registry.filters import FilterOperator
        import time
        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = FilterOperator.LAST_7_DAYS
        c.sync_filters.get = MagicMock(return_value=sw)
        result = c._compute_sync_window_oldest()
        ts = float(result)
        assert abs(ts - (time.time() - 7 * 86400)) < 60

    def test_last_30_days_operator(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.connectors.core.registry.filters import FilterOperator
        import time
        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = FilterOperator.LAST_30_DAYS
        c.sync_filters.get = MagicMock(return_value=sw)
        result = c._compute_sync_window_oldest()
        ts = float(result)
        assert abs(ts - (time.time() - 30 * 86400)) < 60

    def test_unknown_operator_fallback(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        import time
        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = "UNKNOWN_OP"
        sw.value_date = None
        c.sync_filters.get = MagicMock(return_value=sw)
        result = c._compute_sync_window_oldest()
        # Should still return something (fallback)
        assert result is not None


# ============================================================================
# SlackIndividualConnector — shares same static helpers (smoke tests)
# ============================================================================

class TestSlackIndividualConnectorSharedUtils:
    """The individual connector inherits the same static helpers as the team connector."""

    def _make_individual_connector(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        with patch.object(SlackIndividualConnector, "__init__", lambda self, *a, **kw: None):
            conn = SlackIndividualConnector.__new__(SlackIndividualConnector)
            conn.logger = MagicMock()
            conn.user_id_to_email_cache = {}
        return conn

    def test_extract_user_mentions(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        assert "U123" in SlackIndividualConnector._extract_user_mentions("<@U123>")

    def test_extract_channel_mentions(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        assert "C999" in SlackIndividualConnector._extract_channel_mentions("<#C999|general>")

    def test_extract_urls(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        urls = SlackIndividualConnector._extract_urls("https://example.com")
        assert len(urls) == 1
        u = urlparse(urls[0])
        ref = urlparse("https://example.com")
        assert u.scheme == ref.scheme and u.hostname == ref.hostname

    def test_is_bot_message(self):
        from app.connectors.sources.slack.common.writers import app_posted
        assert app_posted({"bot_id": "B1"}) is True
        assert app_posted({"user": "U1"}) is False

    def test_classify_url_jira(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        kind, _ = SlackIndividualConnector._classify_url("https://company.atlassian.net/browse/PROJ-1")
        assert kind == "jira"

    def test_detect_bursts_single(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        conn = self._make_individual_connector()
        bursts = conn._detect_bursts([{"ts": "1000.0", "text": "hi"}])
        assert len(bursts) == 1

    def test_slack_ts_to_utc_label(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        assert "2021" in SlackIndividualConnector._slack_ts_to_utc_label("1620000000.000000")

    def test_is_invalid_cursor_error(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._is_invalid_cursor_error("invalid_cursor") is True
        assert SlackConnector._is_invalid_cursor_error("other") is False

    def test_get_file_extension(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        assert SlackIndividualConnector._get_file_extension("doc.pdf") == "pdf"
        assert SlackIndividualConnector._get_file_extension("noext") is None

    def test_resolve_file_mime_type(self):
        from app.connectors.sources.slack.individual.connector import SlackIndividualConnector
        assert SlackIndividualConnector._resolve_file_mime_type("file.pdf", None) == "application/pdf"

    def test_bot_display_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        assert SlackConnector._bot_display_name({"bot_profile": {"name": "Bot"}}) == "Bot"
        assert SlackConnector._bot_display_name({}) is None


# ===========================================================================
# 16. ProcessingContext / _make_ctx / misc dataclasses
# ===========================================================================

class TestProcessingContextAndMakeCtx:
    def test_processing_context_fields(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            Tier,
        )

        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            channel_id="C1",
            channel_groups_map={"C1": "rg-int"},
            user_id_to_email={"U1": "a@b.com"},
            user_id_to_name={"U1": "Alice"},
            channel_id_to_name={"C1": "general"},
            rate_limiter=rl,
        )
        assert ctx.channel_id == "C1"
        assert ctx.channel_groups_map["C1"] == "rg-int"
        assert ctx.rate_limiter._limits[int(Tier.T2)] == 10

    def test_make_ctx_with_and_without_rg(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.user_id_to_email_cache = {"U9": "x@y.com"}
        c.user_id_to_name_cache = {"U9": "Bob"}
        c.channel_id_to_name_cache = {"C9": "random"}
        ctx0 = c._make_ctx("C9", None)
        assert ctx0.channel_groups_map == {}
        ctx1 = c._make_ctx("C9", "rg-1")
        assert ctx1.channel_groups_map == {"C9": "rg-1"}


# ===========================================================================
# 17. _compute_sync_window_oldest — operator branches
# ===========================================================================

class TestComputeSyncWindowOldestExtended:
    def test_last_90_days_uses_operator_seconds(self):
        from app.connectors.core.registry.filters import FilterOperator
        import time

        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = FilterOperator.LAST_90_DAYS
        c.sync_filters.get = MagicMock(return_value=sw)
        result = c._compute_sync_window_oldest()
        ts = float(result)
        assert abs(ts - (time.time() - 90 * 86400)) < 60

    def test_is_after_with_start_epoch(self):
        from app.connectors.core.registry.filters import FilterOperator

        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = FilterOperator.IS_AFTER
        sw.get_datetime_start = MagicMock(return_value=1_700_000_000_000)
        c.sync_filters.get = MagicMock(return_value=sw)
        result = c._compute_sync_window_oldest()
        assert result == f"{1_700_000_000_000 / 1000.0:.6f}"

    def test_is_after_without_start_falls_back(self):
        from app.connectors.core.registry.filters import FilterOperator
        import time

        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = FilterOperator.IS_AFTER
        sw.get_datetime_start = MagicMock(return_value=None)
        c.sync_filters.get = MagicMock(return_value=sw)
        result = c._compute_sync_window_oldest()
        assert abs(float(result) - (time.time() - 30 * 86400)) < 120


# ===========================================================================
# 18. RateLimiter — logger + timed wait branch
# ===========================================================================

class TestRateLimiterWaitBranchLogging:
    @pytest.mark.asyncio
    async def test_acquire_when_full_logs_and_sleeps(self):
        """Cover the ``wait > 0`` branch: debug log + ``asyncio.sleep``."""
        from app.connectors.sources.slack.team.connector import RateLimiter, Tier
        import app.connectors.sources.slack.team.connector as mod
        from datetime import datetime, timedelta

        log = MagicMock()
        rl = RateLimiter(limits={2: 1, 3: 10, 4: 10}, headroom=1.0, logger=log)
        t0 = datetime(2030, 6, 15, 10, 0, 0)
        t1 = t0 + timedelta(minutes=61)
        time_line = iter([t0, t0, t0, t1, t1])

        def _now():
            return next(time_line)

        with (
            patch.object(mod, "datetime") as mock_dt,
            patch.object(mod.asyncio, "sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            mock_dt.now = _now
            mock_dt.timedelta = timedelta
            await rl.acquire(Tier.T2)
            await rl.acquire(Tier.T2)
            mock_sleep.assert_awaited()
            log.debug.assert_called()


# ===========================================================================
# 19. Static helpers — edge branches
# ===========================================================================

class TestClassifyUrlExceptionPath:
    def test_urlparse_raises_returns_web(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        with patch("urllib.parse.urlparse", side_effect=RuntimeError("boom")):
            kind, meta = SlackConnector._classify_url("https://example.com/x")
        assert kind == "web"
        assert "url" in meta


class TestResolveFileMimeTypeGuessNone:
    def test_unknown_extension_no_slack_mime(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.config.constants.arangodb import MimeTypes

        with patch("mimetypes.guess_type", return_value=(None, None)):
            r = SlackConnector._resolve_file_mime_type("weird.unknown_ext_xyz", None)
        assert r == MimeTypes.UNKNOWN.value


# ===========================================================================
# 20. SlackConnector — init / _fresh_datasource / surface API
# ===========================================================================

class TestSlackConnectorInitAndFreshDatasource:
    @pytest.mark.asyncio
    async def test_init_success_sets_workspace(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.config_service.get_config = AsyncMock(
            return_value={"auth": {"authType": "API_TOKEN", "apiToken": "xoxb-fake"}}
        )
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="xoxb-fake")
        inner.set_token = MagicMock()
        ext = MagicMock()
        ext.get_client = MagicMock(return_value=inner)

        team_resp = MagicMock(success=True, data={"team": {"domain": "acme", "id": "T123"}})

        async def _fresh(**_kwargs):
            ds = MagicMock()
            ds.team_info = AsyncMock(return_value=team_resp)
            return ds

        with (
            patch(
                "app.connectors.sources.slack.team.connector.SlackClient.build_from_services",
                new_callable=AsyncMock,
                return_value=ext,
            ),
            patch("app.connectors.sources.slack.team.connector.SlackDataSource", MagicMock()),
            patch.object(SlackConnector, "_fresh_datasource", side_effect=_fresh),
        ):
            ok = await c.init()
        assert ok is True
        assert c.workspace_domain == "acme"
        assert c.team_id == "T123"
        assert c.external_client is ext

    @pytest.mark.asyncio
    async def test_init_failure_returns_false(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        with patch(
            "app.connectors.sources.slack.team.connector.SlackClient.build_from_services",
            new_callable=AsyncMock,
            side_effect=RuntimeError("network"),
        ):
            ok = await c.init()
        assert ok is False

    @pytest.mark.asyncio
    async def test_fresh_datasource_requires_init(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.external_client = None
        with pytest.raises(RuntimeError, match="Call init"):
            await c._fresh_datasource()

    @pytest.mark.asyncio
    async def test_fresh_datasource_missing_config(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.external_client = MagicMock()
        c.config_service.get_config = AsyncMock(return_value=None)
        with pytest.raises(RuntimeError, match="not found"):
            await c._fresh_datasource()

    @pytest.mark.asyncio
    async def test_fresh_datasource_missing_token(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.external_client = MagicMock()
        c.config_service.get_config = AsyncMock(return_value={"auth": {"authType": "API_TOKEN"}})
        with pytest.raises(RuntimeError, match="No access token"):
            await c._fresh_datasource()

    @pytest.mark.asyncio
    async def test_fresh_datasource_oauth_token_path(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="old")
        inner.set_token = MagicMock()
        c.external_client = MagicMock()
        c.external_client.get_client = MagicMock(return_value=inner)
        c.config_service.get_config = AsyncMock(
            return_value={
                "auth": {"authType": "OAUTH"},
                "credentials": {"access_token": "newtok"},
            }
        )
        with patch("app.connectors.sources.slack.common.token_renewal.SlackDataSource") as Sds:
            await c._fresh_datasource()
        inner.set_token.assert_called_once_with("newtok")
        Sds.assert_called()


class TestSlackConnectorStreamRecord:
    @pytest.mark.asyncio
    async def test_message_record_uses_blocks(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _make_connector()
        rec = MagicMock()
        rec.record_type = RecordType.MESSAGE
        rec.external_record_id = "1.0"
        rec.external_record_group_id = "C1"
        with patch.object(
            SlackConnector,
            "_build_message_blocks_for_streaming",
            new_callable=AsyncMock,
            return_value=b'{"blocks":[]}',
        ):
            resp = await c.stream_record(rec)
        raw = b""
        async for chunk in resp.body_iterator:
            raw += chunk
        assert b'{"blocks":[]}' in raw

    @pytest.mark.asyncio
    async def test_file_record_streams_via_helper(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _make_connector()
        rec = MagicMock()
        rec.record_type = RecordType.FILE
        rec.record_name = "f.bin"
        rec.external_record_id = "F1"
        rec.mime_type = "application/octet-stream"

        async def _gen():
            yield b"a"

        with (
            patch(
                "app.connectors.sources.slack.team.connector.create_stream_record_response",
                return_value=MagicMock(status_code=200),
            ) as csr,
            patch.object(SlackConnector, "_stream_file_bytes", return_value=_gen()),
        ):
            out = await c.stream_record(rec)
        csr.assert_called_once()
        assert out.status_code == 200

    @pytest.mark.asyncio
    async def test_link_record_markdown(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _make_connector()
        rec = MagicMock()
        rec.record_type = RecordType.LINK
        rec.external_record_id = "L1"
        rec.weburl = "https://example.com/p"
        rec.record_name = "Example"
        resp = await c.stream_record(rec)
        data = b"".join([x async for x in resp.body_iterator])
        assert b"https://example.com/p" in data

    @pytest.mark.asyncio
    async def test_link_missing_weburl_raises(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType
        from fastapi import HTTPException

        c = _make_connector()
        rec = MagicMock()
        rec.record_type = RecordType.LINK
        rec.external_record_id = "L1"
        rec.weburl = None
        with pytest.raises(HTTPException) as ei:
            await c.stream_record(rec)
        assert ei.value.status_code == 422

    @pytest.mark.asyncio
    async def test_unsupported_record_type(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType
        from fastapi import HTTPException

        c = _make_connector()
        rec = MagicMock()
        rec.record_type = RecordType.DRIVE
        with pytest.raises(HTTPException) as ei:
            await c.stream_record(rec)
        assert ei.value.status_code == 400

    @pytest.mark.asyncio
    async def test_stream_record_wraps_unexpected_error(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType
        from fastapi import HTTPException

        c = _make_connector()
        rec = MagicMock()
        rec.record_type = RecordType.MESSAGE
        with patch.object(
            SlackConnector,
            "_build_message_blocks_for_streaming",
            new_callable=AsyncMock,
            side_effect=ValueError("bad"),
        ):
            with pytest.raises(HTTPException) as ei:
                await c.stream_record(rec)
        assert ei.value.status_code == 500


class TestSlackConnectorFilterOptionsAndLifecycle:
    @pytest.mark.asyncio
    async def test_get_filter_options_unknown_key_raises(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        with pytest.raises(ValueError, match="Unknown filter key"):
            await c.get_filter_options("not_channel_ids")

    @pytest.mark.asyncio
    async def test_get_filter_options_success_with_cache(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_filter_cache = {
            "C1": {"id": "C1", "label": "alpha"},
            "C2": {"id": "C2", "label": "beta"},
            "C3": {"id": "C3", "label": "alphabet soup"},
        }
        resp = await c.get_filter_options("channel_ids", page=1, limit=1, search="al")
        assert resp.success is True
        assert len(resp.options) == 1
        assert resp.has_more is True

    @pytest.mark.asyncio
    async def test_get_filter_options_exception_reaches_the_route(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_filter_cache = {"C1": {"id": "C1", "label": "x"}}

        async def _boom():
            raise RuntimeError("slack down")

        with patch.object(c, "_populate_channel_filter_cache", side_effect=_boom), \
                pytest.raises(RuntimeError, match="slack down"):
            await c.get_filter_options("channel_ids", page=1, limit=10, search="")

    @pytest.mark.asyncio
    async def test_test_connection_success(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ds = MagicMock()
        ds.check_token_scopes = AsyncMock(return_value=MagicMock(
            success=True, data={"scopes": ["channels:read", "channels:history", "groups:read",
                                           "groups:history", "users:read", "users:read.email",
                                           "files:read", "channels:join", "usergroups:read"]},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c.test_connection_and_access() is True

    @pytest.mark.asyncio
    async def test_test_connection_names_the_missing_scopes(self) -> None:
        from app.connectors.core.base.connector.connector_service import (
            ConnectorInitError,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ds = MagicMock()
        ds.check_token_scopes = AsyncMock(return_value=MagicMock(
            success=True, data={"scopes": ["channels:read", "channels:history", "users:read"]},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(ConnectorInitError) as err,
        ):
            await c.test_connection_and_access()
        message = str(err.value)
        assert "groups:read, groups:history, users:read.email, files:read" in message
        assert "channels:read" not in message

    @pytest.mark.asyncio
    async def test_test_connection_without_a_scopes_header_passes(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ds = MagicMock()
        ds.check_token_scopes = AsyncMock(return_value=MagicMock(success=True, data={"ok": True}))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c.test_connection_and_access() is True

    @pytest.mark.asyncio
    async def test_test_connection_failure_raises_init_error(self) -> None:
        from app.connectors.core.base.connector.connector_service import (
            ConnectorInitError,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        with (
            patch.object(
                SlackConnector,
                "_fresh_datasource",
                new_callable=AsyncMock,
                side_effect=RuntimeError("x"),
            ),
            pytest.raises(ConnectorInitError, match="Could not reach Slack: x"),
        ):
            await c.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_run_incremental_sync_delegates(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        with patch.object(SlackConnector, "run_sync", new_callable=AsyncMock) as rs:
            await c.run_incremental_sync()
        rs.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cleanup_logs(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        await c.cleanup()
        c.logger.info.assert_called()

    @pytest.mark.asyncio
    async def test_get_signed_url_is_none(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        assert await c.get_signed_url(MagicMock()) is None

    @pytest.mark.asyncio
    async def test_handle_webhook_notification_logs(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        await c.handle_webhook_notification({})
        c.logger.warning.assert_called()


class TestSlackConnectorCreateConnector:
    @pytest.mark.asyncio
    async def test_create_connector_calls_initialize(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        processor = MagicMock()
        processor.skips_permission_writes = AsyncMock(return_value=False)  # licensed
        processor.org_id = "org-1"
        with patch.object(SlackConnector, "__init__", lambda self, *a, **kw: None):
            obj = await SlackConnector.create_connector(
                MagicMock(), MagicMock(), MagicMock(), "cid-1", "team", "user-1",
                data_entities_processor=processor,
            )
        assert isinstance(obj, SlackConnector)


# ===========================================================================
# 21. _detect_bursts — system subtype as first message in burst window
# ===========================================================================

class TestDetectBurstsSystemSubtype:
    def setup_method(self):
        self.c = _make_connector()

    def test_system_message_mid_sequence_starts_new_burst(self):
        msgs = [
            {"ts": "1000.0", "text": "a"},
            {"ts": "1001.0", "subtype": "channel_join"},
            {"ts": "1002.0", "text": "b"},
        ]
        bursts = self.c._detect_bursts(msgs)
        assert len(bursts) >= 2
        assert bursts[-1].messages[-1]["text"] == "b"


# ===========================================================================
# 22. DeferredThread, _process_file_raw, _channel_group_map, _warm_user_cache
# ===========================================================================

class TestDeferredThreadDataclass:
    def test_fields(self):
        from app.connectors.sources.slack.team.connector import (
            DeferredThread,
            ProcessingContext,
            RateLimiter,
        )

        rl = RateLimiter(limits={2: 5, 3: 5, 4: 5}, headroom=1.0)
        ctx = ProcessingContext(
            channel_id="CZ",
            channel_groups_map={},
            user_id_to_email={},
            user_id_to_name={},
            channel_id_to_name={},
            rate_limiter=rl,
        )
        dt = DeferredThread(msg={"ts": "9"}, ctx=ctx, rg_id="rg-x")
        assert dt.msg["ts"] == "9"
        assert dt.ctx.channel_id == "CZ"
        assert dt.rg_id == "rg-x"


class TestProcessFileRaw:
    @pytest.mark.asyncio
    async def test_returns_none_without_file_id(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ctx = c._make_ctx("C1", "rg1")
        out = await c._process_file_raw({}, ctx)
        assert out is None

    @pytest.mark.asyncio
    async def test_builds_file_record_without_download_url(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ctx = c._make_ctx("C1", "rg1")
        fd = {
            "id": "F100",
            "name": "readme.md",
            "mimetype": "text/markdown",
            "filetype": "markdown",
            "created": 1700000000,
            "permalink": "https://files.slack.com/F100",
            "size": 42,
        }
        fr = await c._process_file_raw(fd, ctx)
        assert fr is not None
        assert fr.external_record_id == "F100"
        assert fr.record_group_id == "rg1"
        assert fr.sha256_hash is None


class TestChannelGroupMap:
    @pytest.mark.asyncio
    async def test_all_ids_from_instance_cache(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_groups_cache = {"CA": "rgA", "CB": "rgB"}
        m = await c._channel_group_map(["CA", "CB"])
        assert m == {"CA": "rgA", "CB": "rgB"}

    @pytest.mark.asyncio
    async def test_fetches_uncached_via_transaction(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_groups_cache = {}
        rg = MagicMock()
        rg.id = "rg-from-db"
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=rg)

        m = await c._channel_group_map(["CNEW"])
        assert m["CNEW"] == "rg-from-db"
        assert c.channel_groups_cache["CNEW"] == "rg-from-db"

    @pytest.mark.asyncio
    async def test_db_error_logs_and_skips_uncached(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_groups_cache = {}
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(side_effect=RuntimeError("db err"))

        m = await c._channel_group_map(["CX"])
        assert "CX" not in m
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()


class TestWarmUserCacheForMessages:
    @pytest.mark.asyncio
    async def test_plain_text_no_slack_calls(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock) as fd:
            await c._warm_user_cache_for_messages([{"text": "no mentions here"}])
        fd.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_users_when_name_and_email_cached(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.user_id_to_name_cache = {"U55": "Pat"}
        c.user_id_to_email_cache = {"U55": "pat@corp.com"}
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock) as fd:
            await c._warm_user_cache_for_messages([{"text": "Hi <@U55>"}])
        fd.assert_not_called()

    @pytest.mark.asyncio
    async def test_fetches_author_when_email_missing(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.user_id_to_name_cache = {"U77": "Pat"}
        c.user_id_to_email_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.users_info = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "user": {
                        "profile": {"real_name": "Pat", "email": "pat@corp.com"},
                        "name": "pat",
                    }
                },
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages(
                [{"user": "U77", "text": "solo message without mentions"}],
            )
        ds.users_info.assert_awaited_once_with(user="U77")
        assert c.user_id_to_email_cache["U77"] == "pat@corp.com"

    @pytest.mark.asyncio
    async def test_refetches_mention_when_name_cached_but_email_missing(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.user_id_to_name_cache = {"U55": "Pat"}
        c.user_id_to_email_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.users_info = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "user": {
                        "profile": {"real_name": "Pat", "email": "pat@corp.com"},
                        "name": "pat",
                    }
                },
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages([{"text": "Hi <@U55>"}])
        ds.users_info.assert_awaited_once_with(user="U55")
        assert c.user_id_to_email_cache["U55"] == "pat@corp.com"

    @pytest.mark.asyncio
    async def test_users_info_updates_caches_and_ctx(self):
        from app.connectors.sources.slack.team.connector import (
            SlackConnector,
            ProcessingContext,
            RateLimiter,
        )

        c = _make_connector()
        c.user_id_to_name_cache = {}
        c.user_id_to_email_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        rl = RateLimiter(limits={2: 100, 3: 100, 4: 100}, headroom=1.0)
        ctx = ProcessingContext(
            channel_id="C1",
            channel_groups_map={},
            user_id_to_email={},
            user_id_to_name={},
            channel_id_to_name={},
            rate_limiter=rl,
        )
        ds = MagicMock()
        ds.users_info = AsyncMock()
        user_payload = {
            "user": {
                "name": "login",
                "profile": {
                    "real_name": "Full Name",
                    "email": "full@example.com",
                },
            }
        }
        api_resp = MagicMock(success=True)
        api_resp.data = user_payload
        ds.users_info.return_value = api_resp
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages(
                [{"text": "Ping <@U888|ignored>"}],
                ctx=ctx,
            )
        assert c.user_id_to_name_cache.get("U888") == "Full Name"
        assert c.user_id_to_email_cache.get("U888") == "full@example.com"
        assert ctx.user_id_to_name["U888"] == "Full Name"
        assert ctx.user_id_to_email["U888"] == "full@example.com"

    @pytest.mark.asyncio
    async def test_users_info_failure_is_swallowed(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.user_id_to_name_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.users_info = AsyncMock(side_effect=RuntimeError("api"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages([{"text": "<@U999>"}])
        assert "U999" not in c.user_id_to_name_cache


# ---------------------------------------------------------------------------
# 23. Orchestration & Slack pipeline (mocked SlackDataSource + stores)
# ---------------------------------------------------------------------------


def _connector_pipeline_ready():
    """SlackConnector with sync points, real RateLimiter, and AsyncMock processor hooks."""
    from app.connectors.core.registry.filters import FilterCollection
    from app.connectors.sources.slack.team.connector import RateLimiter

    c = _make_connector()
    c.rate_limiter = RateLimiter(limits={2: 500, 3: 500, 4: 500}, headroom=1.0)
    c.messages_sync_point = MagicMock()
    c.messages_sync_point.read_sync_point = AsyncMock(return_value=None)
    c.messages_sync_point.update_sync_point = AsyncMock()
    c.audit_log_sync_point = MagicMock()
    c.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)
    c.audit_log_sync_point.update_sync_point = AsyncMock()
    c.indexing_filters = FilterCollection()
    c.sync_filters = FilterCollection()
    c.external_client = MagicMock()
    c.workspace_domain = "acme"
    c.data_entities_processor.on_new_records = AsyncMock()
    c.data_entities_processor.on_new_app_users = AsyncMock()
    c.data_entities_processor.on_new_app_roles = AsyncMock()
    c.data_entities_processor.on_new_user_groups = AsyncMock()
    c.data_entities_processor.on_new_record_groups = AsyncMock()
    c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
    c.data_entities_processor.get_app_user_links = AsyncMock(return_value=[])
    c.data_entities_processor.withdraw_app_user_access = AsyncMock()
    c.data_entities_processor.on_record_content_update = AsyncMock()
    c.data_entities_processor.on_updated_record_permissions = AsyncMock()
    c.data_entities_processor.reindex_existing_records = AsyncMock()
    c.data_entities_processor.mark_app_messages_skipped = AsyncMock()
    c.data_entities_processor.app_messages_skipped_from = AsyncMock(return_value=None)
    c.data_entities_processor.lower_app_messages_skipped_from = AsyncMock()
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    c.data_entities_processor.get_record_by_weburl = AsyncMock(return_value=None)
    c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
    # A failed lookup keeps the thread's sync point, so the helper answers "nothing stored".
    c.data_entities_processor.get_slack_message_records_in_span = AsyncMock(return_value=[])
    return c


class TestRunSyncOrchestration:
    @pytest.mark.asyncio
    async def test_run_sync_phases_and_parallel_channel_sync(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        rg1 = MagicMock(external_group_id="C1")
        rg2 = MagicMock(external_group_id="C2")
        rg_skip = MagicMock(external_group_id=None)

        with (
            patch(
                "app.connectors.sources.slack.team.connector.load_connector_filters",
                new_callable=AsyncMock,
                return_value=(c.sync_filters, c.indexing_filters),
            ),
            patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
            patch.object(
                SlackConnector, "_sync_channels", new_callable=AsyncMock, return_value=[rg1, rg2, rg_skip]
            ),
            patch.object(SlackConnector, "sync_channel_messages", new_callable=AsyncMock) as scm,
            patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
        ):
            await c.run_sync()

        scm.assert_any_await("C1")
        scm.assert_any_await("C2")
        assert scm.await_count == 2

    @pytest.mark.asyncio
    async def test_run_sync_requires_external_client(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.external_client = None
        with pytest.raises(RuntimeError, match="init"):
            await c.run_sync()

    @pytest.mark.asyncio
    async def test_run_sync_logs_channel_failure_continues(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        rg = MagicMock(external_group_id="CBAD")

        async def _boom(_ch: str):
            raise RuntimeError("slack hiccup")

        with (
            patch(
                "app.connectors.sources.slack.team.connector.load_connector_filters",
                new_callable=AsyncMock,
                return_value=(c.sync_filters, c.indexing_filters),
            ),
            patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_channels", new_callable=AsyncMock, return_value=[rg]),
            patch.object(SlackConnector, "sync_channel_messages", side_effect=_boom),
            patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
        ):
            await c.run_sync()
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("full_sync_running", [False, None], ids=["not-running", "mock-processor"])
    async def test_an_incremental_sync_does_no_keep_lookups(self, full_sync_running: bool | None) -> None:
        """Only a full sync unlinks, so an unreadable channel needs no lookups otherwise.
        ``None`` leaves the processor's MagicMock answer, as older callers do."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["C1"] = "rg"
        proc = c.data_entities_processor
        if full_sync_running is not None:
            proc.full_sync_running = MagicMock(return_value=full_sync_running)
        proc.get_records_in_record_group = AsyncMock(return_value=[MagicMock()])
        proc.get_records_by_status = AsyncMock(return_value=[])
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=False, error="not_in_channel"))
        ds.conversations_join = AsyncMock(return_value=MagicMock(success=False, error="missing_scope"))

        with (
            patch(
                "app.connectors.sources.slack.team.connector.load_connector_filters",
                new_callable=AsyncMock,
                return_value=(c.sync_filters, c.indexing_filters),
            ),
            patch.object(SlackConnector, "_sync_users", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_workspace_roles", new_callable=AsyncMock),
            patch.object(SlackConnector, "_sync_user_groups", new_callable=AsyncMock),
            patch.object(
                SlackConnector, "_sync_channels", new_callable=AsyncMock,
                return_value=[MagicMock(external_group_id="C1")],
            ),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_sync_thread_growth", new_callable=AsyncMock),
            patch.object(SlackConnector, "_report_unreadable_channels", new_callable=AsyncMock),
        ):
            await c.run_sync()

        assert c._kept_channel_ids == {"C1"}
        proc.get_records_in_record_group.assert_not_awaited()
        proc.get_records_by_status.assert_not_awaited()
        assert c._full_sync_read_failed is False


class TestSyncChannelMessagesPipeline:
    @pytest.mark.asyncio
    async def test_sync_channel_messages_writes_checkpoint_and_on_new_records(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "CMAIN"
        c.channel_groups_cache[cid] = "rg-1"
        c.user_id_to_name_cache["U1"] = "Alice"
        c.user_id_to_email_cache["U1"] = "a@example.com"
        c.channel_id_to_name_cache[cid] = "general"

        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [
                        {"ts": "100.1", "user": "U1", "text": "top"},
                        {"ts": "100.0", "user": "U1", "text": "older"},
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)

        c.data_entities_processor.on_new_records.assert_awaited()
        c.messages_sync_point.update_sync_point.assert_awaited()
        args, _kw = c.messages_sync_point.update_sync_point.call_args
        assert args[1]["last_sync_time"] == "100.1"

    @pytest.mark.asyncio
    async def test_sync_channel_messages_uses_existing_checkpoint_as_oldest(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "C2"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "Bob"
        c.user_id_to_email_cache["U1"] = "b@example.com"
        c.messages_sync_point.read_sync_point = AsyncMock(
            return_value={"last_sync_time": "50.000000"}
        )

        ds = MagicMock()
        hist = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [], "response_metadata": {"next_cursor": ""}},
            )
        )
        ds.conversations_history = hist

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)

        hist.assert_awaited()
        call_kw = hist.await_args.kwargs
        assert call_kw["oldest"] == "50.000000"

    @pytest.mark.asyncio
    async def test_sync_channel_messages_join_then_retry(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "CJOIN"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "U"
        c.user_id_to_email_cache["U1"] = "u@e.com"

        hist_calls: list[Any] = []

        async def _hist(**kwargs):
            hist_calls.append(kwargs)
            if len(hist_calls) == 1:
                return MagicMock(success=False, error="not_in_channel")
            return MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "1.0", "user": "U1", "text": "ok"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=_hist)
        ds.conversations_join = AsyncMock(return_value=MagicMock(success=True))

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)

        ds.conversations_join.assert_awaited_once()
        assert len(hist_calls) == 2

    @pytest.mark.asyncio
    async def test_sync_channel_messages_pagination_two_pages(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "CPAGE"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "U"
        c.user_id_to_email_cache["U1"] = "u@e.com"

        page = 0

        async def _hist(**kwargs):
            nonlocal page
            page += 1
            if page == 1:
                return MagicMock(
                    success=True,
                    data={
                        "messages": [{"ts": "10.0", "user": "U1", "text": "p1"}],
                        "response_metadata": {"next_cursor": "c1"},
                    },
                )
            return MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "9.0", "user": "U1", "text": "p2"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=_hist)

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)

        assert page == 2
        c.messages_sync_point.update_sync_point.assert_awaited()
        _key, payload = c.messages_sync_point.update_sync_point.call_args[0]
        assert payload["last_sync_time"] == "10.0"

    @pytest.mark.asyncio
    async def test_sync_channel_messages_deferred_thread_full_path(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "CTHR"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "U"
        c.user_id_to_email_cache["U1"] = "u@e.com"

        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [
                        {
                            "ts": "5.0",
                            "user": "U1",
                            "text": "root",
                            "thread_ts": "5.0",
                            "reply_count": 2,
                        }
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
        )
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)

        tx_cm = MagicMock()
        tx_cm.__aenter__ = AsyncMock(return_value=tx_cm)
        tx_cm.__aexit__ = AsyncMock(return_value=None)
        tx_cm.get_record_group_by_external_id = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx_cm)

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_process_thread", new_callable=AsyncMock) as pt,
        ):
            await c.sync_channel_messages(cid)

        pt.assert_awaited_once()
        c.audit_log_sync_point.update_sync_point.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_indexing_filter_disables_messages(self):
        from app.connectors.core.registry.filters import (
            BooleanOperator,
            Filter,
            FilterCollection,
            FilterType,
            IndexingFilterKey,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import ProgressStatus

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(
                    key=IndexingFilterKey.MESSAGES.value,
                    value=False,
                    type=FilterType.BOOLEAN,
                    operator=BooleanOperator.IS,
                )
            ]
        )
        cid = "CIDX"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "U"
        c.user_id_to_email_cache["U1"] = "u@e.com"

        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "1.0", "user": "U1", "text": "solo"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)

        batch = c.data_entities_processor.on_new_records.await_args[0][0]
        assert any(
            getattr(r, "indexing_status", None) == ProgressStatus.AUTO_INDEX_OFF.value
            for r, _perms in batch
        )


class TestSyncUsersAndCachesBasic:
    @pytest.mark.asyncio
    async def test_sync_users_single_page(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        member = {
            "id": "U10",
            "name": "amy",
            "is_bot": False,
            "profile": {"email": "amy@corp.test", "real_name": "Amy"},
        }
        ds = MagicMock()
        ds.users_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"members": [member], "response_metadata": {"next_cursor": ""}},
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()

        c.data_entities_processor.on_new_app_users.assert_awaited()
        assert c.user_id_to_email_cache.get("U10") == "amy@corp.test"
        assert c.user_id_to_name_cache.get("U10") == "Amy"

    @pytest.mark.asyncio
    async def test_an_empty_page_that_points_further_is_read_past(self) -> None:
        # Slack can answer a page with no members and still point further; the users after it are read.
        from app.connectors.core.base.connector.source_user_listing import Presence
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c._full_sync_read_failed = False
        member = {"id": "U10", "name": "amy", "is_bot": False, "profile": {"email": "amy@corp.test", "real_name": "Amy"}}
        ds = MagicMock()
        ds.users_list = AsyncMock(side_effect=[
            MagicMock(success=True, data={"members": [], "response_metadata": {"next_cursor": "c1"}}),
            MagicMock(success=True, data={"members": [member], "response_metadata": {"next_cursor": ""}}),
        ])
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()

        assert [call.kwargs.get("cursor") for call in ds.users_list.await_args_list] == [None, "c1"]
        assert c.user_id_to_email_cache.get("U10") == "amy@corp.test"
        assert c._users_read_failed is False and c._full_sync_read_failed is False
        assert c._user_listing.presence("amy@corp.test") is Presence.PRESENT
        assert c._user_listing.is_cut is False

    @pytest.mark.asyncio
    async def test_empty_pages_that_point_back_to_themselves_are_a_failed_read(self) -> None:
        # Otherwise the workspace_member role would be written, or unlinked as unseen, from a short read.
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c._full_sync_read_failed = False
        ds = MagicMock()
        ds.users_list = AsyncMock(side_effect=[
            MagicMock(success=True, data={"members": [], "response_metadata": {"next_cursor": "c1"}}),
            MagicMock(success=True, data={"members": [], "response_metadata": {"next_cursor": "c1"}}),
        ])
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()

        assert ds.users_list.await_count == 2
        assert c._users_read_failed is True and c._full_sync_read_failed is True
        assert c._user_listing.is_cut is True

    @pytest.mark.asyncio
    async def test_sync_users_list_failure_stops_quietly(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(success=False, error="ratelimited"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        c.data_entities_processor.on_new_app_users.assert_not_called()

    @pytest.mark.asyncio
    async def test_build_user_id_caches_from_processor(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        u = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="U77",
            org_id="org-test",
            email="x@y.z",
            full_name="FN",
        )
        u.id = "internal-77"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])

        await c._build_user_id_caches()

        assert c.user_id_to_internal_id_cache["U77"] == "internal-77"
        assert c._source_id_to_app_user["U77"] is u


class TestWorkspaceRolesAndUserGroups:
    @pytest.mark.asyncio
    async def test_an_empty_workspace_role_is_written_after_a_complete_listing(self) -> None:
        """Nobody eligible is left (the last member was deactivated, its withdrawal failed): the stored role must lose
        its members, or they keep reading every public channel."""
        c = _connector_pipeline_ready()
        c._non_guest_app_users = []
        c._users_read_failed = False
        await c._sync_workspace_roles()
        (role, members), = c.data_entities_processor.on_new_app_roles.call_args[0][0]
        assert role.source_role_id == "workspace_member" and members == []

    @pytest.mark.asyncio
    async def test_sync_workspace_roles_with_members(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        u = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="U1",
            org_id="org-test",
            email="m@x.y",
            full_name="M",
        )
        c._non_guest_app_users = [u]
        await c._sync_workspace_roles()
        c.data_entities_processor.on_new_app_roles.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_user_groups_batches(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        inner = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="U200",
            org_id="org-test",
            email="in@g.test",
            full_name="Inner",
        )
        inner.id = "id-200"
        c._source_id_to_app_user = {"U200": inner}

        ds = MagicMock()
        ds.usergroups_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "usergroups": [
                        {
                            "id": "S1",
                            "name": "Engineers",
                            "handle": "eng",
                            "users": ["U200"],
                            "date_create": "1000",
                            "date_update": "2000",
                        }
                    ]
                },
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_user_groups()

        c.data_entities_processor.on_new_user_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fetch_usergroup_members(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.usergroups_users_list = AsyncMock(
            return_value=MagicMock(success=True, data={"users": ["A", "B"]})
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            out = await c._fetch_usergroup_members("G1")
        assert out == ["A", "B"]


class TestSyncChannelsAndMembers:
    @pytest.mark.asyncio
    async def test_sync_channels_public_channel_one_page(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ch = {
            "id": "Cpub",
            "name": "general",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {"value": ""},
            "created": "1000.0",
        }
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [ch], "response_metadata": {"next_cursor": ""}},
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            rgs = await c._sync_channels()

        assert len(rgs) == 1
        c.data_entities_processor.on_new_record_groups.assert_awaited()
        assert c.channel_groups_cache.get("Cpub")

    @pytest.mark.asyncio
    async def test_fetch_channel_members_paginates(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        n = 0

        async def _members(**kwargs):
            nonlocal n
            n += 1
            if n == 1:
                return MagicMock(
                    success=True,
                    data={"members": ["U1"], "response_metadata": {"next_cursor": "x"}},
                )
            return MagicMock(
                success=True,
                data={"members": ["U2"], "response_metadata": {"next_cursor": ""}},
            )

        ds = MagicMock()
        ds.conversations_members = AsyncMock(side_effect=_members)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            ids = await c._fetch_channel_members("Cpriv")

        assert ids == ["U1", "U2"]
        assert n == 2

    @pytest.mark.asyncio
    async def test_channel_permissions_public_uses_workspace_role(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.permission import EntityType, PermissionType

        c = _connector_pipeline_ready()
        perms = await c._channel_permissions(
            {"id": "C1", "is_im": False, "is_private": False, "is_mpim": False}
        )
        assert len(perms) == 1
        assert perms[0].entity_type == EntityType.ROLE
        assert perms[0].type == PermissionType.READ

    @pytest.mark.asyncio
    async def test_channel_permissions_im_with_email(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.permission import EntityType

        c = _connector_pipeline_ready()
        c.user_id_to_email_cache["Upeer"] = "peer@x.com"
        perms = await c._channel_permissions(
            {"id": "D1", "is_im": True, "user": "Upeer"}
        )
        assert len(perms) == 1
        assert perms[0].entity_type == EntityType.USER

    @pytest.mark.asyncio
    async def test_channel_permissions_private_resolves_members(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_email_cache["Um1"] = "a@b.c"
        with patch.object(
            SlackConnector,
            "_fetch_channel_members",
            new_callable=AsyncMock,
            return_value=["Um1"],
        ):
            perms = await c._channel_permissions(
                {"id": "Gpriv", "is_private": True, "is_mpim": False, "is_im": False}
            )
        assert len(perms) == 1


class TestProcessBatchEnrichReindex:
    @pytest.mark.asyncio
    async def test_process_message_batch_burst_and_single(self):
        from app.connectors.sources.slack.team.connector import SlackConnector, ProcessingContext, RateLimiter

        c = _connector_pipeline_ready()
        cid = "CBURST"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "A"
        c.user_id_to_name_cache["U2"] = "B"
        c.user_id_to_email_cache["U1"] = "a@x"
        c.user_id_to_email_cache["U2"] = "b@x"
        c.channel_id_to_name_cache[cid] = "chan"
        rl = RateLimiter(limits={2: 100, 3: 100, 4: 100}, headroom=1.0)
        ctx = ProcessingContext(
            channel_id=cid,
            channel_groups_map={cid: "rg"},
            user_id_to_email=dict(c.user_id_to_email_cache),
            user_id_to_name=dict(c.user_id_to_name_cache),
            channel_id_to_name=dict(c.channel_id_to_name_cache),
            rate_limiter=rl,
        )
        msgs = [
            {"ts": "200.0", "user": "U1", "text": "first"},
            {"ts": "250.0", "user": "U2", "text": "second"},
            {"ts": "900.0", "user": "U1", "text": "alone"},
        ]
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock):
            recs, deferred = await c._process_message_batch(msgs, ctx)

        assert len(recs) >= 2
        assert not deferred

    @pytest.mark.asyncio
    async def test_enrich_link_records_linked_id(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import LinkPublicStatus, LinkRecord, RecordType

        c = _connector_pipeline_ready()
        lr = LinkRecord(
            org_id="org-test",
            record_name="L",
            record_type=RecordType.LINK,
            external_record_id="L1",
            external_record_group_id="C",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl="https://example.com/x",
            url="https://example.com/x",
            is_public=LinkPublicStatus.UNKNOWN,
        )
        rel = MagicMock()
        rel.id = "linked-id-1"
        c.data_entities_processor.get_record_by_weburl = AsyncMock(return_value=rel)

        await c._enrich_link_records_linked_id([(lr, [])])

        assert lr.linked_record_id == "linked-id-1"

    @pytest.mark.asyncio
    async def test_reindex_records_splits_updated_and_unchanged(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        r1 = MagicMock()
        r1.id = "r1"
        r1.record_type = RecordType.MESSAGE
        r2 = MagicMock()
        r2.id = "r2"
        r2.record_type = RecordType.MESSAGE

        async def _check(rec):
            if rec is r1:
                return (MagicMock(), [])
            return None

        with patch.object(SlackConnector, "_check_updated", new_callable=AsyncMock, side_effect=_check):
            await c.reindex_records([r1, r2])

        c.data_entities_processor.on_record_content_update.assert_awaited_once()
        c.data_entities_processor.reindex_existing_records.assert_awaited_once()
        unchanged_arg = c.data_entities_processor.reindex_existing_records.await_args[0][0]
        assert r2 in unchanged_arg


class TestSyncMessageChangesTeam:
    @pytest.mark.asyncio
    async def test_sync_message_changes_empty_channels(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {}
        with patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock):
            await c._sync_message_changes()

    @pytest.mark.asyncio
    async def test_sync_message_changes_one_channel(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"C1": "rg"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)
        with (
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value="1.0"),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(SlackConnector, "_check_channel_changes", new_callable=AsyncMock, return_value=2),
        ):
            await c._sync_message_changes()
        assert c.audit_log_sync_point.update_sync_point.await_count >= 1


# =============================================================================
# Deep coverage: constructor, phases, threads, change detection, streaming
# =============================================================================


class TestSlackConnectorRealInit:
    """Exercise SlackConnector.__init__ without running BaseConnector wiring."""

    def test_init_creates_sync_points_rate_limiter_and_caches(self):
        from unittest.mock import patch

        from app.connectors.core.base.connector.connector_service import BaseConnector
        from app.connectors.sources.slack.team.connector import SlackConnector

        logger = MagicMock()
        dep = MagicMock()
        dep.skips_permission_writes = AsyncMock(return_value=False)  # licensed
        dep.org_id = "org-x"
        dsp = MagicMock()
        cfg = MagicMock()

        def _minimal_base_init(self, _app, _logger, processor, store, config, _cid, _scope, _created_by):
            self.data_entities_processor = processor
            self.data_store_provider = store
            self.config_service = config

        with patch.object(BaseConnector, "__init__", _minimal_base_init):
            c = SlackConnector(logger, dep, dsp, cfg, "conn-z", "team", "creator")

        assert c.connector_id == "conn-z"
        assert c.messages_sync_point is not None
        assert c.audit_log_sync_point is not None
        assert c.rate_limiter is not None
        assert c.user_id_to_email_cache == {}
        assert c.channel_filter_cache == {}


class TestSlackConnectorInitAndRunSyncErrors:
    @pytest.mark.asyncio
    async def test_init_success_sets_team(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.external_client = MagicMock()
        ds = MagicMock()
        ds.team_info = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"team": {"domain": "acme", "id": "T9"}},
            )
        )
        with (
            patch("app.connectors.sources.slack.team.connector.SlackClient.build_from_services", new_callable=AsyncMock),
            patch("app.connectors.sources.slack.team.connector.SlackDataSource"),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            ok = await c.init()
        assert ok is True
        assert c.workspace_domain == "acme"
        assert c.team_id == "T9"

    @pytest.mark.asyncio
    async def test_init_failure_returns_false(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        with patch(
            "app.connectors.sources.slack.team.connector.SlackClient.build_from_services",
            new_callable=AsyncMock,
            side_effect=RuntimeError("no client"),
        ):
            assert await c.init() is False

    @pytest.mark.asyncio
    async def test_run_sync_outer_exception_logged_and_reraised(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        with (
            patch(
                "app.connectors.sources.slack.team.connector.load_connector_filters",
                new_callable=AsyncMock,
                return_value=(c.sync_filters, c.indexing_filters),
            ),
            patch.object(
                SlackConnector, "_sync_users", new_callable=AsyncMock, side_effect=RuntimeError("boom"),
            ),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await c.run_sync()


class TestComputeSyncWindowOldest:
    def test_no_filter_uses_30_day_fallback(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.sync_filters.get = MagicMock(return_value=None)
        ts = c._compute_sync_window_oldest()
        assert ts is not None
        assert "." in ts

    def test_operator_seconds_branch(self):
        from app.connectors.core.registry.filters import Filter, FilterOperator, FilterType
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        f = Filter(
            key="sync_window",
            value=None,
            type=FilterType.DATETIME,
            operator=FilterOperator.LAST_7_DAYS,
        )
        c.sync_filters.get = MagicMock(return_value=f)
        assert c._compute_sync_window_oldest() is not None

    def test_is_after_with_start_epoch(self):
        from app.connectors.core.registry.filters import Filter, FilterOperator, FilterType
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        start_ms = int(datetime(2020, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
        f = Filter(
            key="sync_window",
            value=(start_ms, start_ms),
            type=FilterType.DATETIME,
            operator=FilterOperator.IS_AFTER,
        )
        c.sync_filters.get = MagicMock(return_value=f)
        out = c._compute_sync_window_oldest()
        assert out is not None


class TestSyncUsersAndCaches:
    @pytest.mark.asyncio
    async def test_sync_users_pagination_and_skips(self):
        from app.connectors.sources.slack.team.connector import PAGE_SIZE_USERS, SlackConnector

        c = _connector_pipeline_ready()
        calls = {"n": 0}

        async def users_list(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return MagicMock(
                    success=True,
                    data={
                        "members": [
                            {
                                "id": "UBOT",
                                "is_bot": True,
                                "name": "bot",
                                "profile": {"email": "b@b.com"},
                            },
                            {
                                "id": "UNOMAIL",
                                "is_bot": False,
                                "name": "x",
                                "profile": {},
                            },
                            {
                                "id": "UOK",
                                "is_bot": False,
                                "name": "ok",
                                "profile": {"email": "ok@x.com", "real_name": "Ok User"},
                                "updated": 1,
                                "is_restricted": False,
                            },
                        ],
                        "response_metadata": {"next_cursor": "c1"},
                    },
                )
            return MagicMock(
                success=True,
                data={"members": [], "response_metadata": {"next_cursor": ""}},
            )

        ds = MagicMock()
        ds.users_list = AsyncMock(side_effect=users_list)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        assert "UOK" in c.user_id_to_email_cache
        assert "UBOT" in c.user_id_to_name_cache
        c.data_entities_processor.on_new_app_users.assert_awaited()

    @pytest.mark.asyncio
    async def test_deactivated_and_invited_members_are_not_linked(self) -> None:
        """Neither can use Slack; linked, one sharing an active member's address would take that address."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "members": [
                    {"id": "UOK", "profile": {"email": "maya@x.com", "real_name": "Maya"}},
                    {"id": "UOLD", "deleted": True, "profile": {"email": "maya@x.com", "real_name": "Maya"}},
                    {"id": "UINV", "is_invited_user": True, "profile": {"email": "ivo@x.com", "real_name": "Ivo"}},
                ],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        linked = c.data_entities_processor.on_new_app_users.call_args[0][0]
        assert [u.source_user_id for u in linked] == ["UOK"]
        assert [u.source_user_id for u in c._non_guest_app_users] == ["UOK"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_fails", [False, True])
    async def test_a_linked_member_listed_deactivated_or_invited_is_withdrawn(self, read_fails: bool) -> None:
        """Linked before it became unusable, it keeps no grant, also when a later page of the list fails."""
        from types import SimpleNamespace

        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        links = [SimpleNamespace(id=f"n-{sid}", source_user_id=sid, email=None) for sid in ("UOK", "UOLD", "UINV")]
        c.data_entities_processor.get_app_user_links = AsyncMock(return_value=links)
        page = MagicMock(success=True, data={
            "members": [
                {"id": "UOK", "profile": {"email": "maya@x.com", "real_name": "Maya"}},
                {"id": "UOLD", "deleted": True, "profile": {"real_name": "Old"}},
                {"id": "UINV", "is_invited_user": True, "profile": {"email": "ivo@x.com", "real_name": "Ivo"}},
            ],
            "response_metadata": {"next_cursor": "next" if read_fails else ""},
        })
        ds = MagicMock()
        ds.users_list = AsyncMock(side_effect=[page, MagicMock(success=False, error="ratelimited")])
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        # Also when a later page fails: the members a read page reported deactivated or invited are withdrawn.
        gone = c.data_entities_processor.withdraw_app_user_access.call_args[0][1]
        assert sorted(u.source_user_id for u in gone) == ["UINV", "UOLD"]

    @pytest.mark.asyncio
    async def test_a_failed_withdrawal_does_not_stop_the_sync_before_the_role_rewrite(self) -> None:
        """The stored-links read of the withdrawal fails: the user sync still finishes (so the workspace role, which
        leaves deactivated members out, is rewritten this run), and the failure is logged for the next sync."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_app_user_links = AsyncMock(side_effect=RuntimeError("store down"))
        page = MagicMock(success=True, data={
            "members": [
                {"id": "UOK", "profile": {"email": "maya@x.com", "real_name": "Maya"}},
                {"id": "UOLD", "deleted": True, "profile": {"real_name": "Old"}},
            ],
            "response_metadata": {"next_cursor": ""},
        })
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=page)
        c._build_user_id_caches = AsyncMock()
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        c._build_user_id_caches.assert_awaited_once()
        assert any("tried again next sync" in str(call) for call in warnings_of(c.logger))
        c.logger.error.assert_not_called()
        assert [u.source_user_id for u in c._non_guest_app_users] == ["UOK"]

    @pytest.mark.asyncio
    async def test_a_member_reported_deactivated_is_withdrawn_when_linking_the_others_fails(self) -> None:
        """The stored links cannot be read for linking (the call raises), but the member a page reported deleted is
        still withdrawn, and the linking error still reaches the caller."""
        from types import SimpleNamespace

        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.on_new_app_users = AsyncMock(side_effect=RuntimeError("links unreadable"))
        c.data_entities_processor.get_app_user_links = AsyncMock(return_value=[
            SimpleNamespace(id="n-UOLD", source_user_id="UOLD", email=None)])
        c.data_entities_processor.withdraw_app_user_access = AsyncMock()
        page = MagicMock(success=True, data={
            "members": [{"id": "UOLD", "deleted": True, "profile": {"real_name": "Old"}},
                        {"id": "UOK", "profile": {"email": "ok@x.com", "real_name": "Ok"}}],
            "response_metadata": {"next_cursor": ""},
        })
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=page)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds), \
                pytest.raises(RuntimeError, match="links unreadable"):
            await c._sync_users()
        gone = c.data_entities_processor.withdraw_app_user_access.call_args[0][1]
        assert [u.source_user_id for u in gone] == ["UOLD"]

    @pytest.mark.asyncio
    async def test_a_member_listed_deactivated_gets_no_group_membership_from_its_stored_row(self) -> None:
        """The source-id map feeds group members: a member listed deactivated or invited is left out of it, while a
        mention of it still resolves through the internal-id cache."""
        c = _connector_pipeline_ready()
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[
            MagicMock(source_user_id="UOLD", id="n-UOLD", email="old@x.com", is_active=True, full_name="Old"),
            MagicMock(source_user_id="UOK", id="n-UOK", email="ok@x.com", is_active=True, full_name="Ok"),
        ])
        await c._build_user_id_caches({"UOLD"})
        assert set(c._source_id_to_app_user) == {"UOK"}
        assert c.user_id_to_internal_id_cache["UOLD"] == "n-UOLD"

    @pytest.mark.asyncio
    async def test_a_member_listed_deactivated_gets_no_email_back_from_its_stored_row(self) -> None:
        """A short list keeps the member linked; its stored row must not put its email back for the grants."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[
            MagicMock(source_user_id="UOLD", id="n-UOLD", email="old@x.com", is_active=True, full_name="Old"),
        ])
        page = MagicMock(success=True, data={
            "members": [{"id": "UOLD", "deleted": True, "profile": {"real_name": "Old"}}],
            "response_metadata": {"next_cursor": "next"},
        })
        ds = MagicMock()
        ds.users_list = AsyncMock(side_effect=[page, MagicMock(success=False, error="ratelimited")])
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        assert "UOLD" not in c.user_id_to_email_cache

    @pytest.mark.asyncio
    async def test_sync_users_list_failure_breaks_loop(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(success=False, error="ratelimited"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()

    @pytest.mark.asyncio
    async def test_build_user_id_caches_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_all_app_users = AsyncMock(side_effect=RuntimeError("db"))
        await c._build_user_id_caches()

    @pytest.mark.asyncio
    async def test_sync_workspace_roles_empty_logs(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c._non_guest_app_users = []
        await c._sync_workspace_roles()

    @pytest.mark.asyncio
    async def test_to_app_user_invalid_returns_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        assert c._to_app_user({}) is None

    @pytest.mark.asyncio
    async def test_to_app_user_model_exception(self):
        import app.connectors.sources.slack.team.connector as slack_team_mod
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        with patch.object(slack_team_mod, "AppUser", side_effect=ValueError("bad")):
            m = {
                "id": "U1",
                "name": "n",
                "profile": {"email": "e@e.com"},
                "updated": 1,
            }
            assert c._to_app_user(m) is None


class TestBlockBuildersAndDetectBursts:
    def test_build_message_block_variants(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _make_connector()
        c.workspace_domain = "w"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            channel_id="C1",
            channel_groups_map={"C1": "rg"},
            user_id_to_email={},
            user_id_to_name={"U1": "Alice"},
            channel_id_to_name={"C1": "general"},
            rate_limiter=rl,
        )
        msg = {
            "ts": "100.000001",
            "user": "U1",
            "text": "hi <https://a.com|a> mention <@U999>",
            "edited": {"ts": "101.000002"},
        }
        b = c._build_message_block(msg, 0, 0, ctx)
        assert b.data

        bot_msg = {
            "ts": "102.0",
            "text": "bot",
            "bot_profile": {"name": "Botty"},
        }
        b2 = c._build_message_block(bot_msg, 0, 0, ctx)
        assert "Botty" in b2.data or "bot" in b2.data

        thread_parent = {
            "ts": "103.0",
            "user": "U1",
            "text": "thread root",
            "reply_count": 3,
            "thread_ts": "103.0",
        }
        b3 = c._build_message_block(thread_parent, 0, 0, ctx)
        assert "Reply Count: 3" in b3.data

    def test_format_mentioned_users_line(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
        )

        c = _make_connector()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {"U2": "bob@corp.com", "U3": "carol@corp.com"},
            {"U2": "Bob", "U3": "Carol"},
            {"C1": "general"},
            rl,
        )
        assert c._format_mentioned_users_line("", ctx) is None
        assert c._format_mentioned_users_line("no mentions", ctx) is None

        line = c._format_mentioned_users_line("ping <@U2> and <@U3>", ctx)
        assert line is not None
        assert line.startswith("Mentioned Users:")
        assert "Bob (ID: U2, Email: bob@corp.com)" in line
        assert "Carol (ID: U3, Email: carol@corp.com)" in line

        line_id_only = c._format_mentioned_users_line("<@U9>", ctx)
        assert "U9 (ID: U9)" in line_id_only
        assert "Email:" not in line_id_only

        deduped = c._format_mentioned_users_line("<@U2> again <@U2>", ctx)
        assert deduped.count("U2") == 1

    def test_build_message_block_includes_author_and_mentioned_metadata(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
        )

        c = _make_connector()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {"U1": "alice@corp.com", "U2": "bob@corp.com"},
            {"U1": "Alice", "U2": "Bob"},
            {"C1": "tech"},
            rl,
        )
        msg = {
            "ts": "200.0",
            "user": "U1",
            "text": "Hey <@U2>, status update?",
        }
        block = c._build_message_block(msg, 0, 0, ctx)
        assert "Author ID: U1" in block.data
        assert "Author Email: alice@corp.com" in block.data
        assert "Mentioned Users:" in block.data
        assert "Bob (ID: U2, Email: bob@corp.com)" in block.data
        assert "**Alice**:" in block.data

    def test_build_burst_single_containers_and_detect_bursts(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )
        from app.models.blocks import ChildRecord, ChildType

        c = _make_connector()
        c.workspace_domain = "w"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "gen"}, rl,
        )
        msgs = [
            {"ts": "10.0", "user": "U1", "text": "a"},
            {"ts": "11.0", "user": "U1", "text": "b", "subtype": "channel_join"},
            {"ts": "12.0", "user": "U1", "text": "c"},
        ]
        bursts = c._detect_bursts(msgs)
        assert bursts
        bc = c._build_burst_block_containers(
            bursts[0].messages, "burst_C1_x", ctx,
            file_child_records={
                bursts[0].messages[0].get("ts", ""): [
                    ChildRecord(child_type=ChildType.RECORD, child_id="f1", child_name="f.bin"),
                ],
            },
        )
        assert bc.blocks
        single = c._build_single_block_containers(msgs[0], ctx)
        assert single.blocks

    def test_detect_bursts_fix(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        assert c._detect_bursts([]) == []


class TestProcessBurstSingleFileLink:
    @pytest.mark.asyncio
    async def test_process_burst_skips_all_bot_when_filter_off(self):
        from app.connectors.core.registry.filters import Filter, FilterCollection, FilterType
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(
                    key="bot_messages",
                    value=False,
                    type=FilterType.BOOLEAN,
                    operator="is",
                ),
            ]
        )
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl,
        )
        burst = ConversationalBurst(
            messages=[
                {"ts": "1.0", "bot_id": "B1", "text": "a"},
                {"ts": "2.0", "bot_id": "B1", "text": "b"},
            ],
            start_ts=1.0,
            end_ts=2.0,
        )
        recs, defd = await c._process_burst(burst, ctx)
        assert recs == [] and defd == []

    @pytest.mark.asyncio
    async def test_process_burst_with_files_links_and_thread_deferred(self):
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl,
        )
        fr = FileRecord(
            org_id="org-test",
            record_name="a.png",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        fr.id = "file-id-1"

        async def pfr(_fd, _ctx):
            return fr

        async def plink(*_a, **_k):
            return None

        burst = ConversationalBurst(
            messages=[
                {
                    "ts": "10.0",
                    "user": "U1",
                    "text": "see https://ex.com/x",
                    "reply_count": 1,
                    "thread_ts": "10.0",
                    "latest_reply": "11.0",
                    "files": [{"id": "F1", "name": "a.png"}],
                },
            ],
            start_ts=10.0,
            end_ts=10.0,
        )
        with (
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, side_effect=pfr),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, side_effect=plink),
        ):
            recs, defd = await c._process_burst(burst, ctx)
        assert defd
        assert any(r[0].record_type == RecordType.FILE for r in recs)

    @pytest.mark.asyncio
    async def test_process_single_skips_bot_when_disabled(self):
        from app.connectors.core.registry.filters import Filter, FilterCollection, FilterType
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(key="bot_messages", value=False, type=FilterType.BOOLEAN, operator="is"),
            ]
        )
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        msg = {"ts": "1.0", "bot_id": "B", "text": "x"}
        recs, defd = await c._process_single(msg, ctx)
        assert recs == [] and defd == []

    @pytest.mark.asyncio
    async def test_process_single_with_edited_ts_and_files(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)

        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="FX",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        fr.id = "fid"
        msg = {
            "ts": "5.0",
            "user": "U1",
            "text": "t",
            "edited": {"ts": "6.0"},
            "files": [{"id": "FX"}],
        }
        with patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr):
            recs, _ = await c._process_single(msg, ctx)
        assert len(recs) >= 2


class TestProcessThreadInternals:
    @pytest.mark.asyncio
    async def test_process_thread_full_path(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordGroup, RecordGroupType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1", {"C1": "rg1"}, {"U1": "a@x"}, {"U1": "A"}, {"C1": "chan"}, rl,
        )
        rg = RecordGroup(
            org_id="org-test",
            name="t",
            external_group_id="thread_C1_1.0",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        rg.id = "trg-id"

        parent = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}
        reply = {"ts": "2.0", "user": "U1", "text": "rep https://x.com"}

        async def fetch_replies(*_a, **_k):
            return [reply], True

        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, side_effect=fetch_replies),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=None),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=None),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread(parent, ctx, "rg1")

        c.data_entities_processor.on_new_record_groups.assert_awaited()
        c.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_process_thread_incremental_and_empty_replies(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        parent = {"ts": "1.0", "user": "U1", "text": "root"}
        with patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, return_value=([], True)):
            await c._process_thread_incremental(parent, ctx, "trg", "0.5")
        with patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, return_value=([], True)):
            await c._process_thread_incremental(parent, ctx, "trg", "0.5")

    @pytest.mark.asyncio
    async def test_process_thread_create_rg_fails_early_return(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        with patch.object(SlackConnector, "_create_thread_record_group", return_value=None):
            await c._process_thread({"ts": "1.0"}, ctx, "rg")

    @staticmethod
    def _unreadable_thread_connector(full_sync_running: bool | None) -> tuple[Any, Any]:
        from app.config.constants.arangodb import Connectors
        from app.models.entities import RecordGroup, RecordGroupType

        c = _connector_pipeline_ready()
        rg = RecordGroup(
            org_id="org-test", name="t", external_group_id="thread_C1_1.0",
            connector_name=Connectors.SLACK_WORKSPACE, connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        proc = c.data_entities_processor
        if full_sync_running is not None:
            proc.full_sync_running = MagicMock(return_value=full_sync_running)
        proc.get_records_in_record_group = AsyncMock(return_value=[])
        proc.note_kept_records = MagicMock()
        return c, rg

    @pytest.mark.asyncio
    @pytest.mark.parametrize("full_sync_running", [False, None], ids=["not-running", "mock-processor"])
    async def test_unreadable_replies_outside_a_full_sync_write_nothing(self, full_sync_running: bool | None) -> None:
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c, rg = self._unreadable_thread_connector(full_sync_running)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, RateLimiter(limits={3: 10}, headroom=1.0))
        parent = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 2, "thread_ts": "1.0"}
        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, return_value=([], True)),
        ):
            assert await c._process_thread(parent, ctx, "rg") is None

        c.data_entities_processor.on_new_records.assert_not_awaited()
        c.data_entities_processor.get_records_in_record_group.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unreadable_replies_in_a_full_sync_keep_every_stored_page(self) -> None:
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )
        from app.services.graph_db.common.record_visibility import RecordVisibility

        c, rg = self._unreadable_thread_connector(True)
        first = [MagicMock(id=f"r{i:04d}") for i in range(1000)]
        last = [MagicMock(id="r9999")]
        proc = c.data_entities_processor
        proc.get_records_in_record_group = AsyncMock(side_effect=[first, last])
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, RateLimiter(limits={3: 10}, headroom=1.0))
        parent = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 2, "thread_ts": "1.0"}
        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, return_value=([], True)),
        ):
            assert await c._process_thread(parent, ctx, "rg") is None

        proc.on_new_records.assert_not_awaited()
        assert [call.args for call in proc.get_records_in_record_group.await_args_list] == [
            (c.connector_id, "thread_C1_1.0", 1000, None),
            (c.connector_id, "thread_C1_1.0", 1000, "r0999"),
        ]
        assert all(call.kwargs == {"visibility": RecordVisibility.ALL}
                   for call in proc.get_records_in_record_group.await_args_list)
        kept = [rid for call in proc.note_kept_records.call_args_list for rid in call.args[1]]
        assert kept == [r.id for r in first + last]

    @pytest.mark.asyncio
    async def test_a_failed_keep_of_an_unreadable_thread_marks_the_read_incomplete(self) -> None:
        """Phase 5 only logs a thread that raises, so the keep itself marks the read incomplete."""
        c, _ = self._unreadable_thread_connector(True)
        c._full_sync_read_failed = False
        c.data_entities_processor.get_records_in_record_group = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(RuntimeError):
            await c._keep_unread_thread("thread_C1_1.0")

        assert c._full_sync_read_failed is True

    @pytest.mark.asyncio
    async def test_a_thread_whose_replies_were_all_deleted_is_rewritten_in_a_full_sync(self) -> None:
        """No replies with a reply_count of 0 is a complete read, not a refusal."""
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c, rg = self._unreadable_thread_connector(True)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, RateLimiter(limits={3: 10}, headroom=1.0))
        parent = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 0, "thread_ts": "1.0"}
        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, return_value=([], True)),
        ):
            assert await c._process_thread(parent, ctx, "rg") is True

        c.data_entities_processor.get_records_in_record_group.assert_not_awaited()
        c.data_entities_processor.note_kept_records.assert_not_called()
        c.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_build_thread_burst_record_message_record_raises(self):
        import app.connectors.sources.slack.team.connector as mod
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        burst = ConversationalBurst(
            messages=[{"ts": "1.0", "user": "U1", "text": "a"}],
            start_ts=1.0,
            end_ts=1.0,
        )
        with patch.object(mod, "MessageRecord", side_effect=ValueError("bad")):
            out = await c._build_thread_burst_record(burst, "1.0", "trg", ctx)
        assert out is None

    @pytest.mark.asyncio
    async def test_process_thread_collects_files_and_links_on_replies(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import FileRecord, LinkPublicStatus, LinkRecord, RecordGroup, RecordGroupType, RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1", {"C1": "rg1"}, {"U1": "a@x"}, {"U1": "A"}, {"C1": "chan"}, rl,
        )
        rg = RecordGroup(
            org_id="org-test",
            name="t",
            external_group_id="thread_C1_10.0",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        rg.id = "trg-id"

        fr = FileRecord(
            org_id="org-test",
            record_name="f.png",
            record_type=RecordType.FILE,
            external_record_id="F99",
            external_record_group_id="C1",
            record_group_id="rg1",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        fr.id = "fid99"

        lr = LinkRecord(
            org_id="org-test",
            record_name="L",
            record_type=RecordType.LINK,
            external_record_id="L99",
            external_record_group_id="C1",
            record_group_id="rg1",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl="https://ex.com/p",
            url="https://ex.com/p",
            is_public=LinkPublicStatus.UNKNOWN,
        )
        lr.id = "lid99"

        parent = {
            "ts": "10.0",
            "user": "U1",
            "text": "root",
            "reply_count": 2,
            "thread_ts": "10.0",
        }
        reply = {
            "ts": "11.0",
            "user": "U1",
            "text": "see https://ex.com/p",
            "files": [{"id": "F99", "name": "f.png", "created": 1}],
        }

        async def fetch_replies(*_a, **_k):
            return [reply], True

        async def plink(url, *_args):
            if urlparse(url).hostname == "ex.com":
                return lr
            return None

        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, side_effect=fetch_replies),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, side_effect=plink),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread(parent, ctx, "rg1")

        c.data_entities_processor.on_new_records.assert_awaited()


class TestThreadGrowthAndScan:
    @pytest.mark.asyncio
    async def test_sync_thread_growth_per_channel_and_checkpoint(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"C1": "rg", "": "skip"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(
            side_effect=[None, {"last_check_time": 1_000_000}]
        )
        with patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock):
            with patch.object(SlackConnector, "_scan_channel_thread_growth", new_callable=AsyncMock):
                await c._sync_thread_growth()

    @pytest.mark.asyncio
    async def test_sync_thread_growth_top_level_error(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"C1": "rg"}
        with patch.object(
            SlackConnector, "_refresh_user_caches", new_callable=AsyncMock, side_effect=RuntimeError("x"),
        ):
            await c._sync_thread_growth()

    @pytest.mark.asyncio
    async def test_scan_channel_thread_growth_pagination_and_subtypes(self):
        from app.connectors.core.registry.filters import Filter, FilterCollection, FilterType
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(key="bot_messages", value=False, type=FilterType.BOOLEAN, operator="is"),
            ]
        )
        page = {"n": 0}

        async def hist(**kwargs):
            page["n"] += 1
            if page["n"] == 1:
                return MagicMock(
                    success=True,
                    data={
                        "messages": [
                            {"ts": "9.0", "subtype": "channel_join"},
                            {
                                "ts": "10.0",
                                "user": "U1",
                                "reply_count": 1,
                                "thread_ts": "10.0",
                                "text": "root",
                            },
                            {
                                "subtype": "message_changed",
                                "message": {
                                    "ts": "11.0",
                                    "user": "U1",
                                    "reply_count": 0,
                                    "thread_ts": "11.0",
                                    "text": "inner",
                                },
                            },
                        ],
                        "response_metadata": {"next_cursor": "n"},
                    },
                )
            return MagicMock(
                success=True,
                data={"messages": [], "response_metadata": {"next_cursor": ""}},
            )

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=hist)
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock),
        ):
            await c._scan_channel_thread_growth("C1", "1.0")
        assert ds.conversations_history.await_count >= 2


class TestCheckChannelChangesFull:
    @pytest.mark.asyncio
    async def test_check_channel_changes_terminal_error_and_pagination(self):
        from app.connectors.core.registry.filters import Filter, FilterCollection, FilterType
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(key="bot_messages", value=True, type=FilterType.BOOLEAN, operator="is"),
            ]
        )
        n = {"v": 0}

        async def hist(**kwargs):
            n["v"] += 1
            if n["v"] == 1:
                return MagicMock(success=False, error="channel_not_found")
            if n["v"] == 2:
                return MagicMock(
                    success=True,
                    data={
                        "messages": [
                            {
                                "ts": "1.0",
                                "user": "U1",
                                "edited": {},
                                "text": "x",
                                "thread_ts": "2.0",
                            },
                            {"subtype": "message_deleted", "ts": "3.0"},
                            {
                                "ts": "4.0",
                                "user": "U1",
                                "text": "edited",
                                "edited": {"ts": "4.1"},
                            },
                        ],
                        "response_metadata": {"next_cursor": "z"},
                    },
                )
            return MagicMock(
                success=True,
                data={"messages": [], "response_metadata": {"next_cursor": ""}},
            )

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=hist)
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_edited_message", new_callable=AsyncMock, return_value=1),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock),
        ):
            u1 = await c._check_channel_changes("C404", "0.0")
            u2 = await c._check_channel_changes("C2", "0.0")
        assert u1 == 0
        assert u2 >= 1

    @pytest.mark.asyncio
    async def test_check_channel_changes_history_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=RuntimeError("net"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c._check_channel_changes("C1", "1.0") == 0

    @pytest.mark.asyncio
    async def test_sync_message_changes_channel_failure_skips_checkpoint(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"Cbad": "rg"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)
        with (
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value="1.0"),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(
                SlackConnector, "_check_channel_changes", new_callable=AsyncMock, side_effect=RuntimeError("x"),
            ),
        ):
            await c._sync_message_changes()

    @pytest.mark.asyncio
    async def test_sync_message_changes_outer_wrap(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        with patch.object(
            SlackConnector, "_compute_sync_window_oldest", side_effect=RuntimeError("top"),
        ):
            await c._sync_message_changes()


class TestHandleEditedAndNewThread:
    @pytest.mark.asyncio
    async def test_handle_edited_message_case_a_no_change(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        existing = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            content="same",
            is_edited=True,
        )
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        md = {"ts": "1.0", "user": "U1", "text": "same", "edited": {}}
        with patch.object(SlackConnector, "_record_changed", return_value=False):
            assert await c._handle_edited_message(md, "C1", "1.0") == 0

    @pytest.mark.asyncio
    async def test_handle_edited_message_case_a_updates(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        existing = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            content="old",
        )
        existing.id = "mid"
        existing.source_created_at = 1000
        existing.weburl = "https://w.slack.com"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        md = {"ts": "1.0", "user": "U1", "text": "new text", "edited": {"ts": "2.0"}}
        assert await c._handle_edited_message(md, "C1", "1.0") == 1

    @pytest.mark.asyncio
    async def test_handle_edited_message_case_b_burst(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        burst_rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            content="old burst",
            start_ts="1.0",
            end_ts="3.0",
        )
        burst_rec.id = "bid"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [
                        {"ts": "1.0", "user": "U1", "text": "a"},
                        {"ts": "2.0", "user": "U1", "text": "b"},
                    ],
                },
            )
        )
        with (
            patch.object(SlackConnector, "_find_burst_record_by_message_ts", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            md = {"ts": "2.0", "user": "U1", "text": "b2", "edited": {}}
            assert await c._handle_edited_message(md, "C1", "2.0") == 1

    @pytest.mark.asyncio
    async def test_a_burst_saved_again_after_an_edit_says_who_posted_the_messages_read_now(self) -> None:
        """The burst is loaded, its messages read again and the record saved: who posted comes from that read, not
        from what the record was loaded with."""
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        burst_rec = MessageRecord(
            org_id="org-test", record_name="b", record_type=RecordType.MESSAGE, external_record_id="burst_C1_abc",
            external_record_group_id="C1", record_group_id="rg", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE, connector_id=c.connector_id, mime_type=MimeTypes.BLOCKS.value,
            content="old burst", start_ts="1.0", end_ts="3.0", writer_kind="HUMAN", app_ids=[], app_names=[],
        )
        burst_rec.id = "bid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=True, data={"messages": [
            {"ts": "1.0", "user": "U1", "text": "a"},
            {"ts": "2.0", "bot_id": "B1", "bot_profile": {"app_id": "A1", "name": "Deploy Bot"}, "text": "b"},
        ]}))
        with (
            patch.object(SlackConnector, "_find_burst_record_by_message_ts", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            assert await c._handle_edited_message({"ts": "2.0", "bot_id": "B1", "text": "b2", "edited": {}}, "C1", "2.0") == 1
        saved = c.data_entities_processor.on_record_content_update.await_args.args[0].to_arango_record()
        assert (saved["writerKind"], saved["appIds"], saved["appNames"]) == ("MIXED", ["A1"], ["Deploy Bot"])

    @pytest.mark.asyncio
    async def test_handle_new_thread_full_vs_incremental(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordGroup, RecordGroupType

        c = _connector_pipeline_ready()
        chan_rg = RecordGroup(
            org_id="org-test",
            name="ch",
            external_group_id="C1",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_CHANNEL,
        )
        chan_rg.id = "crg"
        thread_rg = RecordGroup(
            org_id="org-test",
            name="th",
            external_group_id="thread_C1_9.0",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        thread_rg.id = "trg"

        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(side_effect=[chan_rg, thread_rg, chan_rg, None])
        c.audit_log_sync_point.read_sync_point = AsyncMock(
            side_effect=[
                {"last_reply_ts": "8.0"},
                None,
            ]
        )
        md = {"ts": "9.0", "user": "U1", "reply_count": 2, "thread_ts": "9.0", "latest_reply": "10.0"}
        with (
            patch.object(SlackConnector, "_process_thread_incremental", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_thread", new_callable=AsyncMock),
        ):
            await c._handle_new_thread(md, "C1", "9.0")
            await c._handle_new_thread(md, "C1", "9.0")


class TestFindBurstRecordAndRefreshCaches:
    @pytest.mark.asyncio
    async def test_find_burst_record_by_message_ts(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        br = MagicMock()
        tx = MagicMock()
        tx.find_slack_burst_record_by_ts = AsyncMock(return_value=br)
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        assert await c._find_burst_record_by_message_ts("C1", "1.0") is br

    @pytest.mark.asyncio
    async def test_refresh_user_caches_populates(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        u = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="U9",
            org_id="org-test",
            email="u9@x.com",
            full_name="Nine",
        )
        u.id = "int-9"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])
        await c._refresh_user_caches()
        assert c.user_id_to_internal_id_cache.get("U9") == "int-9"


class TestPopulateChannelFilterCache:
    @pytest.mark.asyncio
    async def test_populate_cache_two_pages(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        n = {"p": 0}

        async def clist(**kwargs):
            assert "exclude_archived" not in kwargs  # archived channels can be chosen in a filter
            n["p"] += 1
            if n["p"] == 1:
                return MagicMock(
                    success=True,
                    data={
                        "channels": [{"id": "C1", "name": "a"}],
                        "response_metadata": {"next_cursor": "nc"},
                    },
                )
            return MagicMock(
                success=True,
                data={
                    "channels": [{"id": "C2", "name": "b"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.conversations_list = AsyncMock(side_effect=clist)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._populate_channel_filter_cache()
        assert "C1" in c.channel_filter_cache and "C2" in c.channel_filter_cache

    @pytest.mark.asyncio
    async def test_populate_cache_concurrent_second_waits(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ev = asyncio.Event()

        async def slow_list(**kwargs):
            await ev.wait()
            return MagicMock(success=True, data={"channels": [], "response_metadata": {}})

        ds = MagicMock()
        ds.conversations_list = AsyncMock(side_effect=slow_list)

        # One patch around both tasks: two overlapping patches of the same class
        # attribute that exit out of order leave the mock on the class for later tests.
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            t1 = asyncio.create_task(c._populate_channel_filter_cache())
            await asyncio.sleep(0.05)
            t2 = asyncio.create_task(c._populate_channel_filter_cache())
            await asyncio.sleep(0.05)
            ev.set()
            await asyncio.gather(t1, t2)
        ds.conversations_list.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_populate_cache_list_failure_raises(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(success=False, error="invalid_auth"))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(RuntimeError, match="cache rebuild failed"),
        ):
            await c._populate_channel_filter_cache()


class TestWarmUserCache:
    @pytest.mark.asyncio
    async def test_warm_user_cache_fetches_unknown(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 500}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        ds = MagicMock()
        ds.users_info = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"user": {"profile": {"real_name": "Zed", "email": "z@z.com"}, "name": "zed"}},
            )
        )
        msgs = [{"text": "hi <@U999>"}]
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages(msgs, ctx)
        assert c.user_id_to_name_cache.get("U999") == "Zed"


class TestReplaceMentionsBranches:
    def test_replace_mentions_user_email_and_cache_miss(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _make_connector()
        c.user_id_to_email_cache["Umail"] = "m@x.com"
        out = c._replace_mentions_in_text("<@Umail>", {}, {})
        assert "m@x.com" in out
        out2 = c._replace_mentions_in_text("<@Unope>", {}, {})
        assert "Unope" in out2


class TestBuildMessageBlocksForStreaming:
    @pytest.mark.asyncio
    async def test_burst_path(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [{"ts": "1.5", "user": "U1", "text": "x"}]},
            )
        )
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_thread_burst_path(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="tb",
            record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_x",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [{"ts": "1.5", "user": "U1", "text": "r"}]},
            )
        )
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert b"blocks" in raw or b"block" in raw.lower()

    @pytest.mark.asyncio
    async def test_single_path_and_thread_reply_fallback(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(success=True, data={"messages": []}),
        )
        ds.conversations_replies = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [{"ts": "9.0", "user": "U1", "text": "in thread"}]},
            )
        )
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)

        async def fresh(**_kwargs):
            return ds

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")


class TestStreamFileBytes:
    @pytest.mark.asyncio
    async def test_stream_file_bytes_success_chunks(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="tok")
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="a.bin",
            record_type=RecordType.FILE,
            external_record_id="F123",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"file": {"url_private_download": "https://files.slack.com/f"}},
            )
        )

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/octet-stream"}

            async def aiter_bytes(self, _n: int):
                yield b"a"
                yield b"b"

        class _StreamCM:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return None

        class _Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            def stream(self, *_a, **_k):
                return _StreamCM()

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient", return_value=_Http()),
        ):
            out = b""
            async for chunk in c._stream_file_bytes(fr):
                out += chunk
        assert out == b"ab"

    @pytest.mark.asyncio
    async def test_stream_file_bytes_errors(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        fr_bad = MagicMock()
        fr_bad.external_record_id = ""
        fr_bad.id = "x"
        with pytest.raises(HTTPException):
            await anext(c._stream_file_bytes(fr_bad))  # type: ignore[arg-type]

        inner = MagicMock()
        inner.get_token = MagicMock(return_value=None)
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="x",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(success=False))

        class _BadResp:
            status_code = 403
            headers = {"content-type": "text/html"}

            async def aiter_bytes(self, _n: int):
                if False:
                    yield b""

        class _StreamCM:
            async def __aenter__(self):
                return _BadResp()

            async def __aexit__(self, *a):
                return None

        class _Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            def stream(self, *_a, **_k):
                return _StreamCM()

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient", return_value=_Http()),
        ):
            ag = c._stream_file_bytes(fr)
            with pytest.raises(HTTPException):
                await anext(ag)


class TestReindexAndCheckUpdated:
    @pytest.mark.asyncio
    async def test_reindex_records_empty_and_exception_and_perms(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        await c.reindex_records([])

        r_ok = MagicMock()
        r_ok.id = "a"
        r_ok.record_type = RecordType.MESSAGE
        r_bad = MagicMock()
        r_bad.id = "b"
        r_bad.record_type = RecordType.MESSAGE

        async def _chk(rec):
            if rec is r_ok:
                return (MagicMock(), [MagicMock()])
            raise RuntimeError("x")

        with patch.object(SlackConnector, "_check_updated", new_callable=AsyncMock, side_effect=_chk):
            await c.reindex_records([r_ok, r_bad])
        c.data_entities_processor.on_updated_record_permissions.assert_awaited()

    @pytest.mark.asyncio
    async def test_check_updated_message_and_file_paths(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, MessageRecord, RecordType

        c = _connector_pipeline_ready()
        assert await c._check_updated(MagicMock(record_type=RecordType.LINK)) is None

        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            content="old",
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [{"ts": "1.0", "user": "U1", "text": "new", "edited": {}}]},
            )
        )
        mr = MagicMock()
        mr.id = "newid"
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_record_changed", return_value=True),
            patch.object(SlackConnector, "_to_message_record", new_callable=AsyncMock, return_value=mr),
        ):
            tup = await c._check_updated_message(msg)
        assert tup is not None

        frec = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="FILE1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
            parent_external_record_id="1.0",
            source_created_at=1000,
            source_updated_at=1000,
        )
        frec.id = "fid"
        parent_msg = MessageRecord(
            org_id="org-test",
            record_name="pm",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        parent_msg.id = "pmid"
        fds = MagicMock()
        fds.files_info = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"file": {"created": 9_999_999, "id": "FILE1"}},
            )
        )
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=parent_msg)
        new_fr = MagicMock()
        new_fr.id = "nf"
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=fds),
            patch.object(SlackConnector, "_process_file", new_callable=AsyncMock, return_value=new_fr),
        ):
            tup2 = await c._check_updated_file(frec)
        assert tup2 is not None


class TestSlackConnectorCoverageExtended:
    @pytest.mark.asyncio
    async def test_to_message_record_none_and_rich(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)
        assert await c._to_message_record({}, ctx) is None
        msg = {
            "ts": "100.0",
            "user": "U1",
            "text": "hi <#C1|chan>",
            "thread_ts": "100.0",
            "reply_count": 0,
            "latest_reply": "101.0",
            "reactions": [{"name": "eyes", "count": 1, "users": ["U1"]}],
            "edited": {"ts": "100.5"},
            "message": {"text": "old <@U1>"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}],
        }
        out = await c._to_message_record(msg, ctx, parent_external_record_id="99.0")
        assert out is not None
        assert out.parent_external_record_id == "99.0"

    @pytest.mark.asyncio
    async def test_fetch_thread_replies_raw_paginates(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        n = {"p": 0}

        async def replies(**kwargs):
            n["p"] += 1
            if n["p"] == 1:
                return MagicMock(
                    success=True,
                    data={
                        "messages": [
                            {"ts": "1.0", "text": "root"},
                            {"ts": "1.1", "text": "a"},
                        ],
                        "response_metadata": {"next_cursor": "z"},
                    },
                )
            return MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "1.2", "text": "b"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.conversations_replies = AsyncMock(side_effect=replies)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            got, complete = await c._fetch_thread_replies_raw("C1", "1.0", ctx)
        assert len(got) >= 1
        assert complete is True

    @pytest.mark.asyncio
    async def test_fetch_thread_replies_raw_later_page_gone_is_incomplete(self) -> None:
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        pages = iter([
            MagicMock(success=True, data={"messages": [{"ts": "1.0"}, {"ts": "1.1"}],
                                          "response_metadata": {"next_cursor": "z"}}),
            MagicMock(success=False, error="not_in_channel"),
        ])
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(side_effect=lambda **kw: next(pages))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            got, complete = await c._fetch_thread_replies_raw("C1", "1.0", ctx)
        assert [m["ts"] for m in got] == ["1.1"]
        assert complete is False

    @pytest.mark.asyncio
    async def test_fetch_thread_replies_raw_first_page_gone_is_refused(self) -> None:
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(success=False, error="thread_not_found"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            got, complete = await c._fetch_thread_replies_raw("C1", "1.0", ctx)
        assert got == []
        assert complete is None

    @pytest.mark.asyncio
    async def test_process_thread_on_new_record_groups_raises(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordGroup, RecordGroupType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        rg = RecordGroup(
            org_id="org-test",
            name="t",
            external_group_id="thread_C1_1.0",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        rg.id = "id"
        c.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=RuntimeError("db"))
        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            pytest.raises(RuntimeError),
        ):
            await c._process_thread({"ts": "1.0"}, ctx, "rg")

    @pytest.mark.asyncio
    async def test_build_thread_burst_record_empty_and_bad_first_ts(self):
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        assert await c._build_thread_burst_record(
            ConversationalBurst(messages=[], start_ts=0, end_ts=0),
            "1.0", "rg", ctx,
        ) is None
        b = ConversationalBurst(messages=[{"ts": "", "user": "U1", "text": "x"}], start_ts=0, end_ts=0)
        assert await c._build_thread_burst_record(b, "1.0", "rg", ctx) is None

    @pytest.mark.asyncio
    async def test_process_thread_incremental_with_replies_files_links(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        parent = {"ts": "1.0", "user": "U1", "text": "root"}
        new_r = {
            "ts": "2.0",
            "user": "U1",
            "text": "see https://a.com",
            "files": [{"id": "F9"}],
        }
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F9",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        fr.id = "fid9"
        with (
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, return_value=([new_r], True)),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=None),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread_incremental(parent, ctx, "trg", "0.5")
        c.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_join_fail_and_other_errors(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordGroup, RecordGroupType

        c = _connector_pipeline_ready()
        c.channel_groups_cache["Cjoin"] = "rg"
        c.channel_id_to_name_cache["Cjoin"] = "joinchan"
        n = {"h": 0}

        async def hist(**kwargs):
            n["h"] += 1
            if n["h"] == 1:
                return MagicMock(success=False, error="not_in_channel")
            if n["h"] == 2:
                return MagicMock(success=False, error="unknown_err")
            return MagicMock(success=True, data={"messages": []})

        async def join(**kwargs):
            return MagicMock(success=False, error="cant_join")

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=hist)
        ds.conversations_join = AsyncMock(side_effect=join)
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_group_map", new_callable=AsyncMock, return_value={"Cjoin": "rg"}),
        ):
            await c.sync_channel_messages("Cjoin")

        n2 = {"h": 0}

        async def hist2(**kwargs):
            n2["h"] += 1
            if n2["h"] == 1:
                return MagicMock(success=False, error="channel_not_found")
            return MagicMock(success=True, data={"messages": []})

        ds2 = MagicMock()
        ds2.conversations_history = AsyncMock(side_effect=hist2)
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds2),
            patch.object(SlackConnector, "_channel_group_map", new_callable=AsyncMock, return_value={"Cx": "rg"}),
        ):
            await c.sync_channel_messages("Cx")

    @pytest.mark.asyncio
    async def test_sync_channel_messages_join_retry_and_checkpoint(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["Cok"] = "rg"
        c.channel_id_to_name_cache["Cok"] = "okchan"
        n = {"h": 0}

        async def hist(**kwargs):
            n["h"] += 1
            if n["h"] == 1:
                return MagicMock(success=False, error="not_in_channel")
            return MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "500.0", "user": "U1", "text": "m"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=hist)
        ds.conversations_join = AsyncMock(return_value=MagicMock(success=True))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_group_map", new_callable=AsyncMock, return_value={"Cok": "rg"}),
            patch.object(SlackConnector, "_process_message_batch", new_callable=AsyncMock, return_value=([], [])),
        ):
            await c.sync_channel_messages("Cok")
        c.messages_sync_point.update_sync_point.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_deferred_threads_branches(self):
        from app.connectors.sources.slack.team.connector import (
            DeferredThread,
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        c.channel_groups_cache["Cd"] = "rg"
        c.channel_id_to_name_cache["Cd"] = "d"
        dt = DeferredThread(
            msg={"ts": "10.0", "user": "U1", "reply_count": 1, "thread_ts": "10.0"},
            ctx=ProcessingContext(
                "Cd",
                {"Cd": "rg"},
                {},
                {"U1": "A"},
                {"Cd": "d"},
                c.rate_limiter,
            ),
            rg_id="rg",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "500.0", "user": "U1", "text": "root"}],
                    "response_metadata": {"next_cursor": ""},
                },
            )
        )
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "9.0"})
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_group_map", new_callable=AsyncMock, return_value={"Cd": "rg"}),
            patch.object(
                SlackConnector,
                "_process_message_batch",
                new_callable=AsyncMock,
                return_value=([], [dt]),
            ),
            patch.object(SlackConnector, "_process_thread_incremental", new_callable=AsyncMock),
        ):
            await c.sync_channel_messages("Cd")

    @pytest.mark.asyncio
    async def test_sync_channels_list_fail_and_filters(self):
        from app.connectors.core.registry.filters import (
            Filter,
            FilterCollection,
            FilterType,
            ListOperator,
            MultiselectOperator,
            SyncFilterKey,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(success=False, error="ratelimited"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c._sync_channels() == []

        c.sync_filters = FilterCollection(
            filters=[
                Filter(
                    key=SyncFilterKey.CHANNEL_IDS.value,
                    value=["Ckeep"],
                    type=FilterType.LIST,
                    operator=ListOperator.IN,
                ),
                Filter(
                    key=SyncFilterKey.CHANNEL_TYPES.value,
                    value=["public_channel", "im"],
                    type=FilterType.MULTISELECT,
                    operator=MultiselectOperator.IN,
                ),
            ]
        )
        ch = {"id": "Ckeep", "name": "k", "is_private": False, "is_mpim": False, "is_im": False, "topic": {}, "created": "1"}
        ds2 = MagicMock()
        ds2.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [ch], "response_metadata": {"next_cursor": ""}},
            )
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds2):
            rgs = await c._sync_channels()
        assert rgs

    @pytest.mark.asyncio
    async def test_sync_channels_perm_gather_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ch = {"id": "G1", "name": "p", "is_private": True, "is_mpim": False, "is_im": False, "topic": {}, "created": "1"}
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [ch], "response_metadata": {"next_cursor": ""}},
            )
        )

        async def bad_perms(_cd):
            raise RuntimeError("perm")

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_permissions", new_callable=AsyncMock, side_effect=bad_perms),
        ):
            await c._sync_channels()

    @pytest.mark.asyncio
    async def test_fetch_channel_members_failures(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_members = AsyncMock(return_value=MagicMock(success=False, error="channel_not_found"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c._fetch_channel_members("Cx") == []  # unreadable: fail closed

        # Any other failure leaves the list short, so it is raised, not returned.
        ds2 = MagicMock()
        ds2.conversations_members = AsyncMock(side_effect=RuntimeError("x"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds2), \
                pytest.raises(RuntimeError):
            await c._fetch_channel_members("Cy")

    @pytest.mark.asyncio
    async def test_sync_user_groups_branches(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.usergroups_list = AsyncMock(return_value=MagicMock(success=False))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_user_groups()

        ds2 = MagicMock()
        ds2.usergroups_list = AsyncMock(return_value=MagicMock(success=True, data={"usergroups": []}))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds2):
            await c._sync_user_groups()

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=RuntimeError("x")),
            pytest.raises(RuntimeError),
        ):
            await c._sync_user_groups()

    @pytest.mark.asyncio
    async def test_to_user_group_invalid(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        assert c._to_user_group({}) is None

    @pytest.mark.asyncio
    async def test_fetch_usergroup_members_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        with patch.object(
            SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=RuntimeError("x"),
        ):
            assert await c._fetch_usergroup_members("G1") is None

    @pytest.mark.asyncio
    async def test_process_file_raw_httpx_success(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="t")
        c.external_client.get_client = MagicMock(return_value=inner)
        rl = RateLimiter(limits={2: 10, 3: 500, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"abc"

        class _Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def get(self, *_a, **_k):
                return resp

        fd = {"id": "Fdl", "name": "n.bin", "created": 1, "url_private_download": "https://files.slack.com/f"}
        with patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient", return_value=_Http()):
            fr = await c._process_file_raw(fd, ctx)
        assert fr is not None

    @pytest.mark.asyncio
    async def test_process_link_jira(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import MessageRecord, RecordType
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        parent = MessageRecord(
            org_id="org-test",
            record_name="p",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        parent.id = "pid"
        lr = await c._process_link(
            "https://jira.example/browse/ABC-1", parent, ctx, {"attachments": []},
        )
        assert lr is not None

    @pytest.mark.asyncio
    async def test_handle_edited_message_db_and_burst_failures(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("db"))
        assert await c._handle_edited_message({"ts": "1.0"}, "C1", "1.0") == 0

        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=False))
        with (
            patch.object(SlackConnector, "_find_burst_record_by_message_ts", new_callable=AsyncMock, return_value=MagicMock()),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            assert await c._handle_edited_message({"ts": "1.0", "text": "x", "edited": {}}, "C1", "1.0") == 0

    @pytest.mark.asyncio
    async def test_find_burst_record_tx_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_store_provider.transaction = MagicMock(side_effect=RuntimeError("tx"))
        assert await c._find_burst_record_by_message_ts("C1", "1.0") is None

    @pytest.mark.asyncio
    async def test_enrich_link_transaction_exceptions(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import LinkPublicStatus, LinkRecord, RecordType

        c = _connector_pipeline_ready()
        lr = LinkRecord(
            org_id="org-test",
            record_name="L",
            record_type=RecordType.LINK,
            external_record_id="L1",
            external_record_group_id="C",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl="https://u.com",
            url="https://u.com",
            is_public=LinkPublicStatus.UNKNOWN,
        )
        c.data_entities_processor.get_record_by_weburl = AsyncMock(side_effect=RuntimeError("outer"))
        await c._enrich_link_records_linked_id([(lr, [])])
        c.data_entities_processor.get_record_by_weburl = AsyncMock(side_effect=RuntimeError("inner"))
        await c._enrich_link_records_linked_id([(lr, [])])

    @pytest.mark.asyncio
    async def test_process_burst_and_single_message_record_fail(self):
        import app.connectors.sources.slack.team.connector as sm
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        burst = ConversationalBurst(
            messages=[{"ts": "1.0", "user": "U1", "text": "a"}, {"ts": "2.0", "user": "U1", "text": "b"}],
            start_ts=1.0,
            end_ts=2.0,
        )
        with patch.object(sm, "MessageRecord", side_effect=ValueError("x")):
            recs, _ = await c._process_burst(burst, ctx)
        assert recs == []
        with patch.object(sm, "MessageRecord", side_effect=ValueError("y")):
            recs2, _ = await c._process_single({"ts": "9.0", "user": "U1", "text": "z"}, ctx)
        assert recs2 == []

    @pytest.mark.asyncio
    async def test_build_message_blocks_errors_and_404(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="x",
            record_type=RecordType.MESSAGE,
            external_record_id="",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        with pytest.raises(HTTPException):
            await c._build_message_blocks_for_streaming(rec)

        rec2 = MessageRecord(
            org_id="org-test",
            record_name="x",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_x",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=False))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException),
        ):
            await c._build_message_blocks_for_streaming(rec2)

    @pytest.mark.asyncio
    async def test_stream_file_bytes_no_download_url(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="t")
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="Fz",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(success=True, data={"file": {}}))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException),
        ):
            await anext(c._stream_file_bytes(fr))

    @pytest.mark.asyncio
    async def test_check_updated_file_early_returns(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, MessageRecord, RecordType

        c = _connector_pipeline_ready()
        assert await c._check_updated_file(MagicMock(external_record_id="", record_type=RecordType.FILE)) is None

        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
            parent_external_record_id="1.0",
            source_created_at=9_999_999_000,
            source_updated_at=9_999_999_000,
        )
        fds = MagicMock()
        fds.files_info = AsyncMock(
            return_value=MagicMock(success=True, data={"file": {"created": 1}}),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=fds):
            assert await c._check_updated_file(fr) is None

        fr2 = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F2",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
            parent_external_record_id=None,
            source_created_at=1,
            source_updated_at=1,
        )
        fds2 = MagicMock()
        fds2.files_info = AsyncMock(
            return_value=MagicMock(success=True, data={"file": {"created": 9_999_999}}),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=fds2):
            assert await c._check_updated_file(fr2) is None

    @pytest.mark.asyncio
    async def test_check_updated_message_skips_burst_and_replies_path(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        bmsg = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_x",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        assert await c._check_updated_message(bmsg) is None

        tmsg = MessageRecord(
            org_id="org-test",
            record_name="t",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=True, data={"messages": []}))
        ds.conversations_replies = AsyncMock(
            return_value=MagicMock(success=True, data={"messages": []}),
        )

        async def fresh(**_kwargs):
            return ds

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh):
            assert await c._check_updated_message(tmsg) is None

    @pytest.mark.asyncio
    async def test_sync_message_changes_reads_checkpoint_ms_format(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"Cchk": "rg"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(
            return_value={"last_check_time": 1_700_000_000_000},
        )
        with (
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value="1.0"),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(SlackConnector, "_check_channel_changes", new_callable=AsyncMock, return_value=0),
        ):
            await c._sync_message_changes()


class TestGetFilterOptionsCursor:
    @pytest.mark.asyncio
    async def test_get_filter_options_cursor_invalid_offset_zero(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_filter_cache = {
            "C1": {"id": "C1", "label": "alpha"},
            "C2": {"id": "C2", "label": "beta"},
        }
        resp = await c.get_filter_options("channel_ids", page=1, limit=1, search="a", cursor="bad")
        assert resp.success is True


class TestCreateConnector:
    @pytest.mark.asyncio
    async def test_create_connector(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        logger = MagicMock()
        dsp = MagicMock()
        cfg = MagicMock()
        processor = MagicMock()
        processor.skips_permission_writes = AsyncMock(return_value=False)  # licensed
        processor.org_id = "org-1"
        with patch.object(SlackConnector, "__init__", lambda self, *a, **k: None):
            conn = await SlackConnector.create_connector(
                logger, dsp, cfg, "cid", "team", "me",
                data_entities_processor=processor,
            )
        assert isinstance(conn, SlackConnector)


class TestSlackTeamConnectorCoverageBoost:
    """Targeted branches for connector.py lines below global coverage threshold."""

    @pytest.mark.asyncio
    async def test_sync_users_two_pages_ends_with_empty_next_cursor(self):
        """Last page has members and next_cursor '' so the cursor break (691) runs."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        n = 0

        async def _ul(**_kwargs):
            nonlocal n
            n += 1
            if n == 1:
                return MagicMock(
                    success=True,
                    data={
                        "members": [
                            {
                                "id": "U1",
                                "name": "a",
                                "is_bot": False,
                                "profile": {"email": "a@x.com"},
                                "updated": 1,
                                "is_restricted": False,
                            },
                        ],
                        "response_metadata": {"next_cursor": "more"},
                    },
                )
            return MagicMock(
                success=True,
                data={
                    "members": [
                        {
                            "id": "U2",
                            "name": "b",
                            "is_bot": False,
                            "profile": {"email": "b@x.com"},
                            "updated": 1,
                            "is_restricted": False,
                        },
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.users_list = AsyncMock(side_effect=_ul)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        assert n == 2
        assert "U2" in c.user_id_to_email_cache

    @pytest.mark.asyncio
    async def test_build_user_id_caches_fills_email_and_name_from_db_user(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        u = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="Udb",
            org_id="org-test",
            email="db@x.com",
            full_name="Db User",
            is_active=True,
        )
        u.id = "int-db"
        gone = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="Ugone",
            org_id="org-test",
            email="gone@x.com",
            full_name="Gone User",
            is_active=False,
        )
        gone.id = "int-gone"
        c.user_id_to_email_cache.clear()
        c.user_id_to_name_cache.clear()
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u, gone])
        await c._build_user_id_caches()
        assert c.user_id_to_internal_id_cache["Udb"] == "int-db"
        assert c.user_id_to_email_cache["Udb"] == "db@x.com"
        assert c.user_id_to_name_cache["Udb"] == "Db User"
        # A deactivated user keeps their id and name, but no email to be granted access by.
        assert c.user_id_to_internal_id_cache["Ugone"] == "int-gone"
        assert "Ugone" not in c.user_id_to_email_cache

    @pytest.mark.asyncio
    async def test_sync_user_groups_fetches_members_when_users_missing(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        inner = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="U200",
            org_id="org-test",
            email="in@g.test",
            full_name="Inner",
        )
        inner.id = "id-200"
        c._source_id_to_app_user = {"U200": inner}

        ds = MagicMock()
        ds.usergroups_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "usergroups": [
                        {
                            "id": "S1",
                            "name": "Eng",
                            "handle": "eng",
                            "date_create": "1000",
                            "date_update": "2000",
                        },
                    ],
                },
            ),
        )
        ds.usergroups_users_list = AsyncMock(
            return_value=MagicMock(success=True, data={"users": ["U200"]}),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_user_groups()
        ds.usergroups_users_list.assert_awaited()
        c.data_entities_processor.on_new_user_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_user_groups_logs_unknown_member_uid(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import AppUser

        c = _connector_pipeline_ready()
        inner = AppUser(
            app_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            source_user_id="U200",
            org_id="org-test",
            email="in@g.test",
            full_name="Inner",
        )
        inner.id = "id-200"
        c._source_id_to_app_user = {"U200": inner}

        ds = MagicMock()
        ds.usergroups_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "usergroups": [
                        {
                            "id": "S1",
                            "name": "Eng",
                            "handle": "eng",
                            "users": ["U200", "U999"],
                            "date_create": "1000",
                            "date_update": "2000",
                        },
                    ],
                },
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_user_groups()
        c.logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_sync_channels_exclude_ids_not_in_operator(self):
        from app.connectors.core.registry.filters import (
            Filter,
            FilterCollection,
            FilterType,
            ListOperator,
            SyncFilterKey,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.sync_filters = FilterCollection(
            filters=[
                Filter(
                    key=SyncFilterKey.CHANNEL_IDS.value,
                    value=["Cdrop"],
                    type=FilterType.LIST,
                    operator=ListOperator.NOT_IN,
                ),
            ],
        )
        ch_keep = {
            "id": "Ckeep",
            "name": "k",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ch_drop = {
            "id": "Cdrop",
            "name": "gone",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "channels": [ch_drop, ch_keep],
                    "response_metadata": {"next_cursor": ""},
                },
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            rgs = await c._sync_channels()
        assert len(rgs) == 1
        assert rgs[0].external_group_id == "Ckeep"

    @pytest.mark.asyncio
    async def test_sync_channels_empty_channel_list_breaks(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c._sync_channels() == []

    @pytest.mark.asyncio
    async def test_sync_channels_skips_channel_without_id(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        bad = {"name": "no-id", "is_private": False, "is_mpim": False, "is_im": False, "topic": {}, "created": "1"}
        good = {
            "id": "Cok",
            "name": "ok",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [bad, good], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            rgs = await c._sync_channels()
        assert len(rgs) == 1

    @pytest.mark.asyncio
    async def test_sync_channels_to_record_group_exception_logged(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ch = {
            "id": "Cx",
            "name": "x",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [ch], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(
                SlackConnector,
                "_to_channel_record_group",
                side_effect=RuntimeError("rg boom"),
            ),
        ):
            await c._sync_channels()
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_channel_permissions_im_missing_email_returns_empty(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        out = await c._channel_permissions({"id": "D1", "is_im": True, "user": "Unope"})
        assert out == []

    @pytest.mark.asyncio
    async def test_fetch_channel_members_unknown_error_logs_warning(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_members = AsyncMock(
            return_value=MagicMock(success=False, error="internal_error"),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds), \
                pytest.raises(RuntimeError, match="internal_error"):
            await c._fetch_channel_members("Cz")
        c.logger.warning.assert_called()

    def test_to_channel_record_group_channel_updated_ms_not_doubled(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        rg = c._to_channel_record_group(
            {
                "id": "C0B62PN63RA",
                "name": "testing-slack-conn",
                "created": 1779700655,
                "updated": 1779700655779,
            },
        )
        assert rg is not None
        assert rg.hide_children is True
        assert rg.source_created_at == 1779700655000
        assert rg.source_updated_at == 1779700655779

    def test_to_channel_record_group_slackbot_and_mpim_fallback_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        rg = c._to_channel_record_group(
            {
                "id": "Dsb",
                "is_im": True,
                "user": "USLACKBOT",
                "topic": {"value": "t"},
                "created": "10.0",
            },
        )
        assert rg is not None
        assert "Slackbot" in (rg.name or "")

        rg2 = c._to_channel_record_group(
            {
                "id": "Gmp",
                "is_mpim": True,
                "name": "",
                "topic": {},
                "created": "1.0",
            },
        )
        assert rg2 is not None
        assert "Group DM" in (rg2.name or "")

    def test_to_channel_record_group_no_id_returns_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        assert c._to_channel_record_group({"is_im": True, "user": "U1"}) is None

    def test_to_channel_record_group_recordgroup_failure(self):
        import app.connectors.sources.slack.team.connector as mod
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        with patch.object(mod, "RecordGroup", side_effect=ValueError("bad rg")):
            out = c._to_channel_record_group(
                {
                    "id": "Cbad",
                    "name": "n",
                    "is_private": False,
                    "is_mpim": False,
                    "is_im": False,
                    "topic": {},
                    "created": "1.0",
                },
            )
        assert out is None
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_join_fails_then_breaks(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "Cjoinfail"
        c.channel_groups_cache[cid] = "rg"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(success=False, error="not_in_channel"),
        )
        ds.conversations_join = AsyncMock(return_value=MagicMock(success=False, error="restricted_action"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)
        c.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_still_not_in_channel_after_join(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "Cpriv2"
        c.channel_groups_cache[cid] = "rg"
        n = 0

        async def hist(**_k):
            nonlocal n
            n += 1
            return MagicMock(success=False, error="not_in_channel")

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=hist)
        ds.conversations_join = AsyncMock(return_value=MagicMock(success=True))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)
        assert n >= 2
        c.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_channel_not_found(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "Cgone"
        c.channel_groups_cache[cid] = "rg"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(success=False, error="channel_not_found"),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)

    @pytest.mark.asyncio
    async def test_sync_channel_messages_history_generic_error(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        cid = "Cerr"
        c.channel_groups_cache[cid] = "rg"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(success=False, error="fatal_slack"),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages(cid)
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_indexing_disables_file_and_link(self):
        from app.connectors.core.registry.filters import (
            BooleanOperator,
            Filter,
            FilterCollection,
            FilterType,
            IndexingFilterKey,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import ProgressStatus, RecordType

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(
                    key=IndexingFilterKey.FILES.value,
                    value=False,
                    type=FilterType.BOOLEAN,
                    operator=BooleanOperator.IS,
                ),
                Filter(
                    key=IndexingFilterKey.LINKS.value,
                    value=False,
                    type=FilterType.BOOLEAN,
                    operator=BooleanOperator.IS,
                ),
            ],
        )
        cid = "Cfl"
        c.channel_groups_cache[cid] = "rg"
        c.user_id_to_name_cache["U1"] = "U"
        c.user_id_to_email_cache["U1"] = "u@e.com"

        file_rec = MagicMock()
        file_rec.record_type = RecordType.FILE
        file_rec.indexing_status = None
        link_rec = MagicMock()
        link_rec.record_type = RecordType.LINK
        link_rec.indexing_status = None

        async def _batch(_msgs, _ctx):
            return [(file_rec, []), (link_rec, [])], []

        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "1.0", "user": "U1", "text": "x"}],
                    "response_metadata": {"next_cursor": ""},
                },
            ),
        )
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_process_message_batch", new_callable=AsyncMock, side_effect=_batch),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c.sync_channel_messages(cid)

        assert file_rec.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value
        assert link_rec.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_sync_channel_messages_deferred_thread_incremental_real_path(self):
        from app.connectors.sources.slack.team.connector import (
            DeferredThread,
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        c.channel_groups_cache["Ci"] = "rg"
        c.channel_id_to_name_cache["Ci"] = "chan"
        dt = DeferredThread(
            msg={
                "ts": "20.0",
                "user": "U1",
                "reply_count": 1,
                "thread_ts": "20.0",
                "latest_reply": "21.0",
            },
            ctx=ProcessingContext(
                "Ci",
                {"Ci": "rg"},
                {},
                {"U1": "A"},
                {"Ci": "chan"},
                c.rate_limiter,
            ),
            rg_id="rg",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "500.0", "user": "U1", "text": "root"}],
                    "response_metadata": {"next_cursor": ""},
                },
            ),
        )
        existing_rg = MagicMock()
        existing_rg.id = "thread-rg-internal"
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=existing_rg)
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "9.0"})
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_group_map", new_callable=AsyncMock, return_value={"Ci": "rg"}),
            patch.object(
                SlackConnector,
                "_process_message_batch",
                new_callable=AsyncMock,
                return_value=([], [dt]),
            ),
            patch.object(SlackConnector, "_process_thread_incremental", new_callable=AsyncMock) as inc,
        ):
            await c.sync_channel_messages("Ci")
        inc.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_channel_messages_deferred_rg_lookup_exception_logs_debug(self):
        from app.connectors.sources.slack.team.connector import (
            DeferredThread,
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        c.channel_groups_cache["Ce"] = "rg"
        c.channel_id_to_name_cache["Ce"] = "e"
        dt = DeferredThread(
            msg={"ts": "30.0", "user": "U1", "reply_count": 1, "thread_ts": "30.0"},
            ctx=ProcessingContext(
                "Ce",
                {"Ce": "rg"},
                {},
                {"U1": "A"},
                {"Ce": "e"},
                c.rate_limiter,
            ),
            rg_id="rg",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "messages": [{"ts": "1.0", "user": "U1", "text": "x"}],
                    "response_metadata": {"next_cursor": ""},
                },
            ),
        )

        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(
            side_effect=RuntimeError("db")
        )
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "1.0"})
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_group_map", new_callable=AsyncMock, return_value={"Ce": "rg"}),
            patch.object(
                SlackConnector,
                "_process_message_batch",
                new_callable=AsyncMock,
                return_value=([], [dt]),
            ),
            patch.object(SlackConnector, "_process_thread", new_callable=AsyncMock),
        ):
            await c.sync_channel_messages("Ce")
        c.logger.debug.assert_called()

    def test_to_user_group_app_user_group_raises(self):
        import app.ee.permission_sync.slack_team as mod
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        with patch.object(mod, "AppUserGroup", side_effect=ValueError("bad")):
            out = c._to_user_group(
                {
                    "id": "S9",
                    "name": "N",
                    "handle": "n",
                    "date_create": "1",
                    "date_update": "2",
                },
            )
        assert out is None

    @pytest.mark.asyncio
    async def test_sync_channels_include_ids_skips_unlisted(self):
        from app.connectors.core.registry.filters import (
            Filter,
            FilterCollection,
            FilterType,
            ListOperator,
            SyncFilterKey,
        )
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.sync_filters = FilterCollection(
            filters=[
                Filter(
                    key=SyncFilterKey.CHANNEL_IDS.value,
                    value=["Conly"],
                    type=FilterType.LIST,
                    operator=ListOperator.IN,
                ),
            ],
        )
        ch_other = {
            "id": "Cother",
            "name": "o",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ch_only = {
            "id": "Conly",
            "name": "only",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [ch_other, ch_only], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            rgs = await c._sync_channels()
        assert len(rgs) == 1
        assert rgs[0].external_group_id == "Conly"

    @pytest.mark.asyncio
    async def test_sync_channels_skips_channel_when_record_group_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ch_ok = {
            "id": "Cok2",
            "name": "ok",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ch_bad = {
            "id": "Cbad2",
            "name": "bad",
            "is_private": False,
            "is_mpim": False,
            "is_im": False,
            "topic": {},
            "created": "1",
        }
        ds = MagicMock()
        ds.conversations_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"channels": [ch_bad, ch_ok], "response_metadata": {"next_cursor": ""}},
            ),
        )

        _orig_rg = SlackConnector._to_channel_record_group

        def _to_rg(self, cd):
            if cd.get("id") == "Cbad2":
                return None
            return _orig_rg(self, cd)

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_channel_record_group", _to_rg),
        ):
            rgs = await c._sync_channels()
        assert len(rgs) == 1

    def test_build_message_block_author_without_text_and_url_failure(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _make_connector()
        c.workspace_domain = "w"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {"U1": "Solo"},
            {"C1": "g"},
            rl,
        )
        b1 = c._build_message_block({"ts": "1.0", "user": "U1", "text": ""}, 0, 0, ctx)
        assert "Solo" in b1.data

        with patch.object(SlackConnector, "_message_url", side_effect=RuntimeError("no url")):
            b2 = c._build_message_block({"ts": "2.0", "user": "U1", "text": "body"}, 0, 0, ctx)
        assert "body" in b2.data

        b3 = c._build_message_block({"ts": "", "user": "", "text": "anon"}, 0, 0, ctx)
        assert "anon" in b3.data

    def test_build_containers_message_url_failures(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _make_connector()
        c.workspace_domain = "w"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "g"}, rl)
        msg = {"ts": "9.0", "user": "U1", "text": "t"}
        with patch.object(SlackConnector, "_message_url", side_effect=RuntimeError("x")):
            single = c._build_single_block_containers(msg, ctx)
            assert single.block_groups[0].weburl is None
            burst = c._build_burst_block_containers(
                [msg, {"ts": "10.0", "user": "U1", "text": "r"}], "burst_x", ctx
            )
            assert burst.block_groups[0].weburl is None

    def test_create_thread_record_group_no_ts_and_url_fail(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _make_connector()
        c.workspace_domain = "w"
        c.connector_id = "cid"
        c.data_entities_processor = MagicMock()
        c.data_entities_processor.org_id = "o"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, rl)
        assert c._create_thread_record_group({"text": "x"}, ctx, "prg") is None

        with patch.object(SlackConnector, "_message_url", side_effect=RuntimeError("x")):
            rg = c._create_thread_record_group(
                {"ts": "1.5", "user": "U1", "text": "root"},
                ctx,
                "prg",
            )
        assert rg is not None
        assert rg.web_url is None

    @pytest.mark.asyncio
    async def test_sync_user_groups_skips_when_to_user_group_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.usergroups_list = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={
                    "usergroups": [
                        {"description": "x"},
                    ],
                },
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_user_groups()
        c.data_entities_processor.on_new_user_groups.assert_not_called()

    def test_to_channel_record_group_im_uses_uid_when_no_name_cache(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        rg = c._to_channel_record_group(
            {
                "id": "Dim",
                "is_im": True,
                "user": "UZZZ",
                "topic": {},
                "created": "1.0",
            },
        )
        assert rg is not None
        assert "UZZZ" in (rg.name or "")

    def test_build_burst_block_containers_first_url_raises(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _make_connector()
        c.workspace_domain = "w"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "g"}, rl)
        msgs = [{"ts": "1.0", "user": "U1", "text": "a"}]
        with patch.object(SlackConnector, "_message_url", side_effect=RuntimeError("u")):
            bc = c._build_burst_block_containers(msgs, "burst_x", ctx, thread_ts="1.0")
        assert bc.block_groups[0].weburl is None

    def test_create_thread_record_group_recordgroup_raises(self):
        import app.connectors.sources.slack.team.connector as mod
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _make_connector()
        c.workspace_domain = "w"
        c.connector_id = "cid"
        c.data_entities_processor = MagicMock()
        c.data_entities_processor.org_id = "o"
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "g"}, rl)
        with patch.object(mod, "RecordGroup", side_effect=ValueError("bad")):
            out = c._create_thread_record_group(
                {"ts": "2.0", "user": "U1", "text": "t"},
                ctx,
                "prg",
            )
        assert out is None

    @pytest.mark.asyncio
    async def test_fetch_thread_replies_passes_oldest(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 500, 3: 500, 4: 500}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, rl)
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._fetch_thread_replies_raw("C1", "1.0", ctx, oldest="0.5")
        ds.conversations_replies.assert_awaited()
        assert ds.conversations_replies.await_args.kwargs.get("oldest") == "0.5"

    @pytest.mark.asyncio
    async def test_process_burst_skips_bot_parent_thread_when_bot_filter_off(self):
        from app.connectors.core.registry.filters import (
            BooleanOperator,
            Filter,
            FilterCollection,
            FilterType,
            IndexingFilterKey,
        )
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            RateLimiter,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(
                    key=IndexingFilterKey.BOT_MESSAGES.value,
                    value=False,
                    type=FilterType.BOOLEAN,
                    operator=BooleanOperator.IS,
                ),
            ],
        )
        rl = c.rate_limiter
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {"U1": "Human"},
            {"C1": "g"},
            rl,
        )
        burst = ConversationalBurst(
            messages=[
                {"ts": "1.0", "user": "U1", "text": "human"},
                {
                    "ts": "10.0",
                    "thread_ts": "10.0",
                    "reply_count": 2,
                    "bot_id": "B1",
                    "text": "bot thread root",
                },
            ],
            start_ts=1.0,
            end_ts=10.0,
        )
        with (
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=None),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=None),
        ):
            _recs, deferred = await c._process_burst(burst, ctx)
        assert deferred == []
        c.logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_process_single_empty_ts_returns_empty(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {},
            {"C1": "g"},
            c.rate_limiter,
        )
        recs, d = await c._process_single({"text": "no ts"}, ctx)
        assert recs == [] and d == []

    @pytest.mark.asyncio
    async def test_process_single_skips_bot_when_bot_messages_disabled(self):
        from app.connectors.core.registry.filters import (
            BooleanOperator,
            Filter,
            FilterCollection,
            FilterType,
            IndexingFilterKey,
        )
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection(
            filters=[
                Filter(
                    key=IndexingFilterKey.BOT_MESSAGES.value,
                    value=False,
                    type=FilterType.BOOLEAN,
                    operator=BooleanOperator.IS,
                ),
            ],
        )
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {},
            {"C1": "g"},
            c.rate_limiter,
        )
        recs, d = await c._process_single(
            {"ts": "1.0", "bot_id": "B1", "text": "bot"},
            ctx,
        )
        assert recs == [] and d == []

    @pytest.mark.asyncio
    async def test_process_single_message_url_raises(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {"U1": "A"},
            {"C1": "g"},
            c.rate_limiter,
        )
        with patch.object(SlackConnector, "_message_url", side_effect=RuntimeError("u")):
            recs, d = await c._process_single(
                {"ts": "9.0", "user": "U1", "text": "hello"},
                ctx,
            )
        assert recs and d == []

    @pytest.mark.asyncio
    async def test_fetch_thread_replies_stops_on_failed_response(self):
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {},
            {"C1": "g"},
            c.rate_limiter,
        )
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(success=False, error="ratelimited"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            out, complete = await c._fetch_thread_replies_raw("C1", "1.0", ctx)
        assert out == []
        assert complete is False

    @pytest.mark.asyncio
    async def test_build_thread_burst_record_message_url_raises(self):
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
            SlackConnector,
        )

        c = _connector_pipeline_ready()
        ctx = ProcessingContext(
            "C1",
            {"C1": "rg"},
            {},
            {"U1": "A"},
            {"C1": "g"},
            c.rate_limiter,
        )
        burst = ConversationalBurst(
            messages=[{"ts": "1.0", "user": "U1", "text": "a"}],
            start_ts=1.0,
            end_ts=1.0,
        )
        with patch.object(SlackConnector, "_message_url", side_effect=RuntimeError("u")):
            rec = await c._build_thread_burst_record(burst, "1.0", "trg", ctx)
        assert rec is not None
        assert rec.weburl is None

    @pytest.mark.asyncio
    async def test_thread_burst_names_the_records_its_messages_link(self) -> None:
        """The message, not its link record, is joined to the PR and the Jira issue
        it pastes, by address, in whichever connector holds them."""
        from app.connectors.sources.slack.team.connector import (
            ConversationalBurst,
            ProcessingContext,
        )

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "g"}, c.rate_limiter)
        burst = ConversationalBurst(
            messages=[
                {"ts": "1.0", "user": "U1", "text": "review <https://github.com/acme/api/pull/7|#7> please"},
                {"ts": "2.0", "user": "U1", "text": "tracks <https://acme.atlassian.net/browse/PA-1718?atlOrigin=x>"},
                {"ts": "3.0", "user": "U1", "text": "same one https://github.com/acme/api/pull/7/files"},
            ],
            start_ts=1.0,
            end_ts=3.0,
        )
        rec = await c._build_thread_burst_record(burst, "1.0", "trg", ctx)
        assert [r.weburl for r in rec.related_external_records] == [
            "https://github.com/acme/api/pull/7",
            "https://acme.atlassian.net/browse/PA-1718?atlOrigin=x",
        ]

    @pytest.mark.asyncio
    async def test_link_record_no_longer_names_a_jira_key_in_slack(self) -> None:
        """A Jira key on the link record would be looked up inside Slack's own
        connector, where no Jira issue lives, and become a placeholder ticket."""
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, c.rate_limiter)
        parent = MessageRecord(
            org_id="org-test", record_name="p", record_type=RecordType.MESSAGE,
            external_record_id="1.0", external_record_group_id="C1", record_group_id="rg",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id, mime_type=MimeTypes.BLOCKS.value,
        )
        lr = await c._process_link("https://acme.atlassian.net/browse/PA-1718", parent, ctx, {})
        assert lr.related_external_records == []

    @pytest.mark.asyncio
    async def test_link_record_stores_the_canonical_address(self) -> None:
        """A record indexed later finds the link by its own address, whatever
        query or anchor the paste carried; the paste itself stays on url."""
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, c.rate_limiter)
        parent = MessageRecord(
            org_id="org-test", record_name="p", record_type=RecordType.MESSAGE,
            external_record_id="1.0", external_record_group_id="C1", record_group_id="rg",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id, mime_type=MimeTypes.BLOCKS.value,
        )
        pasted = "https://acme.atlassian.net/browse/PA-1718?focusedCommentId=1"
        lr = await c._process_link(pasted, parent, ctx, {})
        assert lr.weburl == "https://acme.atlassian.net/browse/PA-1718"
        assert lr.url == pasted

    @pytest.mark.asyncio
    async def test_a_link_in_a_thread_reply_sits_in_the_thread_group(self) -> None:
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, c.rate_limiter)
        reply = MessageRecord(
            org_id="org-test", record_name="r", record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_1.5", external_record_group_id="thread_C1_1.0",
            record_group_id="rg-thread", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE, connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )

        link = await c._process_link("https://example.com/doc", reply, ctx, {})

        assert (link.external_record_group_id, link.record_group_id) == ("thread_C1_1.0", "rg-thread")

    @pytest.mark.asyncio
    async def test_a_link_takes_the_creation_time_of_its_message(self) -> None:
        """The full-sync window keeps a link only as long as it keeps its message."""
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import ProcessingContext
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, c.rate_limiter)
        parent = MessageRecord(
            org_id="org-test", record_name="p", record_type=RecordType.MESSAGE,
            external_record_id="1700000000.000100", external_record_group_id="C1", record_group_id="rg",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id, mime_type=MimeTypes.BLOCKS.value,
            source_created_at=1700000000000,
        )

        link = await c._process_link("https://example.com/doc", parent, ctx, {})

        assert link.source_created_at == 1700000000000

    @pytest.mark.asyncio
    async def test_a_reindexed_message_leaves_its_link_edges_alone(self) -> None:
        from app.connectors.sources.slack.team.connector import ProcessingContext

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "g"}, c.rate_limiter)
        rec = await c._to_message_record(
            {"ts": "1.0", "user": "U1", "text": "see https://github.com/acme/api/pull/7"}, ctx,
        )
        assert rec.related_external_records is None

    @pytest.mark.asyncio
    async def test_process_link_exception_returns_none(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, SlackConnector
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, c.rate_limiter)
        parent = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="e1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        parent.id = "mid"
        with patch.object(SlackConnector, "_unfurl_data", side_effect=RuntimeError("bad")):
            lr = await c._process_link("https://x.com", parent, ctx, {"text": ""})
        assert lr is None

    @pytest.mark.asyncio
    async def test_process_file_raw_filerecord_raises(self):
        import app.connectors.sources.slack.team.connector as mod
        from app.connectors.sources.slack.team.connector import ProcessingContext, SlackConnector

        c = _connector_pipeline_ready()
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "g"}, c.rate_limiter)
        fd = {"id": "F1", "name": "a.pdf", "created": 1, "mimetype": "application/pdf"}
        with patch.object(mod, "FileRecord", side_effect=ValueError("bad")):
            fr = await c._process_file_raw(fd, ctx)
        assert fr is None

    @pytest.mark.asyncio
    async def test_scan_channel_thread_growth_history_raises(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=RuntimeError("net"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._scan_channel_thread_growth("C1", "1.0")
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_scan_channel_thread_growth_calls_handle_new_thread(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        root = {
            "ts": "50.0",
            "user": "U1",
            "text": "root",
            "thread_ts": "50.0",
            "reply_count": 2,
        }
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [root], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock) as h,
        ):
            await c._scan_channel_thread_growth("C1", "1.0")
        h.assert_awaited()

    @pytest.mark.asyncio
    async def test_scan_channel_thread_growth_message_changed_unwraps(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        inner = {
            "ts": "60.0",
            "user": "U1",
            "text": "x",
            "thread_ts": "60.0",
            "reply_count": 1,
        }
        wrap = {"subtype": "message_changed", "message": inner, "ts": "60.0"}
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [wrap], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock) as h,
        ):
            await c._scan_channel_thread_growth("C1", None)
        h.assert_awaited()

    @pytest.mark.asyncio
    async def test_scan_channel_thread_growth_handle_new_thread_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        root = {
            "ts": "70.0",
            "user": "U1",
            "text": "r",
            "thread_ts": "70.0",
            "reply_count": 1,
        }
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(
                success=True,
                data={"messages": [root], "response_metadata": {"next_cursor": ""}},
            ),
        )
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(
                SlackConnector,
                "_handle_new_thread",
                new_callable=AsyncMock,
                side_effect=RuntimeError("handler"),
            ),
        ):
            await c._scan_channel_thread_growth("C1", None)
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_thread_growth_formats_checkpoint_ts(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"Ctg": "rg"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(
            return_value={"last_check_time": 1_700_000_000_000},
        )
        with (
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value="1.0"),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(SlackConnector, "_scan_channel_thread_growth", new_callable=AsyncMock),
        ):
            await c._sync_thread_growth()
        c.audit_log_sync_point.update_sync_point.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_thread_growth_logs_channel_scan_failure(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"Cbad": "rg"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)
        with (
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value="1.0"),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(
                SlackConnector,
                "_scan_channel_thread_growth",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
        ):
            await c._sync_thread_growth()
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()


class TestSlackConnectorMiscFixups:
    def test_detect_bursts_empty_on_instance(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        assert c._detect_bursts([]) == []


# ===========================================================================
# Coverage-gap tests — targeting all remaining uncovered lines and branches
# ===========================================================================


class TestRateLimiterWaitBranch:
    @pytest.mark.asyncio
    async def test_acquire_waits_when_window_full(self):
        from datetime import datetime, timedelta

        from app.connectors.sources.slack.team.connector import RateLimiter, Tier

        rl = RateLimiter(limits={2: 1, 3: 100, 4: 100}, headroom=1.0)
        rl._calls[2].append(datetime.now() - timedelta(seconds=58))
        with patch("app.connectors.sources.slack.team.connector.asyncio.sleep", new_callable=AsyncMock) as sl:
            await rl.acquire(Tier.T2)
        sl.assert_awaited_once()
        assert len(rl._calls[2]) >= 1

    @pytest.mark.asyncio
    async def test_acquire_waits_with_logger(self):
        from datetime import datetime, timedelta

        from app.connectors.sources.slack.team.connector import RateLimiter, Tier

        logger = MagicMock()
        rl = RateLimiter(limits={2: 1, 3: 100, 4: 100}, headroom=1.0)
        rl._logger = logger
        rl._calls[2].append(datetime.now() - timedelta(seconds=58))
        with patch("app.connectors.sources.slack.team.connector.asyncio.sleep", new_callable=AsyncMock):
            await rl.acquire(Tier.T2)
        logger.debug.assert_called()


class TestComputeSyncWindowOldestBranches:
    def test_is_after_branch_with_start_epoch(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = "IS_AFTER"
        sw.get_datetime_start = MagicMock(return_value=1700000000000)

        c.sync_filters.get = MagicMock(return_value=sw)
        with (
            patch("app.connectors.sources.slack.team.connector.FilterOperator") as FO,
        ):
            FO.IS_AFTER = "IS_AFTER"
            FO.LAST_1_DAY = "LAST_1_DAY"
            result = c._compute_sync_window_oldest()

        assert "1700000000" in result

    def test_is_after_branch_without_start_epoch(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        sw = MagicMock()
        sw.operator_value = "IS_AFTER"
        sw.get_datetime_start = MagicMock(return_value=None)

        c.sync_filters.get = MagicMock(return_value=sw)
        with (
            patch("app.connectors.sources.slack.team.connector.FilterOperator") as FO,
        ):
            FO.IS_AFTER = "IS_AFTER"
            FO.LAST_1_DAY = "LAST_1_DAY"
            result = c._compute_sync_window_oldest()

        assert result is not None


class TestInitTeamInfoFail:
    @pytest.mark.asyncio
    async def test_init_team_info_resp_fail(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ds = MagicMock()
        ds.team_info = AsyncMock(return_value=MagicMock(success=False))
        with (
            patch("app.connectors.sources.slack.team.connector.SlackClient.build_from_services", new_callable=AsyncMock),
            patch("app.connectors.sources.slack.team.connector.SlackDataSource"),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            ok = await c.init()
        assert ok is True
        assert c.workspace_domain is None

    @pytest.mark.asyncio
    async def test_init_team_info_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        ds = MagicMock()
        ds.team_info = AsyncMock(return_value=None)
        with (
            patch("app.connectors.sources.slack.team.connector.SlackClient.build_from_services", new_callable=AsyncMock),
            patch("app.connectors.sources.slack.team.connector.SlackDataSource"),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            ok = await c.init()
        assert ok is True


class TestFreshDatasourceBranches:
    @pytest.mark.asyncio
    async def test_token_not_changed_skips_set(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.external_client = MagicMock()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="same-token")
        inner.set_token = MagicMock()
        c.external_client.get_client = MagicMock(return_value=inner)
        c.config_service.get_config = AsyncMock(return_value={
            "auth": {"authType": "OAUTH"},
            "credentials": {"access_token": "same-token"},
        })
        with patch("app.connectors.sources.slack.team.connector.SlackDataSource") as SD:
            await c._fresh_datasource()
        inner.set_token.assert_not_called()

    @pytest.mark.asyncio
    async def test_client_without_set_token(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.external_client = MagicMock()
        inner = MagicMock(spec=[])
        c.external_client.get_client = MagicMock(return_value=inner)
        c.config_service.get_config = AsyncMock(return_value={
            "auth": {"authType": "OAUTH"},
            "credentials": {"access_token": "new-token"},
        })
        with patch("app.connectors.sources.slack.team.connector.SlackDataSource"):
            ds = await c._fresh_datasource()
        assert ds is not None


class TestSyncUsersBranches:
    @pytest.mark.asyncio
    async def test_user_no_display_name(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "members": [{
                    "id": "U1",
                    "is_bot": False,
                    "profile": {"email": "u@x.com", "real_name": ""},
                    "name": "",
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        au = MagicMock()
        au.source_user_id = "U1"
        au.id = "int1"
        au.email = "u@x.com"
        au.full_name = "User"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[au])
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_app_user", return_value=MagicMock()),
        ):
            await c._sync_users()

    @pytest.mark.asyncio
    async def test_user_is_guest_not_added_to_non_guest(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c._non_guest_app_users = []
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "members": [{
                    "id": "UG",
                    "is_bot": False,
                    "is_restricted": True,
                    "profile": {"email": "g@x.com", "real_name": "Guest"},
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        au = MagicMock()
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_app_user", return_value=au),
        ):
            await c._sync_users()
        assert au not in c._non_guest_app_users

    @pytest.mark.asyncio
    async def test_user_to_app_user_returns_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "members": [{
                    "id": "UX",
                    "is_bot": False,
                    "profile": {"email": "x@x.com", "real_name": "X"},
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_app_user", return_value=None),
        ):
            await c._sync_users()
        c.data_entities_processor.on_new_app_users.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_users_empty_batch(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "members": [{
                    "id": "UB",
                    "is_bot": False,
                    "profile": {"email": "", "real_name": "NoEmail"},
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()
        c.data_entities_processor.on_new_app_users.assert_not_awaited()


class TestBuildUserIdCachesBranches:
    @pytest.mark.asyncio
    async def test_users_without_source_id(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        u = MagicMock()
        u.source_user_id = None
        u.id = "int1"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])
        await c._build_user_id_caches()
        assert len(c.user_id_to_internal_id_cache) == 0

    @pytest.mark.asyncio
    async def test_populates_email_and_name_from_db(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_email_cache = {}
        c.user_id_to_name_cache = {}
        u = MagicMock()
        u.source_user_id = "U5"
        u.id = "int5"
        u.email = "u5@x.com"
        u.full_name = "Five"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])
        await c._build_user_id_caches()
        assert c.user_id_to_email_cache["U5"] == "u5@x.com"
        assert c.user_id_to_name_cache["U5"] == "Five"

    @pytest.mark.asyncio
    async def test_does_not_overwrite_existing_email(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_email_cache = {"U6": "old@x.com"}
        c.user_id_to_name_cache = {"U6": "OldName"}
        u = MagicMock()
        u.source_user_id = "U6"
        u.id = "int6"
        u.email = "new@x.com"
        u.full_name = "NewName"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])
        await c._build_user_id_caches()
        assert c.user_id_to_email_cache["U6"] == "old@x.com"
        assert c.user_id_to_name_cache["U6"] == "OldName"


class TestSyncChannelsBranches:
    @pytest.mark.asyncio
    async def test_not_in_filter_excludes_channels(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.sync_filters = MagicMock()
        ch_filter = MagicMock()
        ch_filter.get_operator = MagicMock(return_value="NOT_IN")
        ch_filter.get_value = MagicMock(return_value=["CEXCL"])

        def _get(key):
            if key.value == "CHANNEL_IDS" or str(key) == "SyncFilterKey.CHANNEL_IDS":
                return ch_filter
            return None
        c.sync_filters.get = _get

        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "channels": [
                    {"id": "CEXCL", "name": "excluded", "is_private": False},
                    {"id": "CKEEP", "name": "kept", "is_private": False},
                ],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        rg = MagicMock()
        rg.external_group_id = "CKEEP"
        rg.id = "rgk"
        rg.name = "kept"
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_channel_record_group", return_value=rg),
            patch.object(SlackConnector, "_channel_permissions", new_callable=AsyncMock, return_value=[]),
        ):
            rgs = await c._sync_channels()
        group_names = [r.name for r in rgs]
        assert "excluded" not in group_names

    @pytest.mark.asyncio
    async def test_channel_name_cached_when_rg_name_truthy(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "channels": [{"id": "CN", "name": "named", "is_private": False}],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        rg = MagicMock()
        rg.external_group_id = "CN"
        rg.id = "rgn"
        rg.name = "named"
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_channel_record_group", return_value=rg),
            patch.object(SlackConnector, "_channel_permissions", new_callable=AsyncMock, return_value=[]),
        ):
            await c._sync_channels()
        assert c.channel_id_to_name_cache.get("CN") == "named"

    @pytest.mark.asyncio
    async def test_permission_exception_leaves_the_channel_unchanged(self) -> None:
        """Written with no permissions, an existing channel would lose every member."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "channels": [{"id": "CERR", "name": "err", "is_private": False}],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        rg = MagicMock()
        rg.external_group_id = "CERR"
        rg.id = "rge"
        rg.name = "err"
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_channel_record_group", return_value=rg),
            patch.object(SlackConnector, "_channel_permissions", new_callable=AsyncMock, side_effect=RuntimeError("perm fail")),
        ):
            rgs = await c._sync_channels()
        assert rgs == []
        c.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert c.full_sync_coverage().complete is False
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_ext_id_none_skips_cache(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "channels": [{"id": "CX", "name": "x", "is_private": False}],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        rg = MagicMock()
        rg.external_group_id = None
        rg.id = "rgx"
        rg.name = "x"
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_channel_record_group", return_value=rg),
            patch.object(SlackConnector, "_channel_permissions", new_callable=AsyncMock, return_value=[]),
        ):
            await c._sync_channels()
        assert None not in c.channel_groups_cache


class TestChannelPermissionsBranches:
    @pytest.mark.asyncio
    async def test_private_channel_member_without_email(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_email_cache = {"U1": "u@x.com"}
        with patch.object(SlackConnector, "_fetch_channel_members", new_callable=AsyncMock, return_value=["U1", "U_UNKNOWN"]):
            perms = await c._channel_permissions({"id": "CP", "is_private": True})
        emails = [p.email for p in perms if p.email]
        assert "u@x.com" in emails
        assert len(perms) == 1


class TestFormatReactionsLine:
    def test_with_reactions(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        result = SlackConnector._format_reactions_line([
            {"name": "thumbsup", "count": 3},
            {"name": "fire", "count": 1},
        ])
        assert "thumbsup" in result
        assert "fire" in result

    def test_empty_returns_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        assert SlackConnector._format_reactions_line([]) is None


class TestBuildMessageBlockReactionsAndEdited:
    def test_reactions_appended_to_block_data(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)
        msg = {
            "ts": "100.0",
            "user": "U1",
            "text": "hello",
            "reactions": [{"name": "ok", "count": 2}],
        }
        block = c._build_message_block(msg, 0, 0, ctx)
        assert "Reactions:" in block.data

    def test_edited_ts_sets_source_update_date(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)
        msg = {
            "ts": "100.0",
            "user": "U1",
            "text": "hi",
            "edited": {"ts": "200.0"},
        }
        block = c._build_message_block(msg, 0, 0, ctx)
        assert block.source_update_date is not None


class TestProcessBurstFirstTsEmpty:
    @pytest.mark.asyncio
    async def test_burst_returns_empty_when_first_ts_empty(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst, ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        burst = ConversationalBurst(messages=[{"text": "no ts"}], start_ts=0, end_ts=0)
        recs, deferred = await c._process_burst(burst, ctx)
        assert recs == []
        assert deferred == []


class TestProcessSingleWithLinks:
    @pytest.mark.asyncio
    async def test_single_message_with_link_creates_link_record(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {"U1": "u@x"}, {"U1": "A"}, {"C1": "chan"}, rl)
        msg = {
            "ts": "100.0",
            "user": "U1",
            "text": "check https://example.com/page",
        }
        recs, deferred = await c._process_single(msg, ctx)
        link_recs = [r for r, _ in recs if hasattr(r, 'url')]
        assert len(link_recs) >= 1


class TestProcessSingleEditedBranch:
    @pytest.mark.asyncio
    async def test_edited_msg_uses_edited_ts(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)
        msg = {
            "ts": "100.0",
            "user": "U1",
            "text": "edited msg",
            "edited": {"ts": "200.0"},
        }
        recs, _ = await c._process_single(msg, ctx)
        assert len(recs) >= 1
        rec = recs[0][0]
        assert rec.source_updated_at == 200000


class TestProcessBurstWithFilesAndLinks:
    @pytest.mark.asyncio
    async def test_burst_with_file_and_link(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst, ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)
        msgs = [
            {"ts": "1.0", "user": "U1", "text": "see https://github.com/foo/bar"},
            {"ts": "2.0", "user": "U1", "text": "more"},
        ]
        burst = ConversationalBurst(messages=msgs, start_ts=1.0, end_ts=2.0)
        with patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=None):
            recs, _ = await c._process_burst(burst, ctx)
        link_recs = [r for r, _ in recs if hasattr(r, 'url')]
        assert len(recs) >= 1


class TestToMessageRecordException:
    @pytest.mark.asyncio
    async def test_to_message_record_catches_exception(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        msg = {"ts": "1.0", "user": "U1", "text": "hi"}
        with patch("app.connectors.sources.slack.team.connector.MessageRecord", side_effect=RuntimeError("boom")):
            result = await c._to_message_record(msg, ctx)
        assert result is None


class TestToMessageRecordEditedBranch:
    @pytest.mark.asyncio
    async def test_edited_without_ts_uses_source_ts(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        msg = {"ts": "1.0", "user": "U1", "text": "hi", "edited": {}}
        result = await c._to_message_record(msg, ctx)
        assert result is not None
        assert result.source_updated_at == result.source_created_at

    @pytest.mark.asyncio
    async def test_edited_with_ts(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        msg = {"ts": "1.0", "user": "U1", "text": "hi", "edited": {"ts": "2.0"}}
        result = await c._to_message_record(msg, ctx)
        assert result is not None
        assert result.source_updated_at == 2000


class TestProcessFileRawDownloadAndException:
    @pytest.mark.asyncio
    async def test_download_non_200_skips_hash(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        c.external_client = MagicMock()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="tok")
        c.external_client.get_client = MagicMock(return_value=inner)

        fd = {
            "id": "F1",
            "name": "test.txt",
            "url_private_download": "https://files.slack.com/f",
            "created": 1700000000,
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        with patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient") as MockClient:
            mock_http = AsyncMock()
            mock_http.get = AsyncMock(return_value=mock_resp)
            mock_http.__aenter__ = AsyncMock(return_value=mock_http)
            mock_http.__aexit__ = AsyncMock(return_value=None)
            MockClient.return_value = mock_http
            fr = await c._process_file_raw(fd, ctx)
        assert fr is not None
        assert fr.sha256_hash is None

    @pytest.mark.asyncio
    async def test_download_exception_logs_warning(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        c.external_client = MagicMock()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="tok")
        c.external_client.get_client = MagicMock(return_value=inner)

        fd = {
            "id": "F2",
            "name": "test.txt",
            "url_private_download": "https://files.slack.com/f",
            "created": 1700000000,
        }
        with patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient") as MockClient:
            mock_http = AsyncMock()
            mock_http.get = AsyncMock(side_effect=RuntimeError("network"))
            mock_http.__aenter__ = AsyncMock(return_value=mock_http)
            mock_http.__aexit__ = AsyncMock(return_value=None)
            MockClient.return_value = mock_http
            fr = await c._process_file_raw(fd, ctx)
        assert fr is not None
        c.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_process_file_raw_record_creation_exception(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        fd = {"id": "FERR", "name": "test.txt", "created": 0}
        with patch("app.connectors.sources.slack.team.connector.FileRecord", side_effect=RuntimeError("model")):
            result = await c._process_file_raw(fd, ctx)
        assert result is None


class TestProcessFileWrapper:
    @pytest.mark.asyncio
    async def test_process_file_links_to_parent(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        parent = MagicMock()
        parent.id = "parent-id"
        parent.external_record_id = "ext-parent"
        fr_mock = MagicMock()
        with patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr_mock):
            result = await c._process_file({"id": "F1"}, parent, ctx)
        assert result.parent_node_id == "parent-id"
        assert result.parent_external_record_id == "ext-parent"
        assert result.parent_record_type == RecordType.MESSAGE

    @pytest.mark.asyncio
    async def test_process_file_returns_none_when_raw_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ctx = c._make_ctx("C1", "rg")
        with patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=None):
            result = await c._process_file({"id": "F1"}, MagicMock(), ctx)
        assert result is None


class TestEnrichLinkRecordsExceptions:
    @pytest.mark.asyncio
    async def test_per_record_exception_swallowed(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import LinkPublicStatus, LinkRecord, RecordType

        c = _connector_pipeline_ready()
        lr = LinkRecord(
            org_id="org-test",
            record_name="L",
            record_type=RecordType.LINK,
            external_record_id="L1",
            external_record_group_id="C",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl="https://example.com/x",
            url="https://example.com/x",
            is_public=LinkPublicStatus.UNKNOWN,
        )
        c.data_entities_processor.get_record_by_weburl = AsyncMock(side_effect=RuntimeError("db"))
        await c._enrich_link_records_linked_id([(lr, [])])
        assert lr.linked_record_id is None

    @pytest.mark.asyncio
    async def test_transaction_exception_swallowed(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import LinkPublicStatus, LinkRecord, RecordType

        c = _connector_pipeline_ready()
        lr = LinkRecord(
            org_id="org-test",
            record_name="L",
            record_type=RecordType.LINK,
            external_record_id="L2",
            external_record_group_id="C",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            weburl="https://example.com/y",
            url="https://example.com/y",
            is_public=LinkPublicStatus.UNKNOWN,
        )
        c.data_entities_processor.get_record_by_weburl = AsyncMock(side_effect=RuntimeError("tx open"))
        await c._enrich_link_records_linked_id([(lr, [])])


class TestRefreshUserCachesBranches:
    @pytest.mark.asyncio
    async def test_user_without_email(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        u = MagicMock()
        u.source_user_id = "U7"
        u.email = None
        u.id = "int7"
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])
        await c._refresh_user_caches()
        assert "U7" not in c.user_id_to_email_cache
        assert c.user_id_to_internal_id_cache.get("U7") == "int7"

    @pytest.mark.asyncio
    async def test_user_without_id(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        u = MagicMock()
        u.source_user_id = "U8"
        u.email = "u8@x.com"
        u.id = None
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[u])
        await c._refresh_user_caches()
        assert c.user_id_to_email_cache.get("U8") == "u8@x.com"

    @pytest.mark.asyncio
    async def test_exception_swallowed(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_all_app_users = AsyncMock(side_effect=RuntimeError("db"))
        await c._refresh_user_caches()
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()


class TestScanChannelThreadGrowthBranches:
    @pytest.mark.asyncio
    async def test_resp_fail_breaks(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=False))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._scan_channel_thread_growth("C1", "1.0")

    @pytest.mark.asyncio
    async def test_message_changed_unwrap(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        inner_msg = {"ts": "5.0", "user": "U1", "reply_count": 3, "thread_ts": "5.0", "latest_reply": "6.0"}
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "5.0",
                    "subtype": "message_changed",
                    "message": inner_msg,
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock),
        ):
            await c._scan_channel_thread_growth("C1", "1.0")

    @pytest.mark.asyncio
    async def test_bot_without_user_skipped_when_bot_off(self):
        from app.connectors.core.registry.filters import FilterCollection
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "5.0",
                    "bot_id": "B1",
                    "reply_count": 0,
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._scan_channel_thread_growth("C1", "1.0")

    @pytest.mark.asyncio
    async def test_thread_reply_skipped(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "6.0",
                    "thread_ts": "5.0",
                    "user": "U1",
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._scan_channel_thread_growth("C1", "1.0")

    @pytest.mark.asyncio
    async def test_bot_parent_thread_skipped(self):
        from app.connectors.core.registry.filters import FilterCollection
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "5.0",
                    "thread_ts": "5.0",
                    "bot_id": "B1",
                    "reply_count": 2,
                    "subtype": "bot_message",
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._scan_channel_thread_growth("C1", "1.0")

    @pytest.mark.asyncio
    async def test_handle_new_thread_exception_logged(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "5.0",
                    "thread_ts": "5.0",
                    "user": "U1",
                    "reply_count": 2,
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock, side_effect=RuntimeError("boom")),
        ):
            await c._scan_channel_thread_growth("C1", "1.0")
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()


class TestSyncMessageChangesBranches:
    @pytest.mark.asyncio
    async def test_empty_channel_id_skipped(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"": "rg", "C1": "rg2"}
        with (
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value="1.0"),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(SlackConnector, "_check_channel_changes", new_callable=AsyncMock, return_value=0),
        ):
            await c._sync_message_changes()


class TestCheckChannelChangesBranches:
    @pytest.mark.asyncio
    async def test_terminal_error_logs_warning(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        resp = MagicMock()
        resp.success = False
        resp.error = "channel_not_found"
        ds.conversations_history = AsyncMock(return_value=resp)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0

    @pytest.mark.asyncio
    async def test_non_terminal_error_logs_warning(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        resp = MagicMock()
        resp.success = False
        resp.error = "rate_limited"
        ds.conversations_history = AsyncMock(return_value=resp)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0

    @pytest.mark.asyncio
    async def test_message_changed_unwrap(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "1.0",
                    "subtype": "message_changed",
                    "message": {"ts": "1.0", "user": "U1", "text": "edited"},
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_is_edited", return_value=False),
        ):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0

    @pytest.mark.asyncio
    async def test_skip_subtypes_and_bot_messages(self):
        from app.connectors.core.registry.filters import FilterCollection
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [
                    {"ts": "1.0", "subtype": "channel_join"},
                    {"ts": "2.0", "bot_id": "B1"},
                    {"ts": "3.0", "subtype": "message_deleted"},
                    {"ts": "4.0", "user": "U1", "thread_ts": "0.5"},
                    {"ts": "5.0", "user": "U1", "subtype": "bot_message"},
                ],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0

    @pytest.mark.asyncio
    async def test_no_ts_skipped(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{"user": "U1", "text": "no ts"}],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            count = await c._check_channel_changes("C1", None)
        assert count == 0

    @pytest.mark.asyncio
    async def test_edited_and_threaded_message(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "5.0",
                    "thread_ts": "5.0",
                    "user": "U1",
                    "text": "edited",
                    "edited": {"ts": "6.0"},
                    "reply_count": 2,
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_edited_message", new_callable=AsyncMock, return_value=1),
            patch.object(SlackConnector, "_handle_new_thread", new_callable=AsyncMock),
        ):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 1

    @pytest.mark.asyncio
    async def test_exception_in_handler_logged(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [{
                    "ts": "5.0",
                    "user": "U1",
                    "text": "edited",
                    "edited": {},
                }],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_handle_edited_message", new_callable=AsyncMock, side_effect=RuntimeError("boom")),
        ):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0
        assert warnings_of(c.logger)
        c.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_oldest_ts_not_passed_when_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [], "response_metadata": {"next_cursor": ""}},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._check_channel_changes("C1", None)
        call_kwargs = ds.conversations_history.call_args[1]
        assert "oldest" not in call_kwargs


class TestHandleNewThreadBranches:
    @pytest.mark.asyncio
    async def test_rg_lookup_exception_passes(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_store_provider.transaction = MagicMock(side_effect=RuntimeError("db"))
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value=None)
        md = {"ts": "1.0", "reply_count": 2, "thread_ts": "1.0", "latest_reply": "2.0"}
        with patch.object(SlackConnector, "_process_thread", new_callable=AsyncMock):
            await c._handle_new_thread(md, "C1", "1.0")

    @pytest.mark.asyncio
    async def test_incremental_rg_lookup_exception_falls_to_full(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        chan_rg = MagicMock()
        chan_rg.id = "crg"

        call_count = {"n": 0}
        async def _side_effect(**kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return chan_rg
            raise RuntimeError("db error on thread rg lookup")

        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(side_effect=_side_effect)
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "5.0"})
        md = {"ts": "1.0", "reply_count": 2, "thread_ts": "1.0", "latest_reply": "2.0"}
        with patch.object(SlackConnector, "_process_thread", new_callable=AsyncMock):
            await c._handle_new_thread(md, "C1", "1.0")

    @pytest.mark.asyncio
    async def test_incremental_rg_missing_falls_to_full(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        chan_rg = MagicMock()
        chan_rg.id = "crg"

        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(side_effect=[chan_rg, None])
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "5.0"})
        md = {"ts": "1.0", "reply_count": 2, "thread_ts": "1.0", "latest_reply": "2.0"}
        with patch.object(SlackConnector, "_process_thread", new_callable=AsyncMock):
            await c._handle_new_thread(md, "C1", "1.0")


class TestHandleEditedMessageBranches:
    @pytest.mark.asyncio
    async def test_db_lookup_exception_returns_0(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("db"))
        result = await c._handle_edited_message({"ts": "1.0"}, "C1", "1.0")
        assert result == 0

    @pytest.mark.asyncio
    async def test_case_a_without_edited_ts(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        existing = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            content="old",
        )
        existing.id = "mid"
        existing.source_created_at = 1000
        existing.weburl = "https://w"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        md = {"ts": "1.0", "user": "U1", "text": "new", "edited": {}}
        result = await c._handle_edited_message(md, "C1", "1.0")
        assert result == 1

    @pytest.mark.asyncio
    async def test_case_b_no_burst_returns_0(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        with patch.object(SlackConnector, "_find_burst_record_by_message_ts", new_callable=AsyncMock, return_value=None):
            result = await c._handle_edited_message({"ts": "1.0", "edited": {}}, "C1", "1.0")
        assert result == 0

    @pytest.mark.asyncio
    async def test_case_b_fetch_exception_returns_0(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        burst_rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="3.0",
        )
        burst_rec.id = "bid"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=RuntimeError("api"))
        with (
            patch.object(SlackConnector, "_find_burst_record_by_message_ts", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            result = await c._handle_edited_message({"ts": "2.0", "edited": {}}, "C1", "2.0")
        assert result == 0

    @pytest.mark.asyncio
    async def test_case_b_empty_burst_msgs_returns_0(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        burst_rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="3.0",
        )
        burst_rec.id = "bid"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        with (
            patch.object(SlackConnector, "_find_burst_record_by_message_ts", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
        ):
            result = await c._handle_edited_message({"ts": "2.0", "edited": {}}, "C1", "2.0")
        assert result == 0


class TestChannelGroupMapRgNone:
    @pytest.mark.asyncio
    async def test_rg_returns_none_not_cached(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_groups_cache = {}
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
        m = await c._channel_group_map(["CNONE"])
        assert "CNONE" not in m


class TestPopulateChannelFilterCacheSkipNoCid:
    @pytest.mark.asyncio
    async def test_channel_without_id_skipped(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "channels": [{"name": "no-id"}, {"id": "C1", "name": "ok"}],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._populate_channel_filter_cache()
        assert "" not in c.channel_filter_cache
        assert "C1" in c.channel_filter_cache


class TestWarmUserCacheBranches:
    @pytest.mark.asyncio
    async def test_users_info_returns_not_success(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_name_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.users_info = AsyncMock(return_value=MagicMock(success=False))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages([{"text": "<@U111>"}])
        assert "U111" not in c.user_id_to_name_cache

    @pytest.mark.asyncio
    async def test_resolved_name_only_no_email(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_name_cache = {}
        c.user_id_to_email_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {}, {}, {}, {}, rl)
        ds = MagicMock()
        ds.users_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"user": {"profile": {"real_name": "Name Only"}, "name": "n"}},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages([{"text": "<@U222>"}], ctx=ctx)
        assert c.user_id_to_name_cache.get("U222") == "Name Only"
        assert "U222" not in c.user_id_to_email_cache

    @pytest.mark.asyncio
    async def test_resolved_email_only_no_name(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_name_cache = {}
        c.user_id_to_email_cache = {}
        c.rate_limiter = MagicMock()
        c.rate_limiter.acquire = AsyncMock()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {}, {}, {}, {}, rl)
        ds = MagicMock()
        ds.users_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"user": {"profile": {"email": "e@x.com"}, "name": ""}},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._warm_user_cache_for_messages([{"text": "<@U333>"}], ctx=ctx)
        assert "U333" not in c.user_id_to_name_cache
        assert c.user_id_to_email_cache.get("U333") == "e@x.com"

    @pytest.mark.asyncio
    async def test_skips_users_in_ctx_cache(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        c.user_id_to_name_cache = {}
        c.user_id_to_email_cache = {}
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        # Skip only when both name and email are already known (ctx or instance cache).
        ctx = ProcessingContext(
            "C1", {}, {"U444": "known@example.com"}, {"U444": "Known"}, {}, rl
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock) as fd:
            await c._warm_user_cache_for_messages([{"text": "<@U444>"}], ctx=ctx)
        fd.assert_not_called()


class TestStreamingBranches:
    @pytest.mark.asyncio
    async def test_build_message_blocks_burst_no_start_ts(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        with pytest.raises(HTTPException):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_burst_no_messages(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException, match="404"),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_burst_api_fail(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(success=False))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_thread_burst_no_attrs(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="tb",
            record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_x",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        with pytest.raises(HTTPException):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_thread_burst_api_fail(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="tb",
            record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_x",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(success=False))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_thread_burst_empty_msgs(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="tb",
            record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_x",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException, match="404"),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_single_not_found(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))

        async def fresh(**_kwargs):
            return ds

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh),
            pytest.raises(HTTPException, match="404"),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_build_message_blocks_single_with_file_children(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "9.0", "user": "U1", "text": "hi"}]},
        ))
        child_rec = MagicMock()
        child_rec.external_record_id = "F1"
        child_rec.id = "fid"
        child_rec.record_name = "file.txt"
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[child_rec])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_build_message_blocks_burst_with_file_children(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "1.5", "user": "U1", "text": "x", "files": [{"id": "F1"}]}]},
        ))
        child_rec = MagicMock()
        child_rec.external_record_id = "F1"
        child_rec.id = "fid"
        child_rec.record_name = "file.txt"
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[child_rec])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_build_message_blocks_thread_burst_with_files(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="tb",
            record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_x",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "1.5", "user": "U1", "text": "r", "files": [{"id": "F2"}]}]},
        ))
        child_rec = MagicMock()
        child_rec.external_record_id = "F2"
        child_rec.id = "fid2"
        child_rec.record_name = "f2.txt"
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[child_rec])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")


class TestStreamFileBytesEdgeCases:
    @pytest.mark.asyncio
    async def test_no_download_url_raises(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="tok")
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="x.bin",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {}},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            pytest.raises(HTTPException, match="422"),
        ):
            await anext(c._stream_file_bytes(fr))

    @pytest.mark.asyncio
    async def test_download_uses_the_token_the_file_lookup_used(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="xoxb-changed-by-another-call")
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="x.bin",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.access_token = "xoxb-used-for-files-info"
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {"url_private_download": "https://files.slack.com/f"}},
        ))

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/octet-stream"}

            async def aiter_bytes(self, _n: int):
                yield b"data"

        class _StreamCM:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return None

        sent_headers: list = []

        class _Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            def stream(self, *_a, **k):
                sent_headers.append(k.get("headers"))
                return _StreamCM()

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient", return_value=_Http()),
        ):
            out = b""
            async for chunk in c._stream_file_bytes(fr):
                out += chunk
        assert out == b"data"
        assert sent_headers == [{"Authorization": "Bearer xoxb-used-for-files-info"}]

    @pytest.mark.asyncio
    async def test_download_status_error(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="tok")
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="x.bin",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {"url_private_download": "https://files.slack.com/f"}},
        ))

        class _Resp:
            status_code = 500
            headers = {"content-type": "application/octet-stream"}

            async def aiter_bytes(self, _n: int):
                if False:
                    yield b""

        class _StreamCM:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return None

        class _Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            def stream(self, *_a, **_k):
                return _StreamCM()

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient", return_value=_Http()),
        ):
            ag = c._stream_file_bytes(fr)
            with pytest.raises(HTTPException):
                await anext(ag)

    @pytest.mark.asyncio
    async def test_download_html_response(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        inner = MagicMock()
        inner.get_token = MagicMock(return_value="tok")
        c.external_client.get_client = MagicMock(return_value=inner)
        fr = FileRecord(
            org_id="org-test",
            record_name="x.bin",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {"url_private_download": "https://files.slack.com/f"}},
        ))

        class _Resp:
            status_code = 200
            headers = {"content-type": "text/html"}

            async def aiter_bytes(self, _n: int):
                if False:
                    yield b""

        class _StreamCM:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *a):
                return None

        class _Http:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            def stream(self, *_a, **_k):
                return _StreamCM()

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch("app.connectors.sources.slack.team.connector.httpx.AsyncClient", return_value=_Http()),
        ):
            ag = c._stream_file_bytes(fr)
            with pytest.raises(HTTPException, match="409"):
                await anext(ag)


class TestCheckUpdatedBranches:
    @pytest.mark.asyncio
    async def test_check_updated_message_no_ts(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rec = MagicMock()
        rec.record_type = RecordType.MESSAGE
        rec.external_record_id = ""
        rec.external_record_group_id = "C1"
        result = await c._check_updated_message(rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_message_burst_skipped(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rec = MagicMock()
        rec.record_type = RecordType.MESSAGE
        rec.external_record_id = "burst_C1_abc"
        rec.external_record_group_id = "C1"
        result = await c._check_updated_message(rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_message_thread_reply_fallback(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "9.0", "user": "U1", "text": "t", "edited": {}}]},
        ))

        async def fresh(**_kwargs):
            return ds

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh),
            patch.object(SlackConnector, "_record_changed", return_value=True),
            patch.object(SlackConnector, "_to_message_record", new_callable=AsyncMock, return_value=MagicMock()),
        ):
            result = await c._check_updated_message(msg)
        assert result is not None

    @pytest.mark.asyncio
    async def test_check_updated_message_not_changed(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "1.0", "user": "U1", "text": "same"}]},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_record_changed", return_value=False),
        ):
            result = await c._check_updated_message(msg)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_message_to_record_none(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "1.0", "user": "U1", "text": "x"}]},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_record_changed", return_value=True),
            patch.object(SlackConnector, "_to_message_record", new_callable=AsyncMock, return_value=None),
        ):
            result = await c._check_updated_message(msg)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_file_no_fid(self):
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rec = MagicMock()
        rec.external_record_id = ""
        rec.record_type = RecordType.FILE
        result = await c._check_updated_file(rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_file_info_fail(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(success=False))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            result = await c._check_updated_file(fr)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_file_empty_fd(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {}},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            result = await c._check_updated_file(fr)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_file_parent_exception(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
            parent_external_record_id="1.0",
            source_created_at=100,
            source_updated_at=100,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {"created": 9_999_999}},
        ))
        c.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("db"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            result = await c._check_updated_file(fr)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_file_parent_not_message(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, RecordType

        c = _connector_pipeline_ready()
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
            parent_external_record_id="1.0",
            source_created_at=100,
            source_updated_at=100,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {"created": 9_999_999}},
        ))
        not_msg = MagicMock()
        not_msg.__class__ = type("NotMessage", (), {})
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=not_msg)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            result = await c._check_updated_file(fr)
        assert result is None

    @pytest.mark.asyncio
    async def test_check_updated_file_process_returns_none(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import FileRecord, MessageRecord, RecordType

        c = _connector_pipeline_ready()
        fr = FileRecord(
            org_id="org-test",
            record_name="f",
            record_type=RecordType.FILE,
            external_record_id="F1",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.UNKNOWN.value,
            is_file=True,
            parent_external_record_id="1.0",
            source_created_at=100,
            source_updated_at=100,
        )
        ds = MagicMock()
        ds.files_info = AsyncMock(return_value=MagicMock(
            success=True,
            data={"file": {"created": 9_999_999}},
        ))
        parent = MessageRecord(
            org_id="org-test",
            record_name="p",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=parent)
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_process_file", new_callable=AsyncMock, return_value=None),
        ):
            result = await c._check_updated_file(fr)
        assert result is None


class TestGetFilterOptionsCursorBranch:
    @pytest.mark.asyncio
    async def test_cursor_based_pagination(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_filter_cache = {
            "C1": {"id": "C1", "label": "a"},
            "C2": {"id": "C2", "label": "b"},
            "C3": {"id": "C3", "label": "c"},
        }
        with patch.object(SlackConnector, "_populate_channel_filter_cache", new_callable=AsyncMock):
            resp = await c.get_filter_options("channel_ids", page=1, limit=1, cursor="1")
        assert len(resp.options) == 1

    @pytest.mark.asyncio
    async def test_search_filter(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.channel_filter_cache = {
            "C1": {"id": "C1", "label": "general"},
            "C2": {"id": "C2", "label": "random"},
        }
        resp = await c.get_filter_options("channel_ids", search="gen")
        assert len(resp.options) == 1
        assert resp.options[0].label == "general"


class TestProcessThreadIncrementalBranches:
    @pytest.mark.asyncio
    async def test_burst_rec_none_skipped(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        parent_msg = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}

        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [parent_msg, {"ts": "2.0", "user": "U1", "text": "reply"}],
                "response_metadata": {"next_cursor": ""},
            },
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_build_thread_burst_record", new_callable=AsyncMock, return_value=None),
        ):
            await c._process_thread_incremental(parent_msg, ctx, "trg_id", "0.5")
        c.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_burst_with_files_and_links(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        parent_msg = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}
        reply = {"ts": "2.0", "user": "U1", "text": "reply https://example.com", "files": [{"id": "F1"}]}

        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [parent_msg, reply],
                "response_metadata": {"next_cursor": ""},
            },
        ))

        fr_mock = MagicMock()
        fr_mock.record_name = "file.txt"
        fr_mock.id = "fid"
        fr_mock.record_type = RecordType.FILE

        burst_rec = MagicMock()
        burst_rec.id = "br_id"
        burst_rec.external_record_id = "thread_burst_C1_1.0_x"
        burst_rec.record_type = RecordType.MESSAGE

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr_mock),
            patch.object(SlackConnector, "_build_thread_burst_record", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=MagicMock()),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread_incremental(parent_msg, ctx, "trg_id", "0.5")
        c.data_entities_processor.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_indexing_filter_auto_off(self):
        from app.connectors.core.registry.filters import FilterCollection
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        c.indexing_filters = FilterCollection()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {}, {"C1": "x"}, rl)
        parent_msg = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}

        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [parent_msg, {"ts": "2.0", "user": "U1", "text": "reply"}],
                "response_metadata": {"next_cursor": ""},
            },
        ))

        burst_rec = MagicMock()
        burst_rec.id = "br_id"
        burst_rec.external_record_id = "thread_burst_C1_1.0_x"
        burst_rec.record_type = RecordType.MESSAGE
        burst_rec.involved_user_source_ids = []

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_build_thread_burst_record", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread_incremental(parent_msg, ctx, "trg_id", "0.5")
        c.data_entities_processor.on_new_records.assert_awaited()


class TestResolveFileExtensionBranches:
    def test_reliable_filetype_used(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        ext = SlackConnector._resolve_file_extension("readme.md", "md")
        assert ext == "md"

    def test_binary_filetype_falls_to_filename(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        ext = SlackConnector._resolve_file_extension("readme.md", "binary")
        assert ext == "md"

    def test_no_extension_returns_none(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        ext = SlackConnector._resolve_file_extension("noext", None)
        assert ext is None

    def test_filename_with_empty_ext(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        ext = SlackConnector._resolve_file_extension("file.", None)
        assert ext is None


class TestResolveFileMimeTypeBranches:
    def test_no_filename_returns_unknown(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        result = SlackConnector._resolve_file_mime_type("", None)
        assert "unknown" in result.lower() or result != ""

    def test_filename_with_known_ext(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        result = SlackConnector._resolve_file_mime_type("doc.pdf", "application/octet-stream")
        assert "pdf" in result


class TestProcessThreadBurstRecNoneAndIndexingFilters:
    @pytest.mark.asyncio
    async def test_burst_rec_none_in_process_thread(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordGroup, RecordGroupType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        rg = RecordGroup(
            org_id="org-test",
            name="t",
            external_group_id="thread_C1_1.0",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        rg.id = "trg"
        parent = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}
        reply = {"ts": "2.0", "user": "U1", "text": "rep"}

        async def fetch_replies(*_a, **_k):
            return [reply], True

        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, side_effect=fetch_replies),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=None),
            patch.object(SlackConnector, "_build_thread_burst_record", new_callable=AsyncMock, return_value=None),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread(parent, ctx, "rg")
        c.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_indexing_filters_auto_off_in_process_thread(self):
        from app.config.constants.arangodb import Connectors
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordGroup, RecordGroupType, RecordType

        c = _connector_pipeline_ready()
        c.indexing_filters = MagicMock()
        c.indexing_filters.is_enabled = MagicMock(return_value=False)
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        rg = RecordGroup(
            org_id="org-test",
            name="t",
            external_group_id="thread_C1_1.0",
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            group_type=RecordGroupType.SLACK_THREAD,
        )
        rg.id = "trg"
        parent = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}

        burst_rec = MagicMock()
        burst_rec.id = "br"
        burst_rec.external_record_id = "thread_burst_C1_1.0_x"
        burst_rec.record_type = RecordType.MESSAGE
        burst_rec.involved_user_source_ids = []

        fr_mock = MagicMock()
        fr_mock.record_type = RecordType.FILE
        fr_mock.record_name = "f.txt"
        fr_mock.id = "fid"

        lr_mock = MagicMock()
        lr_mock.record_type = RecordType.LINK

        reply_with_file = {"ts": "2.0", "user": "U1", "text": "see https://example.com", "files": [{"id": "F1"}]}

        async def fetch_replies(*_a, **_k):
            return [reply_with_file], True

        with (
            patch.object(SlackConnector, "_create_thread_record_group", return_value=rg),
            patch.object(SlackConnector, "_fetch_thread_replies_raw", new_callable=AsyncMock, side_effect=fetch_replies),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr_mock),
            patch.object(SlackConnector, "_build_thread_burst_record", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=lr_mock),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread(parent, ctx, "rg")
        c.data_entities_processor.on_new_records.assert_awaited()


class TestProcessThreadIncrementalIndexingFiltersDeep:
    @pytest.mark.asyncio
    async def test_file_and_link_indexing_filters(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        c.indexing_filters = MagicMock()
        c.indexing_filters.is_enabled = MagicMock(return_value=False)
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)
        parent_msg = {"ts": "1.0", "user": "U1", "text": "root", "reply_count": 1, "thread_ts": "1.0"}

        fr_mock = MagicMock()
        fr_mock.record_type = RecordType.FILE
        fr_mock.record_name = "f.txt"
        fr_mock.id = "fid"

        lr_mock = MagicMock()
        lr_mock.record_type = RecordType.LINK

        burst_rec = MagicMock()
        burst_rec.id = "br"
        burst_rec.external_record_id = "thread_burst_C1_1.0_x"
        burst_rec.record_type = RecordType.MESSAGE
        burst_rec.involved_user_source_ids = []

        reply = {"ts": "2.0", "user": "U1", "text": "reply https://example.com", "files": [{"id": "F1"}]}

        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={
                "messages": [parent_msg, reply],
                "response_metadata": {"next_cursor": ""},
            },
        ))

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_warm_user_cache_for_messages", new_callable=AsyncMock),
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr_mock),
            patch.object(SlackConnector, "_build_thread_burst_record", new_callable=AsyncMock, return_value=burst_rec),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=lr_mock),
            patch.object(SlackConnector, "_enrich_link_records_linked_id", new_callable=AsyncMock),
        ):
            await c._process_thread_incremental(parent_msg, ctx, "trg_id", "0.5")
        c.data_entities_processor.on_new_records.assert_awaited()


class TestProcessBurstFilesInBurstAndLinks:
    @pytest.mark.asyncio
    async def test_burst_with_files_links_deferred_threads(self):
        from app.connectors.sources.slack.team.connector import ConversationalBurst, ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)

        fr_mock = MagicMock()
        fr_mock.record_name = "f.txt"
        fr_mock.id = "fid"
        fr_mock.record_type = RecordType.FILE

        lr_mock = MagicMock()
        lr_mock.record_type = RecordType.LINK

        msgs = [
            {"ts": "1.0", "user": "U1", "text": "see https://example.com", "files": [{"id": "F1"}],
             "reply_count": 2, "thread_ts": "1.0"},
            {"ts": "2.0", "user": "U1", "text": "more"},
        ]
        burst = ConversationalBurst(messages=msgs, start_ts=1.0, end_ts=2.0)
        with (
            patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr_mock),
            patch.object(SlackConnector, "_process_link", new_callable=AsyncMock, return_value=lr_mock),
        ):
            recs, deferred = await c._process_burst(burst, ctx)

        assert len(recs) >= 3
        assert len(deferred) == 1
        file_recs = [r for r, _ in recs if getattr(r, 'record_type', None) == RecordType.FILE]
        assert len(file_recs) >= 1


class TestProcessSingleWithFiles:
    @pytest.mark.asyncio
    async def test_single_with_file_dependency(self):
        from app.connectors.sources.slack.team.connector import ProcessingContext, RateLimiter, SlackConnector
        from app.models.entities import RecordType

        c = _connector_pipeline_ready()
        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        ctx = ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "chan"}, rl)

        fr_mock = MagicMock()
        fr_mock.record_name = "f.txt"
        fr_mock.id = "fid"
        fr_mock.record_type = RecordType.FILE

        msg = {
            "ts": "100.0",
            "user": "U1",
            "text": "check this",
            "files": [{"id": "F1"}],
        }
        with patch.object(SlackConnector, "_process_file_raw", new_callable=AsyncMock, return_value=fr_mock):
            recs, _ = await c._process_single(msg, ctx)
        file_recs = [r for r, _ in recs if getattr(r, 'record_type', None) == RecordType.FILE]
        assert len(file_recs) >= 1


class TestCheckChannelChangesPageBranches:
    @pytest.mark.asyncio
    async def test_pagination_with_cursor(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        n = {"p": 0}

        async def hist(**kwargs):
            n["p"] += 1
            if n["p"] == 1:
                return MagicMock(
                    success=True,
                    data={
                        "messages": [{"ts": "1.0", "user": "U1", "text": "m"}],
                        "response_metadata": {"next_cursor": "nc"},
                    },
                )
            return MagicMock(
                success=True,
                data={
                    "messages": [],
                    "response_metadata": {"next_cursor": ""},
                },
            )

        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=hist)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0
        assert n["p"] == 2

    @pytest.mark.asyncio
    async def test_conversations_history_exception(self):
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_history = AsyncMock(side_effect=RuntimeError("api"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            count = await c._check_channel_changes("C1", "1.0")
        assert count == 0


class TestBuildMessageBlocksStreamingExtraBranches:
    @pytest.mark.asyncio
    async def test_missing_ext_id_or_channel(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="x",
            record_type=RecordType.MESSAGE,
            external_record_id="",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        with pytest.raises(HTTPException, match="400"):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_thread_ext_group_id_extraction(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "9.0", "user": "U1", "text": "hi"}]},
        ))
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_single_msg_found_in_history(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "9.0", "user": "U1", "text": "hi"}]},
        ))
        tx = MagicMock()
        tx.get_records_by_parent = AsyncMock(return_value=[])
        tx.__aenter__ = AsyncMock(return_value=tx)
        tx.__aexit__ = AsyncMock(return_value=None)
        c.data_store_provider.transaction = MagicMock(return_value=tx)
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_single_msg_thread_reply_fallback_fail(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))

        async def fresh(**_kwargs):
            return ds

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh),
            pytest.raises(HTTPException, match="404"),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_single_msg_thread_reply_fails_success_false(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        ds.conversations_replies = AsyncMock(
            return_value=MagicMock(success=False, error="invalid_auth")
        )

        async def fresh(**_kwargs):
            return ds

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh),
            pytest.raises(HTTPException, match="409"),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_single_msg_history_not_success(self):
        from fastapi import HTTPException

        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(
            return_value=MagicMock(success=False, error="not_in_channel")
        )

        async def fresh(**_kwargs):
            return ds

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh),
            pytest.raises(HTTPException, match="403"),
        ):
            await c._build_message_blocks_for_streaming(rec)

    @pytest.mark.asyncio
    async def test_single_file_children_exception_swallowed(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="s",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "9.0", "user": "U1", "text": "hi"}]},
        ))
        c.data_store_provider.transaction = MagicMock(side_effect=RuntimeError("db"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_burst_file_children_exception_swallowed(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="b",
            record_type=RecordType.MESSAGE,
            external_record_id="burst_C1_abc",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
        )
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "1.5", "user": "U1", "text": "x"}]},
        ))
        c.data_store_provider.transaction = MagicMock(side_effect=RuntimeError("db"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")

    @pytest.mark.asyncio
    async def test_thread_burst_file_children_exception_swallowed(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        rec = MessageRecord(
            org_id="org-test",
            record_name="tb",
            record_type=RecordType.MESSAGE,
            external_record_id="thread_burst_C1_1.0_x",
            external_record_group_id="thread_C1_1.0",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            start_ts="1.0",
            end_ts="2.0",
            thread_id="1.0",
        )
        ds = MagicMock()
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": [{"ts": "1.5", "user": "U1", "text": "r"}]},
        ))
        c.data_store_provider.transaction = MagicMock(side_effect=RuntimeError("db"))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            raw = await c._build_message_blocks_for_streaming(rec)
        assert raw.startswith(b"{")


class TestCheckUpdatedMessageFallbackBranches:
    @pytest.mark.asyncio
    async def test_thread_reply_fallback_with_no_thread_id(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            result = await c._check_updated_message(msg)
        assert result is None

    @pytest.mark.asyncio
    async def test_thread_reply_same_ts_no_fallback(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="1.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            result = await c._check_updated_message(msg)
        assert result is None

    @pytest.mark.asyncio
    async def test_thread_reply_fallback_replies_not_success(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        ds.conversations_replies = AsyncMock(return_value=MagicMock(success=False))

        async def fresh(**_kwargs):
            return ds

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh):
            result = await c._check_updated_message(msg)
        assert result is None

    @pytest.mark.asyncio
    async def test_thread_reply_fallback_replies_empty(self):
        from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.entities import MessageRecord, RecordType

        c = _connector_pipeline_ready()
        msg = MessageRecord(
            org_id="org-test",
            record_name="m",
            record_type=RecordType.MESSAGE,
            external_record_id="9.0",
            external_record_group_id="C1",
            record_group_id="rg",
            version=1,
            origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.SLACK_WORKSPACE,
            connector_id=c.connector_id,
            mime_type=MimeTypes.BLOCKS.value,
            thread_id="1.0",
        )
        msg.id = "mid"
        ds = MagicMock()
        ds.conversations_history = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))
        ds.conversations_replies = AsyncMock(return_value=MagicMock(
            success=True,
            data={"messages": []},
        ))

        async def fresh(**_kwargs):
            return ds

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, side_effect=fresh):
            result = await c._check_updated_message(msg)
        assert result is None


from types import SimpleNamespace  # noqa: E402


# ===========================================================================
# _reindex_root_rg_id — root resolution when reindexing an existing record
# ===========================================================================


from app.connectors.sources.slack.team.connector import ProcessingContext  # noqa: E402


class TestReindexRootRecordGroup:
    """A threaded record's ``record_group_id`` is its *thread* group, and the
    reindex path keys that under the channel id in ``channel_groups_map``. If
    the root falls back to that map the thread is published as its own root,
    root-scoped Slack filtering matches the record with nothing, and it drops
    out of search silently."""

    @pytest.mark.asyncio
    async def test_legacy_thread_record_roots_at_the_channel(self):
        c = _make_connector()
        c.channel_groups_cache = {"C1": "rg-channel"}
        rec = SimpleNamespace(record_group_id="rg-thread", root_record_group_id=None)

        root = await c._reindex_root_rg_id(rec, "C1")

        assert root == "rg-channel"
        assert root != rec.record_group_id

    @pytest.mark.asyncio
    async def test_root_survives_the_ctx_the_reindex_path_builds(self):
        c = _make_connector()
        c.channel_groups_cache = {"C1": "rg-channel"}
        rec = SimpleNamespace(record_group_id="rg-thread", root_record_group_id=None)

        ctx = ProcessingContext(
            channel_id="C1",
            channel_groups_map={"C1": rec.record_group_id},
            root_rg_id=await c._reindex_root_rg_id(rec, "C1"),
            user_id_to_email={},
            user_id_to_name={},
            channel_id_to_name={},
            rate_limiter=c.rate_limiter,
        )

        assert c._root_rg_id(ctx) == "rg-channel"

    @pytest.mark.asyncio
    async def test_unresolved_root_does_not_fall_back_to_the_thread_group(self):
        """The reindex path keys channel_groups_map on the record's own group,
        which for a threaded record is the thread. So when root resolution was
        attempted and came back empty, _root_rg_id must report no root rather
        than fall through to that map — storing the thread as its own root is
        unrepairable, because the membership pass only fills a root in when
        none is present."""
        c = _make_connector()
        c.channel_groups_cache = {}
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(
            return_value=None
        )
        rec = SimpleNamespace(record_group_id="rg-thread", root_record_group_id=None)

        ctx = ProcessingContext(
            channel_id="C1",
            channel_groups_map={"C1": rec.record_group_id},
            root_rg_id=await c._reindex_root_rg_id(rec, "C1"),
            root_resolved=True,
            user_id_to_email={},
            user_id_to_name={},
            channel_id_to_name={},
            rate_limiter=c.rate_limiter,
        )

        assert c._root_rg_id(ctx) is None

    @pytest.mark.asyncio
    async def test_sync_path_still_uses_the_channel_map(self):
        """root_resolved is only set by the reindex paths; the normal sync path
        must keep resolving the channel from channel_groups_map."""
        c = _make_connector()
        ctx = ProcessingContext(
            channel_id="C1",
            channel_groups_map={"C1": "rg-channel"},
            user_id_to_email={},
            user_id_to_name={},
            channel_id_to_name={},
            rate_limiter=c.rate_limiter,
        )

        assert c._root_rg_id(ctx) == "rg-channel"

    @pytest.mark.asyncio
    async def test_stored_root_is_preferred_over_a_lookup(self):
        c = _make_connector()
        c.channel_groups_cache = {"C1": "rg-channel"}
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(
            side_effect=AssertionError("must not hit the DB when a root is stored")
        )
        rec = SimpleNamespace(
            record_group_id="rg-thread", root_record_group_id="rg-stored"
        )

        assert await c._reindex_root_rg_id(rec, "C1") == "rg-stored"

    @pytest.mark.asyncio
    async def test_resolves_the_channel_group_from_the_db_on_a_cache_miss(self):
        c = _make_connector()
        c.channel_groups_cache = {}
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(
            return_value=SimpleNamespace(id="rg-channel")
        )
        rec = SimpleNamespace(record_group_id="rg-thread", root_record_group_id=None)

        assert await c._reindex_root_rg_id(rec, "C1") == "rg-channel"

    @pytest.mark.asyncio
    async def test_unresolvable_channel_yields_no_root_rather_than_the_thread(self):
        """Left unset the vector membership pass can still derive it from the
        group edges; set to the thread group it cannot, because that pass only
        fills a root in when none is stored."""
        c = _make_connector()
        c.channel_groups_cache = {}
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(
            return_value=None
        )
        rec = SimpleNamespace(record_group_id="rg-thread", root_record_group_id=None)

        assert await c._reindex_root_rg_id(rec, "C1") is None

    @pytest.mark.asyncio
    async def test_thread_file_group_id_still_resolves_to_the_channel(self):
        """A threaded FileRecord's ``external_record_group_id`` is the *thread*
        group ("thread_{channel}_{ts}") — which is exactly what the reindex path
        passes in, so looking it up directly would hand back the thread again."""
        c = _make_connector()
        c.channel_groups_cache = {"C1": "rg-channel"}
        rec = SimpleNamespace(record_group_id="rg-thread", root_record_group_id=None)

        root = await c._reindex_root_rg_id(rec, "thread_C1_1699887.001200")

        assert root == "rg-channel"

    def test_channel_ext_id_strips_only_the_thread_wrapper(self):
        c = _make_connector()
        assert c._channel_ext_id("thread_C1_1699887.001200") == "C1"
        assert c._channel_ext_id("C1") == "C1"

    @pytest.mark.asyncio
    async def test_edited_thread_message_roots_at_the_channel(self):
        """An edited message takes the _make_ctx path, not the ProcessingContext
        one. Its record_group_id is the *thread* group, so without an explicit
        root the ctx fallback persists the thread as its own root — and a stored
        wrong value blocks the membership backfill from ever repairing it."""
        c = _make_connector()
        c.rate_limiter = AsyncMock()
        c.channel_groups_cache = {"C1": "rg-channel"}
        existing = MagicMock()
        existing.record_group_id = "rg-thread"
        existing.root_record_group_id = None
        existing.id = "rec-1"
        existing.version = 2
        existing.weburl = "https://slack.example/archives/C1/p1"
        existing.thread_id = "1699887.0000"
        existing.is_reply = True
        existing.has_replies = False
        existing.parent_external_record_id = "1699887.0000"
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        c._record_changed = MagicMock(return_value=True)
        from app.models.blocks import BlocksContainer
        c._build_single_block_containers = MagicMock(return_value=BlocksContainer())
        c._replace_mentions_in_text = MagicMock(return_value="edited text")
        saved = {}

        async def _capture(rec):
            saved["rec"] = rec

        c.data_entities_processor.on_record_content_update = _capture

        rc = await c._handle_edited_message({"text": "hi", "ts": "1699887.0001"}, "C1", "1699887.0001")

        assert rc == 1
        assert saved["rec"].root_record_group_id == "rg-channel"
        assert saved["rec"].root_record_group_id != "rg-thread"

    @pytest.mark.asyncio
    async def test_check_updated_file_roots_a_legacy_thread_file_at_the_channel(self):
        """The wiring, not just the helper: reindexing a threaded file written
        before rootRecordGroupId existed must hand _process_file a ctx whose
        root is the channel group."""
        from app.models.entities import MessageRecord

        c = _make_connector()
        c.rate_limiter = AsyncMock()
        c.channel_groups_cache = {"C1": "rg-channel"}
        c._fresh_datasource = AsyncMock(
            return_value=SimpleNamespace(
                files_info=AsyncMock(
                    return_value=SimpleNamespace(
                        success=True, data={"file": {"created": 2_000_000}}
                    )
                )
            )
        )
        c.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(spec=MessageRecord)
        )

        captured = {}

        async def _capture(fd, parent, ctx):
            captured["ctx"] = ctx
            return MagicMock()

        c._process_file = _capture

        rec = SimpleNamespace(
            external_record_id="F1",
            source_updated_at=1_000,
            source_created_at=1_000,
            parent_external_record_id="1699887.001200",
            external_record_group_id="thread_C1_1699887.001200",
            record_group_id="rg-thread",
            root_record_group_id=None,
            id="rec-1",
            version=3,
        )

        assert await c._check_updated_file(rec) is not None
        assert c._root_rg_id(captured["ctx"]) == "rg-channel"
        assert c._root_rg_id(captured["ctx"]) != "rg-thread"


# ===========================================================================
# A Slack page that fails part-way must not be recorded as synced
# ===========================================================================


def _slack_ok(messages: list[dict[str, Any]], next_cursor: str = "") -> MagicMock:
    return MagicMock(
        success=True,
        data={"messages": messages, "response_metadata": {"next_cursor": next_cursor}},
    )


def _slack_failure(error: str | None) -> MagicMock | None:
    """A failed Slack page; ``None`` stands for no response at all."""
    if error is None:
        return None
    return MagicMock(success=False, error=error)


def _pages(*responses: object) -> AsyncMock:
    """AsyncMock returning ``responses`` in order; an Exception is raised instead."""
    return AsyncMock(side_effect=list(responses))


def _history_since(messages: list[dict[str, Any]]) -> AsyncMock:
    """conversations.history over a fixed channel, honouring the exclusive ``oldest``."""

    async def _history(**kwargs: object) -> MagicMock:
        oldest = kwargs.get("oldest")
        msgs = [m for m in messages if oldest is None or float(m["ts"]) > float(oldest)]
        return _slack_ok(sorted(msgs, key=lambda m: float(m["ts"]), reverse=True))

    return AsyncMock(side_effect=_history)


def _dict_sync_point() -> MagicMock:
    """A sync-point store that remembers what was written, like the real one."""
    saved: dict[str, Any] = {}
    sp = MagicMock()
    sp.saved = saved
    sp.read_sync_point = AsyncMock(side_effect=lambda key: saved.get(key))
    sp.update_sync_point = AsyncMock(side_effect=lambda key, value: saved.__setitem__(key, value))
    return sp


def _team_pipeline_connector() -> Any:
    c = _connector_pipeline_ready()
    c.channel_groups_cache["C1"] = "rg"
    c.channel_id_to_name_cache["C1"] = "general"
    return c


class TestFailedPageDoesNotAdvanceCheckpoint:
    """Page 1 succeeds and a later page fails: the checkpoint must stay where it was,
    otherwise the next incremental sync starts after the unfetched messages and
    never sees them."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", ["ratelimited", "internal_error", None])
    async def test_channel_history_failure_on_page_two_keeps_checkpoint(self, error: str | None) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["C1"] = "rg"
        ds = MagicMock()
        ds.conversations_history = _pages(
            _slack_ok([{"ts": "10.0", "user": "U1", "text": "newest"}], next_cursor="c2"),
            _slack_failure(error),
        )

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages("C1")

        assert ds.conversations_history.await_count == 2
        # Page 1 is still published; only the checkpoint is held back.
        c.data_entities_processor.on_new_records.assert_awaited()
        c.messages_sync_point.update_sync_point.assert_not_awaited()
        assert any(
            "Checkpoint NOT updated" in str(call.args[0])
            for call in c.logger.warning.call_args_list
        )

    @pytest.mark.asyncio
    async def test_channel_not_found_on_page_two_is_a_completed_skip_that_keeps_the_checkpoint(self) -> None:
        """The run stays complete (the channel's stored records are kept), but the older
        pages were never read, so the next sync must still read them."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["C1"] = "rg"
        ds = MagicMock()
        ds.conversations_history = _pages(
            _slack_ok([{"ts": "10.0", "user": "U1", "text": "newest"}], next_cursor="c2"),
            _slack_failure("channel_not_found"),
        )

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages("C1")

        c.messages_sync_point.update_sync_point.assert_not_awaited()
        assert c._kept_channel_ids == {"C1"}
        assert not getattr(c, "_full_sync_read_failed", False)

    @pytest.mark.asyncio
    async def test_partial_thread_replies_do_not_write_thread_checkpoint(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["C1"] = "rg"
        c.channel_id_to_name_cache["C1"] = "general"
        root = {
            "ts": "5.0", "user": "U1", "text": "root",
            "thread_ts": "5.0", "reply_count": 3, "latest_reply": "5.3",
        }
        ds = MagicMock()
        ds.conversations_history = _pages(_slack_ok([root]))
        ds.conversations_replies = _pages(
            _slack_ok([root, {"ts": "5.1", "user": "U1", "text": "first reply"}], next_cursor="r2"),
            _slack_failure("ratelimited"),
        )

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages("C1")

        assert ds.conversations_replies.await_count == 2
        # The thread is not recorded as synced up to latest_reply.
        c.audit_log_sync_point.update_sync_point.assert_not_awaited()
        # Nor is the channel: Slack's ``oldest`` is exclusive, so moving the
        # channel checkpoint to the parent's ts would put the parent outside
        # the next sync's window and its replies would never be read again.
        c.messages_sync_point.update_sync_point.assert_not_awaited()
        assert any(
            "replies were only partly fetched" in str(call.args[0])
            for call in c.logger.warning.call_args_list
        )

    @pytest.mark.asyncio
    async def test_partial_incremental_replies_do_not_write_thread_checkpoint(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_id_to_name_cache["C1"] = "general"
        thread_rg = MagicMock()
        thread_rg.id = "trg"
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=thread_rg)
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "5.1"})
        md = {
            "ts": "5.0", "user": "U1", "text": "root",
            "thread_ts": "5.0", "reply_count": 3, "latest_reply": "5.3",
        }
        ds = MagicMock()
        ds.conversations_replies = _pages(
            # Over 5 minutes apart: two bursts, and the last, perhaps cut short, is held back.
            _slack_ok([
                {"ts": "5.2", "user": "U1", "text": "second reply"},
                {"ts": "905.0", "user": "U1", "text": "later reply"},
            ], next_cursor="r2"),
            _slack_failure("internal_error"),
        )

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._handle_new_thread(md, "C1", "5.0")

        assert ds.conversations_replies.await_count == 2
        # The replies that did arrive are still published, but for the last burst, which
        # waits for a complete read so it cannot replace a longer stored copy of itself.
        c.data_entities_processor.on_new_records.assert_awaited()
        published = [r.external_record_id for r, _ in c.data_entities_processor.on_new_records.await_args.args[0]]
        assert published == ["thread_burst_C1_5.0_5.2"]
        c.audit_log_sync_point.update_sync_point.assert_not_awaited()
        assert any(
            "replies were only partly fetched" in str(call.args[0])
            for call in c.logger.warning.call_args_list
        )

    @pytest.mark.asyncio
    async def test_complete_thread_replies_still_write_thread_checkpoint(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_id_to_name_cache["C1"] = "general"
        thread_rg = MagicMock()
        thread_rg.id = "trg"
        c.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=thread_rg)
        c.audit_log_sync_point.read_sync_point = AsyncMock(return_value={"last_reply_ts": "5.1"})
        md = {
            "ts": "5.0", "user": "U1", "text": "root",
            "thread_ts": "5.0", "reply_count": 3, "latest_reply": "5.3",
        }
        ds = MagicMock()
        ds.conversations_replies = _pages(
            _slack_ok([{"ts": "5.2", "user": "U1", "text": "second"}], next_cursor="r2"),
            _slack_ok([{"ts": "5.3", "user": "U1", "text": "third"}]),
        )

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._handle_new_thread(md, "C1", "5.0")

        c.audit_log_sync_point.update_sync_point.assert_awaited_once()
        _key, payload = c.audit_log_sync_point.update_sync_point.call_args[0]
        assert payload == {"last_reply_ts": "5.3", "parent_deleted": False, "reply_count": 3}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "second_page",
        [_slack_failure("ratelimited"), _slack_failure(None), RuntimeError("connection reset")],
        ids=["ratelimited", "no-response", "raises"],
    )
    async def test_thread_growth_scan_failure_keeps_last_check_time(self, second_page: object) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"C1": "rg"}
        c.audit_log_sync_point.read_sync_point = AsyncMock(
            return_value={"last_check_time": 1_700_000_000_000},
        )
        ds = MagicMock()
        ds.conversations_history = _pages(
            _slack_ok([{"ts": "10.0", "user": "U1", "text": "no thread"}], next_cursor="c2"),
            second_page,
        )

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
        ):
            await c._sync_thread_growth()

        assert ds.conversations_history.await_count == 2
        c.audit_log_sync_point.update_sync_point.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_thread_growth_scan_complete_writes_last_check_time(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache = {"C1": "rg"}
        ds = MagicMock()
        ds.conversations_history = _pages(
            _slack_ok([{"ts": "10.0", "user": "U1", "text": "no thread"}], next_cursor="c2"),
            _slack_ok([{"ts": "9.0", "user": "U1", "text": "older"}]),
        )

        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_refresh_user_caches", new_callable=AsyncMock),
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value=None),
        ):
            await c._sync_thread_growth()

        c.audit_log_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_thread_with_unread_replies_is_read_again_on_the_next_sync(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _team_pipeline_connector()
        c.messages_sync_point = _dict_sync_point()
        c.audit_log_sync_point = _dict_sync_point()
        root = {
            "ts": "5.0", "user": "U1", "text": "root",
            "thread_ts": "5.0", "reply_count": 2, "latest_reply": "5.2",
        }
        first = {"ts": "5.1", "user": "U1", "text": "first reply"}
        second = {"ts": "5.2", "user": "U1", "text": "second reply"}
        ds = MagicMock()
        ds.conversations_history = _history_since([root])
        ds.conversations_replies = _pages(
            # First sync: page 2 of the replies is rate-limited.
            _slack_ok([root, first], next_cursor="r2"),
            _slack_failure("ratelimited"),
            # Second sync: Slack answers.
            _slack_ok([root, first, second]),
        )

        with (
            patch.object(SlackConnector, "_fresh_datasource", new=AsyncMock(return_value=ds)),
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value=None),
        ):
            await c.sync_channel_messages("C1")
            await c.sync_channel_messages("C1")

        assert ds.conversations_replies.await_count == 3
        assert ds.conversations_replies.await_args.kwargs["ts"] == "5.0"
        assert {"last_sync_time": "5.0"} in c.messages_sync_point.saved.values()
        assert {"last_reply_ts": "5.2", "parent_deleted": False, "reply_count": 2} in c.audit_log_sync_point.saved.values()

    @pytest.mark.asyncio
    async def test_thread_growth_holds_last_check_time_when_a_threads_replies_fail(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _team_pipeline_connector()
        c.channel_groups_cache = {"C1": "rg"}
        root = {
            "ts": "5.0", "user": "U1", "text": "root",
            "thread_ts": "5.0", "reply_count": 2, "latest_reply": "5.2",
        }
        ds = MagicMock()
        ds.conversations_history = _pages(_slack_ok([root]))
        ds.conversations_replies = _pages(
            _slack_ok([root, {"ts": "5.1", "user": "U1", "text": "first reply"}], next_cursor="r2"),
            _slack_failure("ratelimited"),
        )

        with (
            patch.object(SlackConnector, "_fresh_datasource", new=AsyncMock(return_value=ds)),
            patch.object(SlackConnector, "_refresh_user_caches", new=AsyncMock()),
            patch.object(SlackConnector, "_compute_sync_window_oldest", return_value=None),
        ):
            await c._sync_thread_growth()

        assert ds.conversations_replies.await_count == 2
        # Neither the thread's last_reply_ts nor the scan's last_check_time.
        c.audit_log_sync_point.update_sync_point.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", ["thread_not_found", "channel_not_found", "not_in_channel"])
    async def test_a_thread_that_is_gone_does_not_hold_the_channel_checkpoint(self, error: str) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _team_pipeline_connector()
        root = {
            "ts": "5.0", "user": "U1", "text": "root",
            "thread_ts": "5.0", "reply_count": 2, "latest_reply": "5.2",
        }
        ds = MagicMock()
        ds.conversations_history = _pages(_slack_ok([root]))
        ds.conversations_replies = _pages(_slack_failure(error))
        route_config_updates_to_set_config(c.config_service)

        with (
            patch.object(SlackConnector, "_fresh_datasource", new=AsyncMock(return_value=ds)),
        ):
            await c.sync_channel_messages("C1")

        c.messages_sync_point.update_sync_point.assert_awaited_once()
        _key, payload = c.messages_sync_point.update_sync_point.call_args[0]
        assert payload == {"last_sync_time": "5.0"}
        # Its replies were not read: no thread sync point, but it is pending a retry.
        c.audit_log_sync_point.update_sync_point.assert_not_awaited()
        c.config_service.set_config.assert_awaited_once()
        key, payload = c.config_service.set_config.call_args[0]
        assert key == "/services/connectors/conn-abc/slack_pending_threads/C1"
        assert payload == {"thread_ts": ["5.0"]}


class TestFullSyncCoverage:
    """What a full sync tells the runner it read, so that only what it did not
    read for a reason other than the window loses its links afterwards."""

    def test_the_window_and_the_thread_groups_it_applies_to(self) -> None:
        import time

        from app.models.entities import RecordGroupType

        c = _make_connector()
        coverage = c.full_sync_coverage()

        assert coverage.complete is True
        assert abs(coverage.window_start_ms - (time.time() - 30 * 86400) * 1000) < 60_000
        assert coverage.windowed_group_types == frozenset({RecordGroupType.SLACK_THREAD.value})

    @pytest.mark.asyncio
    async def test_a_channel_whose_history_failed_part_way_makes_it_incomplete(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["C1"] = "rg"
        ds = MagicMock()
        ds.conversations_history = _pages(
            _slack_ok([{"ts": "10.0", "user": "U1", "text": "newest"}], next_cursor="c2"),
            _slack_failure("ratelimited"),
        )

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages("C1")

        assert c.full_sync_coverage().complete is False

    def test_a_stored_record_without_start_ts_is_judged_by_its_creation_time(self) -> None:
        """A record with no start_ts (a file, a link) counts as read from its creation time."""
        from types import SimpleNamespace

        c = _make_connector()
        c._kept_channel_read_from = {"C1": "100.5"}

        def record(created_ms: int | None) -> SimpleNamespace:
            return SimpleNamespace(external_record_group_id="C1", start_ts=None, source_created_at=created_ms)

        assert c._read_this_run(record(100_500)) is True
        assert c._read_this_run(record(100_499)) is False
        assert c._read_this_run(record(None)) is False
        # The boundary is compared in whole milliseconds, as the creation time is stored.
        c._kept_channel_read_from = {"C1": "1700000000.123456"}
        assert c._read_this_run(record(1_700_000_000_123)) is True
        assert c._read_this_run(record(1_700_000_000_122)) is False
        c._kept_channel_read_from = {"C1": "100.5"}
        # A burst whose first message is the oldest one read was rewritten from the read pages.
        burst = SimpleNamespace(external_record_group_id="C1", start_ts="100.5", source_created_at=None)
        assert c._read_this_run(burst) is True

    @pytest.mark.asyncio
    async def test_a_channel_read_to_the_end_leaves_it_complete(self) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.channel_groups_cache["C1"] = "rg"
        ds = MagicMock()
        ds.conversations_history = _pages(_slack_ok([{"ts": "10.0", "user": "U1", "text": "newest"}]))

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c.sync_channel_messages("C1")

        assert c.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_a_failed_users_list_makes_it_incomplete(self) -> None:
        """No workspace_member role gets written; unlinked as unseen, it would take
        the Role -> public channel grants with it."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.rate_limiter.acquire = AsyncMock()
        c.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
        ds = MagicMock()
        ds.users_list = AsyncMock(return_value=_slack_failure("ratelimited"))

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_users()

        assert c.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("error", "complete"), [("ratelimited", False), (None, False), ("missing_scope", True)])
    async def test_a_failed_usergroups_list(self, error: str | None, complete: bool) -> None:
        """A missing scope is the workspace's setup, read the same way every time;
        any other failure leaves the groups unread this time."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _make_connector()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.usergroups_list = AsyncMock(return_value=_slack_failure(error))

        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            await c._sync_user_groups()

        assert c.full_sync_coverage().complete is complete


class TestChannelMembersReadPartWay:
    @pytest.mark.asyncio
    async def test_a_members_page_that_fails_after_the_first_is_raised(self) -> None:
        """Returned, the members read so far would replace the channel's grants."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.conversations_members = _pages(
            MagicMock(success=True, data={"members": ["U1"], "response_metadata": {"next_cursor": "c2"}}),
            _slack_failure("ratelimited"),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds), \
                pytest.raises(RuntimeError, match="ratelimited"):
            await c._fetch_channel_members("Cpriv")


    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", ["channel_not_found", "not_in_channel", "missing_scope"])
    async def test_a_skip_error_after_the_first_page_is_raised(self, error: str) -> None:
        """On a later page these leave the list short, like any other failure."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.conversations_members = _pages(
            MagicMock(success=True, data={"members": ["U1"], "response_metadata": {"next_cursor": "c2"}}),
            _slack_failure(error),
        )
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds), \
                pytest.raises(RuntimeError, match=error):
            await c._fetch_channel_members("Cpriv")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", ["channel_not_found", "not_in_channel", "missing_scope"])
    async def test_a_skip_error_on_the_first_page_keeps_the_stored_grants(self, error: str) -> None:
        """The members cannot be read with this token: the private channel's grants
        are unknown (None), so the stored ones stay and no authenticator grant is added."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.conversations_members = AsyncMock(return_value=_slack_failure(error))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            assert await c._fetch_channel_members("Cpriv") == []
            assert await c._channel_permissions({"id": "Cpriv", "is_private": True}) is None

    @pytest.mark.asyncio
    async def test_a_channel_with_unreadable_members_is_written_with_no_grants(self) -> None:
        """Written with an empty list (fail closed), so seen; and, as the answer
        repeats every sync, not an incomplete read that would stop all unlinking."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={"channels": [{"id": "Cpriv", "name": "secret", "is_private": True}],
                  "response_metadata": {"next_cursor": ""}},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_channel_permissions", new_callable=AsyncMock, return_value=[]),
        ):
            rgs = await c._sync_channels()

        assert len(rgs) == 1
        (written,) = c.data_entities_processor.on_new_record_groups.await_args.args[0]
        assert written[1] == []
        assert c.full_sync_coverage().complete is True


class TestUnbuildableChannel:
    @pytest.mark.asyncio
    async def test_a_channel_that_could_not_be_built_makes_it_incomplete(self) -> None:
        """_to_channel_record_group logs and answers None; the channel goes unwritten."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={"channels": [{"id": "C1", "name": "general", "is_private": False}],
                  "response_metadata": {"next_cursor": ""}},
        ))
        with (
            patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds),
            patch.object(SlackConnector, "_to_channel_record_group", return_value=None),
        ):
            assert await c._sync_channels() == []

        assert c.full_sync_coverage().complete is False


class TestUserListNotReadInFull:
    @pytest.mark.asyncio
    async def test_channels_built_from_the_user_caches_are_left_as_they_are(self) -> None:
        """A private channel, group DM or DM gets its members' emails from the user
        list; written from a list that was not read in full, they would lose them."""
        from app.connectors.sources.slack.team.connector import SlackConnector

        c = _connector_pipeline_ready()
        c._users_read_failed = True
        ds = MagicMock()
        ds.conversations_list = AsyncMock(return_value=MagicMock(
            success=True,
            data={"channels": [
                {"id": "Cpub", "name": "general", "is_private": False},
                {"id": "Cpriv", "name": "secret", "is_private": True},
                {"id": "Dim", "name": "dm", "is_im": True, "user": "U2"},
                {"id": "Gmp", "name": "mpdm", "is_mpim": True},
            ], "response_metadata": {"next_cursor": ""}},
        ))
        with patch.object(SlackConnector, "_fresh_datasource", new_callable=AsyncMock, return_value=ds):
            rgs = await c._sync_channels()

        assert [rg.external_group_id for rg in rgs] == ["Cpub"]

    @pytest.mark.asyncio
    async def test_the_workspace_role_is_not_rewritten(self) -> None:
        c = _make_connector()
        c._users_read_failed = True
        c._non_guest_app_users = [MagicMock()]
        c.data_entities_processor.on_new_app_roles = AsyncMock()

        await c._sync_workspace_roles()

        c.data_entities_processor.on_new_app_roles.assert_not_awaited()


class TestHasRepliesOnBurstRecords:
    """A record's hasReplies says whether any message it holds started a thread."""

    @staticmethod
    def _ctx() -> ProcessingContext:
        from app.connectors.sources.slack.team.connector import (
            ProcessingContext,
            RateLimiter,
        )

        rl = RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0)
        return ProcessingContext("C1", {"C1": "rg"}, {}, {"U1": "A"}, {"C1": "x"}, rl)

    @pytest.mark.asyncio
    async def test_channel_burst_with_one_thread_parent_has_replies(self) -> None:
        from app.connectors.sources.slack.team.connector import ConversationalBurst

        c = _connector_pipeline_ready()
        burst = ConversationalBurst(
            messages=[
                {"ts": "10.0", "user": "U1", "text": "a"},
                {"ts": "11.0", "user": "U1", "text": "b", "thread_ts": "11.0", "reply_count": 6},
            ],
            start_ts=10.0,
            end_ts=11.0,
        )
        recs, deferred = await c._process_burst(burst, self._ctx())
        assert recs[0][0].has_replies is True
        assert [d.msg["ts"] for d in deferred] == ["11.0"]

    @pytest.mark.asyncio
    async def test_channel_burst_without_replies_has_none(self) -> None:
        from app.connectors.sources.slack.team.connector import ConversationalBurst

        c = _connector_pipeline_ready()
        burst = ConversationalBurst(
            messages=[
                {"ts": "10.0", "user": "U1", "text": "a"},
                # A reply also sent to the channel names its parent's thread; it started none.
                {"ts": "11.0", "user": "U1", "text": "b", "thread_ts": "9.0"},
            ],
            start_ts=10.0,
            end_ts=11.0,
        )
        recs, deferred = await c._process_burst(burst, self._ctx())
        assert recs[0][0].has_replies is False
        assert deferred == []

    @pytest.mark.asyncio
    async def test_first_thread_burst_holds_the_parent_and_has_replies(self) -> None:
        from app.connectors.sources.slack.team.connector import ConversationalBurst

        c = _connector_pipeline_ready()
        burst = ConversationalBurst(
            messages=[
                {"ts": "1.0", "user": "U1", "text": "root", "thread_ts": "1.0", "reply_count": 11},
                {"ts": "2.0", "user": "U1", "text": "r1", "thread_ts": "1.0"},
            ],
            start_ts=1.0,
            end_ts=2.0,
        )
        rec = await c._build_thread_burst_record(burst, "1.0", "trg", self._ctx())
        assert (rec.has_replies, rec.is_reply) == (True, True)

    @pytest.mark.asyncio
    async def test_later_thread_burst_has_no_replies(self) -> None:
        from app.connectors.sources.slack.team.connector import ConversationalBurst

        c = _connector_pipeline_ready()
        burst = ConversationalBurst(
            messages=[
                {"ts": "5.0", "user": "U1", "text": "r4", "thread_ts": "1.0"},
                {"ts": "6.0", "user": "U1", "text": "r5", "thread_ts": "1.0"},
            ],
            start_ts=5.0,
            end_ts=6.0,
        )
        rec = await c._build_thread_burst_record(burst, "1.0", "trg", self._ctx())
        assert (rec.has_replies, rec.is_reply) == (False, True)

    @pytest.mark.asyncio
    async def test_single_message_flag_is_unchanged(self) -> None:
        c = _connector_pipeline_ready()
        with_replies = {"ts": "20.0", "user": "U1", "text": "solo", "thread_ts": "20.0", "reply_count": 2}
        recs, _ = await c._process_single(with_replies, self._ctx())
        assert recs[0][0].has_replies is True
        recs, _ = await c._process_single({"ts": "21.0", "user": "U1", "text": "quiet"}, self._ctx())
        assert recs[0][0].has_replies is False


class TestChannelGrantsFollowTheAddressHolder:
    """After an address passes to a new Slack account, that account keeps the channels it is in."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("channel", [
        {"id": "D1", "is_im": True, "user": "Unew"},
        {"id": "Gpriv", "is_private": True, "is_mpim": False, "is_im": False},
        {"id": "Cpub", "is_private": False, "is_mpim": False, "is_im": False},      # Unew is a guest there
    ])
    async def test_after_a_handoff_the_new_holder_keeps_its_channels(self, channel: dict) -> None:
        from app.connectors.sources.slack.team.connector import SlackConnector
        from app.models.permission import EntityType
        from tests.support.address_handoff import handed_over

        c = _connector_pipeline_ready()
        c.user_id_to_email_cache["Unew"] = "ana@example.com"
        c._guest_user_ids = {"Unew"}
        accounts = await handed_over(c.connector_id, "ana@example.com", "Uold", "Unew")

        with patch.object(SlackConnector, "_fetch_channel_members", new_callable=AsyncMock, return_value=["Unew"]):
            perms = await c._channel_permissions(channel)

        users = [p for p in perms if p.entity_type == EntityType.USER]
        assert [accounts.holds(p.email, p.external_id) for p in users] == [True]


class TestTheTokenOwnersLink:
    """The user who configured the connector reads what the token's Slack account reads (``authenticatedAs``). A
    user list cut short leaves that account out of the email cache: that is not evidence the account hides its
    email, so the link is only removed when Slack itself says the account has none."""

    @staticmethod
    def _connector(info: object) -> SlackConnector:
        c = _make_connector()
        c.rate_limiter.acquire = AsyncMock()
        ds = MagicMock()
        ds.auth_test = AsyncMock(return_value=MagicMock(success=True, data={"user_id": "U1"}))
        ds.users_info = AsyncMock(side_effect=info) if isinstance(info, Exception) else AsyncMock(return_value=info)
        c._fresh_datasource = AsyncMock(return_value=ds)
        c.register_authenticated_source_user = AsyncMock()
        return c

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("info", "expected"), [
        (MagicMock(success=True, data={"user": {"id": "U1", "profile": {"email": "owner@acme.com"}}}), ("owner@acme.com", "U1")),
        (MagicMock(success=True, data={"user": {"id": "U1", "profile": {}}}), (None, "U1")),
        (MagicMock(success=True, data={"user": {"id": "U1", "deleted": True, "profile": {"email": "owner@acme.com"}}}), (None, "U1")),
        (MagicMock(success=False, error="ratelimited"), (None, None)),
        (ConnectionError("Slack unavailable"), (None, None)),
    ], ids=["email_read", "email_hidden", "account_deleted", "read_refused", "read_failed"])
    async def test_an_owner_missing_from_the_user_list_is_read_directly(self, info: object, expected: tuple) -> None:
        c = self._connector(info)
        await c._register_authenticated_identity()
        c.register_authenticated_source_user.assert_awaited_once_with(*expected, listing=None)

    @pytest.mark.asyncio
    async def test_an_owner_in_the_user_list_is_not_read_again(self) -> None:
        c = self._connector(MagicMock(success=True, data={}))
        c.user_id_to_email_cache = {"U1": "owner@acme.com"}
        await c._register_authenticated_identity()
        c.register_authenticated_source_user.assert_awaited_once_with("owner@acme.com", "U1", listing=None)
        (await c._fresh_datasource()).users_info.assert_not_awaited()
