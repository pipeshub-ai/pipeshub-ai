"""Unit tests for app.utils.fetch_slack_nearby_messages."""

# ruff: noqa: ANN201, ANN202, ANN401

from __future__ import annotations

import importlib
import sys
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.interface.graph_db_provider import AccessCheck

# conftest.py may register a MagicMock for ``langchain_core`` when the package is
# absent, which breaks ``@tool`` on fetch_slack_nearby_messages. Provide a stub.
_LC_SHIMMED = False
if isinstance(sys.modules.get("langchain_core"), MagicMock):

    def _minimal_lc_tool(tool_name: str, args_schema: Any = None) -> object:
        def _decorator(fn: Any) -> object:
            class _AsyncToolShim:
                name = tool_name

                async def ainvoke(
                    self, tool_input: dict[str, Any], config: Any = None,
                ) -> Any:
                    return await fn(**tool_input)

            return _AsyncToolShim()

        return _decorator

    _lc_pkg = types.ModuleType("langchain_core")
    _lc_tools = types.ModuleType("langchain_core.tools")
    _lc_tools.tool = _minimal_lc_tool
    _lc_pkg.tools = _lc_tools
    sys.modules["langchain_core"] = _lc_pkg
    sys.modules["langchain_core.tools"] = _lc_tools
    _LC_SHIMMED = True

if _LC_SHIMMED and "app.utils.fetch_slack_nearby_messages" in sys.modules:
    fsn = importlib.reload(sys.modules["app.utils.fetch_slack_nearby_messages"])
else:
    from app.utils import fetch_slack_nearby_messages as fsn


def _slack_data_source_mock(**methods: Any) -> AsyncMock:
    """AsyncMock SlackDataSource with default team_info for weburl resolution."""
    mock_ds = AsyncMock()
    mock_ds.team_info = AsyncMock(
        return_value=MagicMock(
            success=True,
            data={"team": {"domain": "acme", "id": "T1"}},
        )
    )
    mock_ds.auth_test = AsyncMock(
        return_value=MagicMock(success=True, data={"team_id": "T1"})
    )
    for name, impl in methods.items():
        setattr(mock_ds, name, impl)
    return mock_ds



class TestIsoTimestampParsing:
    def test_iso_to_slack_ts_utc_z(self):
        assert fsn._iso_to_slack_ts("2023-11-14T22:13:20Z") == "1700000000.000000"

    def test_iso_to_slack_ts_with_offset(self):
        # 22:13:20 +05:30 == 16:43:20 UTC; same instant as 1699980200 epoch seconds
        assert fsn._iso_to_slack_ts("2023-11-14T22:13:20+05:30") == "1699980200.000000"

    def test_naive_timestamp_defaults_to_utc(self):
        assert fsn._iso_to_slack_ts("2023-11-14T22:13:20") == "1700000000.000000"

    def test_naive_timestamp_uses_timezone_param(self):
        # 22:13 EST (UTC-5 on 2023-11-14) == 03:13 UTC next day
        assert (
            fsn._iso_to_slack_ts("2023-11-14T22:13:20", "America/New_York")
            == "1700018000.000000"
        )

    def test_invalid_timestamp_raises(self):
        with pytest.raises(fsn.SlackTimestampError):
            fsn._iso_to_slack_ts("not-a-date")

    def test_invalid_timezone_raises(self):
        with pytest.raises(fsn.SlackTimestampError):
            fsn._iso_to_slack_ts("2023-11-14T22:13:20", "Not/A/Zone")


class TestSlackTsToIso:
    def test_converts_slack_ts(self):
        assert fsn._slack_ts_to_iso("1700000000.000000") == "2023-11-14T22:13:20Z"

    def test_invalid_ts_returns_none(self):
        assert fsn._slack_ts_to_iso("not-a-ts") is None
        assert fsn._slack_ts_to_iso("") is None

    def test_non_positive_ts_returns_none(self):
        assert fsn._slack_ts_to_iso("0") is None
        assert fsn._slack_ts_to_iso("-1.0") is None

    def test_fromtimestamp_failure_returns_none(self):
        # Platform overflow on extreme epoch seconds (no mock: datetime is immutable in 3.12+)
        assert fsn._slack_ts_to_iso("1e100") is None


class TestParseIsoTimestamp:
    def test_empty_timestamp_raises(self):
        with pytest.raises(fsn.SlackTimestampError, match="timestamp is required"):
            fsn._parse_iso_timestamp("")
        with pytest.raises(fsn.SlackTimestampError, match="timestamp is required"):
            fsn._parse_iso_timestamp("   ")

    def test_non_string_raises(self):
        with pytest.raises(fsn.SlackTimestampError):
            fsn._parse_iso_timestamp(None)  # type: ignore[arg-type]


class TestSlackMessageWeburl:
    def test_workspace_domain_archive_link(self):
        url = fsn._slack_message_weburl(
            "C123",
            "1000.000100",
            workspace_domain="acme",
            team_id="T1",
        )
        assert url == "https://acme.slack.com/archives/C123/p1000000100"

    def test_client_url_without_workspace_domain(self):
        url = fsn._slack_message_weburl("C123", "1000.000100", team_id="T99")
        assert url == "https://app.slack.com/client/T99/C123/p1000000100"

class TestCoerceMessageLimit:
    def test_default_invalid_input(self):
        assert fsn._coerce_message_limit("bad") == fsn._DEFAULT_NEARBY_MESSAGE_LIMIT

    def test_clamps_high(self):
        assert fsn._coerce_message_limit(999) == fsn._MAX_NEARBY_MESSAGE_LIMIT


class TestSlackNearbyApiParams:
    def test_before_uses_latest_and_limit(self):
        params = fsn._slack_nearby_api_params(
            anchor_ts="1000.000000",
            direction="before",
            message_limit=5,
        )
        assert params.model_dump(exclude_none=True) == {
            "inclusive": True,
            "limit": 5,
            "latest": "1000.000000",
        }

    def test_after_uses_oldest_and_limit(self):
        params = fsn._slack_nearby_api_params(
            anchor_ts="1060.000000",
            direction="after",
            message_limit=10,
        )
        assert params.model_dump(exclude_none=True) == {
            "inclusive": True,
            "limit": 10,
            "oldest": "1060.000000",
        }


class TestReplaceMentionsInText:
    def test_replaces_user_mentions_from_cache(self):
        text = "<@U09MVJQF2GJ> Did you test <@U09F230NQL9>"
        out = fsn._replace_mentions_in_text(
            text,
            {"U09MVJQF2GJ": "Pat", "U09F230NQL9": "Sam"},
        )
        assert out == "@Pat Did you test @Sam"

    def test_uses_embedded_display_name_in_mention(self):
        text = "Hi <@U123|Nick>"
        out = fsn._replace_mentions_in_text(text, {})
        assert out == "Hi @Nick"

    def test_replaces_broadcast_mentions(self):
        text = "<!channel> meet at 12."
        assert fsn._replace_mentions_in_text(text, {}) == "@channel meet at 12."

    def test_empty_text_unchanged(self):
        assert fsn._replace_mentions_in_text("", {}) == ""

    def test_unknown_user_falls_back_to_id(self):
        assert fsn._replace_mentions_in_text("<@U999>", {}) == "@U999"

    def test_extract_user_mention_ids_empty(self):
        assert fsn._extract_user_mention_ids_from_text("") == set()
        assert fsn._extract_user_mention_ids_from_text("no mentions") == set()

    def test_extract_user_mention_ids(self):
        text = "<@U1> and <@W2|ext> plain"
        assert fsn._extract_user_mention_ids_from_text(text) == {"U1", "W2"}


class TestNextAnchorIsoTimestamp:
    def test_before_returns_oldest_message(self):
        messages = [
            fsn.SlackNearbyFormattedMessage(
                iso_timestamp="2023-11-14T22:10:00Z",
                channel_id="C123",
                weburl="https://example.com",
            ),
            fsn.SlackNearbyFormattedMessage(
                iso_timestamp="2023-11-14T22:12:00Z",
                channel_id="C123",
                weburl="https://example.com",
            ),
        ]
        assert (
            fsn._new_anchor_iso_timestamp(messages, "before")
            == "2023-11-14T22:10:00Z"
        )

    def test_after_returns_newest_message(self):
        messages = [
            fsn.SlackNearbyFormattedMessage(
                iso_timestamp="2023-11-14T22:10:00Z",
                channel_id="C123",
                weburl="https://example.com",
            ),
            fsn.SlackNearbyFormattedMessage(
                iso_timestamp="2023-11-14T22:12:00Z",
                channel_id="C123",
                weburl="https://example.com",
            ),
        ]
        assert (
            fsn._new_anchor_iso_timestamp(messages, "after")
            == "2023-11-14T22:12:00Z"
        )

    def test_empty_messages_returns_none(self):
        assert fsn._new_anchor_iso_timestamp([], "before") is None


@pytest.mark.asyncio
class TestResolveUserDisplayNames:
    async def test_skips_non_user_ids(self):
        mock_ds = _slack_data_source_mock()
        out = await fsn._resolve_user_display_names(mock_ds, {"W123", ""})
        assert out == {}
        mock_ds.users_info.assert_not_awaited()

    async def test_users_info_exception_continues(self):
        mock_ds = _slack_data_source_mock(
            users_info=AsyncMock(side_effect=RuntimeError("api down")),
        )
        out = await fsn._resolve_user_display_names(mock_ds, {"U1"})
        assert out == {}

    async def test_failed_response_skipped(self):
        mock_ds = _slack_data_source_mock(
            users_info=AsyncMock(return_value=MagicMock(success=False, data=None)),
        )
        assert await fsn._resolve_user_display_names(mock_ds, {"U1"}) == {}

    async def test_real_name_and_name_fallbacks(self):
        mock_ds = _slack_data_source_mock(
            users_info=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={"user": {"profile": {}, "name": "slackname"}},
                )
            ),
        )
        assert await fsn._resolve_user_display_names(mock_ds, {"U1"}) == {
            "U1": "slackname",
        }

    async def test_invalid_user_payload_skipped(self):
        mock_ds = _slack_data_source_mock(
            users_info=AsyncMock(
                return_value=MagicMock(success=True, data={"user": "not-a-dict"}),
            ),
        )
        assert await fsn._resolve_user_display_names(mock_ds, {"U1"}) == {}


@pytest.mark.asyncio
class TestResolveSlackWorkspaceInfo:
    async def test_team_info_exception_falls_back_to_auth_test(self):
        mock_ds = _slack_data_source_mock(
            team_info=AsyncMock(side_effect=RuntimeError("team.info")),
            auth_test=AsyncMock(
                return_value=MagicMock(success=True, data={"team_id": "T2"}),
            ),
        )
        domain, team_id = await fsn._resolve_slack_workspace_info(mock_ds)
        assert domain is None
        assert team_id == "T2"

    async def test_auth_test_used_when_team_info_has_no_id(self):
        mock_ds = _slack_data_source_mock(
            team_info=AsyncMock(
                return_value=MagicMock(success=True, data={"team": {}}),
            ),
            auth_test=AsyncMock(
                return_value=MagicMock(success=True, data={"team_id": "T3"}),
            ),
        )
        domain, team_id = await fsn._resolve_slack_workspace_info(mock_ds)
        assert domain is None
        assert team_id == "T3"

    async def test_auth_test_exception_returns_partial_team_info(self):
        mock_ds = _slack_data_source_mock(
            team_info=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={"team": {"domain": "acme"}},
                ),
            ),
            auth_test=AsyncMock(side_effect=RuntimeError("auth")),
        )
        domain, team_id = await fsn._resolve_slack_workspace_info(mock_ds)
        assert domain == "acme"
        assert team_id is None


def _graph(accessible: bool = True, group_org: str = "org-1") -> AsyncMock:
    """Graph mock where channel C123 of conn-1 is an indexed group in ``group_org``."""
    graph = AsyncMock()
    graph.get_record_group_by_external_id = AsyncMock(
        return_value=types.SimpleNamespace(id="rg-c123", org_id=group_org),
    )
    graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
    graph.check_access = AsyncMock(
        side_effect=lambda user_key, org_id, node_ids=(), **_: AccessCheck(
            node_ids=frozenset(node_ids) if accessible else frozenset(),
        ),
    )
    return graph


_ACCESS = {"org_id": "org-1", "user_id": "u1"}


@pytest.mark.asyncio
class TestFetchNearbyMessagesImpl:
    @pytest.fixture(autouse=True)
    def _allow_channel_access(self):
        with patch.object(
            fsn, "_user_can_read_channel", AsyncMock(return_value=True),
        ) as mock_access:
            self.mock_access = mock_access
            yield

    async def test_missing_config_service(self):
        out = await fsn._fetch_nearby_messages_impl(
            "2023-11-14T22:13:20Z",
            "before",
            "C123",
            "conn-1",
            config_service=None,
            graph_provider=_graph(),
            **_ACCESS,
        )
        assert out.ok is False

    async def test_missing_connector_id(self):
        config = MagicMock()
        out = await fsn._fetch_nearby_messages_impl(
            "2023-11-14T22:13:20Z",
            "before",
            "C123",
            "",
            config_service=config,
            graph_provider=_graph(),
            **_ACCESS,
        )
        assert out.ok is False
        assert "connector_id" in out.error

    async def test_before_channel_history(self):
        config = MagicMock()
        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={
                        "messages": [
                            {"ts": "900.000000", "text": "earlier", "user": "U1"},
                        ]
                    },
                )
            ),
            users_info=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={"user": {"profile": {"display_name": "Alice"}}},
                )
            ),
        )

        with patch.object(fsn, "SlackClient") as mock_client_cls:
            mock_client_cls.build_from_services = AsyncMock(return_value=MagicMock())
            with patch.object(fsn, "SlackDataSource", return_value=mock_ds):
                out = await fsn._fetch_nearby_messages_impl(
                    "2023-11-14T22:13:20Z",
                    "before",
                    "C123",
                    "conn-1",
                    config_service=config,
                    graph_provider=_graph(),
                    **_ACCESS,
                )

        assert out.ok is True, getattr(out, "error", None)
        assert out.anchor_iso_timestamp == "2023-11-14T22:13:20Z"
        assert out.new_anchor_iso_timestamp == "1970-01-01T00:15:00Z"
        mock_client_cls.build_from_services.assert_awaited_once_with(
            logger=fsn.logger,
            config_service=config,
            connector_instance_id="conn-1",
        )
        kwargs = mock_ds.conversations_history.await_args.kwargs
        assert kwargs["latest"] == "1700000000.000000"

    async def test_missing_channel_id(self):
        config = MagicMock()
        out = await fsn._fetch_nearby_messages_impl(
            "2023-11-14T22:13:20Z",
            "before",
            "  ",
            "conn-1",
            config_service=config,
            graph_provider=_graph(),
            **_ACCESS,
        )
        assert out.ok is False
        assert "channel_id" in out.error

    async def test_invalid_timestamp_returns_error(self):
        config = MagicMock()
        out = await fsn._fetch_nearby_messages_impl(
            "not-a-date",
            "before",
            "C123",
            "conn-1",
            config_service=config,
            graph_provider=_graph(),
            **_ACCESS,
        )
        assert out.ok is False
        assert "Invalid timestamp" in out.error

    async def test_slack_client_build_failure(self):
        config = MagicMock()
        with patch.object(fsn, "SlackClient") as mock_client_cls:
            mock_client_cls.build_from_services = AsyncMock(
                side_effect=ConnectionError("no token"),
            )
            out = await fsn._fetch_nearby_messages_impl(
                "2023-11-14T22:13:20Z",
                "before",
                "C123",
                "conn-1",
                config_service=config,
                graph_provider=_graph(),
                **_ACCESS,
            )
        assert out.ok is False
        assert "Failed to connect to Slack" in out.error

    async def test_api_error_from_slack(self):
        config = MagicMock()
        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(success=False, error="rate_limited"),
            ),
        )
        with patch.object(fsn, "SlackClient") as mock_client_cls:
            mock_client_cls.build_from_services = AsyncMock(return_value=MagicMock())
            with patch.object(fsn, "SlackDataSource", return_value=mock_ds):
                out = await fsn._fetch_nearby_messages_impl(
                    "2023-11-14T22:13:20Z",
                    "after",
                    "C123",
                    "conn-1",
                    config_service=config,
                    graph_provider=_graph(),
                    **_ACCESS,
                )
        assert out.ok is False
        assert out.error == "rate_limited"

    async def test_denied_channel_never_builds_slack_client(self):
        self.mock_access.return_value = False
        graph = _graph()
        with patch.object(fsn, "SlackClient") as mock_client_cls:
            mock_client_cls.build_from_services = AsyncMock()
            out = await fsn._fetch_nearby_messages_impl(
                "2023-11-14T22:13:20Z",
                "before",
                "C-private",
                "someone-elses-connector",
                config_service=MagicMock(),
                graph_provider=graph,
                **_ACCESS,
            )
        assert out.ok is False
        assert "don't have access" in out.error
        mock_client_cls.build_from_services.assert_not_awaited()
        self.mock_access.assert_awaited_once_with(
            graph,
            connector_id="someone-elses-connector",
            channel_id="C-private",
            user_id="u1",
            org_id="org-1",
            scope_state=None,
        )

    async def test_missing_graph_provider(self):
        out = await fsn._fetch_nearby_messages_impl(
            "2023-11-14T22:13:20Z",
            "before",
            "C123",
            "conn-1",
            config_service=MagicMock(),
            org_id="org1",
            user_id="user1",
        )
        assert out.ok is False
        assert "graph_provider" in out.error

    async def test_missing_org_id(self):
        out = await fsn._fetch_nearby_messages_impl(
            "2023-11-14T22:13:20Z",
            "before",
            "C123",
            "conn-1",
            config_service=MagicMock(),
            graph_provider=MagicMock(),
            user_id="user1",
        )
        assert out.ok is False
        assert "org_id" in out.error


@pytest.mark.asyncio
class TestUserCanReadChannel:
    async def _call(self, graph, user_id="u1"):
        return await fsn._user_can_read_channel(
            graph,
            connector_id="conn-1",
            channel_id="C123",
            user_id=user_id,
            org_id="org-1",
        )

    @patch("app.utils.fetch_slack_thread.user_can_access_node", new_callable=AsyncMock)
    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_checks_access_on_channel_record_group(self, mock_key, mock_access):
        mock_key.return_value = "ukey"
        mock_access.return_value = True
        graph = _graph()
        graph.get_record_group_by_external_id = AsyncMock(
            return_value={"_key": "rg-1", "orgId": "org-1"},
        )
        assert await self._call(graph) is True
        graph.get_record_group_by_external_id.assert_awaited_once_with(
            connector_id="conn-1", external_id="C123",
        )
        mock_access.assert_awaited_once_with(graph, "rg-1", "ukey", "org-1")

    @patch("app.utils.fetch_slack_thread.user_can_access_node", new_callable=AsyncMock)
    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_denied_when_batch_check_denies(self, mock_key, mock_access):
        mock_key.return_value = "ukey"
        mock_access.return_value = True
        assert await self._call(_graph(accessible=False)) is False

    @patch("app.utils.fetch_slack_thread.user_can_access_node", new_callable=AsyncMock)
    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_denied_when_user_lacks_access(self, mock_key, mock_access):
        mock_key.return_value = "ukey"
        mock_access.return_value = False
        graph = _graph()
        assert await self._call(graph) is False
        graph.check_access.assert_not_called()

    @pytest.mark.parametrize(("inside", "expected"), [(set(), False), ({"rg-c123"}, True)])
    @patch("app.utils.fetch_slack_thread.user_can_access_node", new_callable=AsyncMock)
    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_a_channel_outside_the_turns_scope_is_denied(self, mock_key, mock_access, inside, expected):
        mock_key.return_value = "ukey"
        mock_access.return_value = True
        graph = _graph()
        graph.get_selection_nodes = AsyncMock(return_value={"groups": [], "records": []})
        graph.check_access = AsyncMock(side_effect=lambda user_key, org_id, node_ids=(), scopes=(), **_: AccessCheck(
            node_ids=frozenset(node_ids),
            node_ids_in_scope=frozenset(node_ids) & inside if scopes else frozenset(node_ids),
        ))
        state = {"filters": {"apps": [], "kb": [], "recordGroups": ["other-channel"]}}
        assert await fsn._user_can_read_channel(
            graph, connector_id="conn-1", channel_id="C123", user_id="u1", org_id="org-1", scope_state=state,
        ) is expected

    @patch("app.utils.fetch_slack_thread.user_can_access_node", new_callable=AsyncMock)
    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_live_messages_are_not_read_under_the_turns_people(self, mock_key, mock_access):
        """Live channel messages are not records the turn's people can be checked against: none are read."""
        mock_key.return_value = "ukey"
        mock_access.return_value = True
        state = {"filters": {"kb": [], "people": [{"roles": ["author"], "ids": ["u-1"]}]}}
        assert await fsn._user_can_read_channel(
            _graph(), connector_id="conn-1", channel_id="C123", user_id="u1", org_id="org-1", scope_state=state,
        ) is False
        assert await fsn._user_can_read_channel(
            _graph(), connector_id="conn-1", channel_id="C123", user_id="u1", org_id="org-1",
            scope_state={"filters": {"kb": []}},
        ) is True

    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_denied_when_channel_not_indexed(self, mock_key):
        mock_key.return_value = "ukey"
        graph = AsyncMock()
        graph.get_record_group_by_external_id = AsyncMock(return_value=None)
        assert await self._call(graph) is False

    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_denied_when_user_unknown(self, mock_key):
        mock_key.return_value = None
        graph = AsyncMock()
        assert await self._call(graph, user_id=None) is False
        graph.get_record_group_by_external_id.assert_not_awaited()

    @patch("app.utils.fetch_slack_thread.resolve_user_key", new_callable=AsyncMock)
    async def test_denied_when_lookup_raises(self, mock_key):
        mock_key.return_value = "ukey"
        graph = AsyncMock()
        graph.get_record_group_by_external_id = AsyncMock(side_effect=RuntimeError("db"))
        assert await self._call(graph) is False


@pytest.mark.asyncio
class TestFetchMessagesFromSlack:
    async def test_formats_messages_with_iso_timestamp(self):
        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={"messages": [{"ts": "900.000000", "text": "hi", "user": "U1"}]},
                )
            ),
            users_info=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={"user": {"profile": {"display_name": "Alice"}}},
                )
            ),
        )
        messages, err = await fsn._fetch_messages_from_slack(
            mock_ds,
            channel_id="C123",
            anchor_ts="1000.000000",
            direction="before",
            message_limit=5,
            workspace_domain="acme",
            team_id="T1",
        )
        assert err is None
        assert len(messages) == 1
        assert messages[0].timestamp == "1970-01-01T00:15:00Z"
        assert messages[0].iso_timestamp == messages[0].timestamp

    async def test_resolves_tagged_users_in_message_text(self):
        async def users_info(*, user: str, **_kwargs: Any) -> MagicMock:
            names = {
                "U07303G2C2X": "Abhishek",
                "U09MVJQF2GJ": "Pat",
                "U09F230NQL9": "Sam",
                "U07QHFT78FP": "Reviewer",
            }
            return MagicMock(
                success=True,
                data={"user": {"profile": {"display_name": names[user]}}},
            )

        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={
                        "messages": [
                            {
                                "ts": "900.000000",
                                "user": "U07303G2C2X",
                                "text": (
                                    "<@U09MVJQF2GJ> <@U09F230NQL9> Did you test "
                                    "<@U07QHFT78FP>"
                                ),
                            },
                        ]
                    },
                )
            ),
            users_info=AsyncMock(side_effect=users_info),
        )
        messages, err = await fsn._fetch_messages_from_slack(
            mock_ds,
            channel_id="C123",
            anchor_ts="1000.000000",
            direction="before",
            message_limit=5,
        )
        assert err is None
        assert messages[0].text == "@Pat @Sam Did you test @Reviewer"
        assert mock_ds.users_info.await_count == 4

    async def test_api_failure_returns_error_string(self):
        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(success=False, error=None),
            ),
        )
        messages, err = await fsn._fetch_messages_from_slack(
            mock_ds,
            channel_id="C123",
            anchor_ts="1000.000000",
            direction="before",
            message_limit=5,
        )
        assert messages == []
        assert err == "Slack API request failed"

    async def test_non_list_messages_returns_empty(self):
        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(success=True, data={"messages": "bad"}),
            ),
        )
        messages, err = await fsn._fetch_messages_from_slack(
            mock_ds,
            channel_id="C123",
            anchor_ts="1000.000000",
            direction="before",
            message_limit=5,
        )
        assert messages == []
        assert err is None

    async def test_skips_invalid_raw_entries_and_enriches_bot_message(self):
        class _TsAccessErrorDict(dict):
            def __getitem__(self, key: str) -> object:
                if key == "ts":
                    raise ValueError("bad ts access")
                return super().__getitem__(key)

        mock_ds = _slack_data_source_mock(
            conversations_history=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={
                        "messages": [
                            "not-a-dict",
                            {"text": 123, "user": "U1"},
                            {"ts": None},
                            _TsAccessErrorDict(ts="1700000001.000000", text="skip me"),
                            {
                                "ts": "1700000000.000000",
                                "bot_id": "B1",
                                "text": "bot said",
                                "subtype": "bot_message",
                                "reply_count": 2,
                                "thread_ts": "1699999999.000000",
                            },
                        ],
                    },
                )
            ),
            users_info=AsyncMock(
                return_value=MagicMock(
                    success=True,
                    data={"user": {"profile": {"real_name": "Bot User"}}},
                )
            ),
        )
        messages, err = await fsn._fetch_messages_from_slack(
            mock_ds,
            channel_id="C123",
            anchor_ts="1000.000000",
            direction="before",
            message_limit=5,
            workspace_domain="acme",
            team_id="T1",
        )
        assert err is None
        assert len(messages) == 1
        msg = messages[0]
        assert msg.user == "B1"
        assert msg.text == "bot said"
        assert msg.subtype == "bot_message"
        assert msg.reply_count == 2
        assert msg.thread_ts == "1699999999.000000"
        assert msg.weburl == "https://acme.slack.com/archives/C123/p1700000000000000"


@pytest.mark.asyncio
class TestNearbyMessagesChannelAccess:
    """The model picks the connector and channel, and the read uses the
    connector's credentials, so the user's access to the channel decides."""

    async def _call(self, graph, **access):
        with patch.object(fsn, "SlackClient") as mock_client_cls:
            mock_client_cls.build_from_services = AsyncMock(return_value=MagicMock())
            out = await fsn._fetch_nearby_messages_impl(
                "2023-11-14T22:13:20Z", "before", "C123", "conn-1",
                config_service=MagicMock(), graph_provider=graph, **access,
            )
        return out, mock_client_cls.build_from_services

    async def test_a_channel_the_user_cannot_access_is_not_read(self):
        out, build = await self._call(_graph(accessible=False), **_ACCESS)
        assert out.ok is False and "don't have access" in out.error
        build.assert_not_called()

    async def test_a_channel_of_another_org_is_not_read(self):
        graph = _graph(group_org="org-2")
        out, build = await self._call(graph, **_ACCESS)
        assert out.ok is False
        build.assert_not_called()
        graph.check_access.assert_not_called()

    async def test_an_unindexed_channel_is_not_read(self):
        graph = _graph()
        graph.get_record_group_by_external_id = AsyncMock(return_value=None)
        out, build = await self._call(graph, **_ACCESS)
        assert out.ok is False
        build.assert_not_called()

    async def test_no_user_reads_nothing(self):
        out, build = await self._call(_graph(), org_id="org-1")
        assert out.ok is False
        build.assert_not_called()

    async def test_no_graph_reads_nothing(self):
        out, build = await self._call(None, **_ACCESS)
        assert out.ok is False and "graph_provider" in out.error
        build.assert_not_called()

    async def test_the_channel_group_is_what_gets_checked(self):
        graph = _graph()
        await self._call(graph, **_ACCESS)
        graph.get_record_group_by_external_id.assert_awaited_once_with(
            connector_id="conn-1", external_id="C123",
        )
        call = graph.check_access.await_args
        assert call.args == ("user-key", "org-1") and list(call.kwargs["node_ids"]) == ["rg-c123"]


@pytest.mark.asyncio
class TestCreateFetchSlackNearbyMessagesTool:
    async def test_tool_delegates_to_impl(self):
        config = MagicMock()
        tool_fn = fsn.create_fetch_slack_nearby_messages_tool(
            config_service=config, graph_provider=_anchor_graph(), org_id=ORG, user_id="u1",
        )
        expected = fsn.FetchSlackNearbyMessagesSuccess(
            messages=[],
            message_count=0,
            anchor_iso_timestamp="2023-11-14T22:13:20Z",
            new_anchor_iso_timestamp=None,
            channel_id="C123",
            direction="before",
            limit=5,
            connector_id="conn-1",
        )
        with patch.object(
            fsn,
            "_fetch_nearby_messages_impl",
            AsyncMock(return_value=expected),
        ) as mock_impl, patch.object(fsn, "RecordReadGate", MagicMock(return_value=_Gate(frozenset({"rec-1"})))):
            result = await tool_fn.ainvoke(
                {
                    "record_id": "rec-1",
                    "timestamp": "2023-11-14T22:13:20Z",
                    "direction": "before",
                },
            )
        assert result == expected
        mock_impl.assert_awaited_once()

    async def test_factory_forwards_access_context(self):
        """The channel check in the implementation runs as the tool's user, after the anchor's own check."""
        graph = _anchor_graph()
        tool_fn = fsn.create_fetch_slack_nearby_messages_tool(
            config_service=MagicMock(),
            graph_provider=graph,
            org_id=ORG,
            user_id="user1",
        )
        with patch.object(
            fsn, "_fetch_nearby_messages_impl", AsyncMock(),
        ) as mock_impl, patch.object(fsn, "RecordReadGate", MagicMock(return_value=_Gate(frozenset({"rec-1"})))):
            await tool_fn.ainvoke(
                {
                    "record_id": "rec-1",
                    "timestamp": "2023-11-14T22:13:20Z",
                    "direction": "before",
                },
            )
        kwargs = mock_impl.await_args.kwargs
        assert kwargs["graph_provider"] is graph
        assert kwargs["org_id"] == ORG
        assert kwargs["user_id"] == "user1"

    async def test_a_failed_access_check_keeps_the_graph_error_out_of_the_tool_result(self):
        """The tool result goes to the model; the graph's text (host, query, values) must not. The anchor's access
        check failing reads as the one refusal (SN-8), so nothing about the graph reaches the result."""
        secret = "neo4j://graph-db.internal.example:7687 MATCH (u:User {id: 'gk-7f3a9c'})"
        gate = MagicMock()
        gate.decide = AsyncMock(side_effect=ConnectionError(secret))
        tool_fn = fsn.create_fetch_slack_nearby_messages_tool(
            config_service=MagicMock(), graph_provider=_anchor_graph(), **_ACCESS,
        )
        with patch.object(fsn, "SlackClient") as mock_client_cls, \
                patch.object(fsn, "RecordReadGate", MagicMock(return_value=gate)):
            mock_client_cls.build_from_services = AsyncMock(return_value=MagicMock())
            result = await tool_fn.ainvoke({"record_id": "rec-1", "timestamp": "2023-11-14T22:13:20Z", "direction": "before"})
        assert result.ok is False and result.error == fsn.anchor_refusal("rec-1")
        assert "graph-db.internal" not in result.error
        mock_client_cls.build_from_services.assert_not_called()

    async def test_tool_catches_unexpected_exception(self):
        config = MagicMock()
        tool_fn = fsn.create_fetch_slack_nearby_messages_tool(
            config_service=config, graph_provider=_anchor_graph(), org_id=ORG, user_id="u1",
        )
        with patch.object(
            fsn,
            "_fetch_nearby_messages_impl",
            AsyncMock(side_effect=RuntimeError("boom")),
        ), patch.object(fsn, "RecordReadGate", MagicMock(return_value=_Gate(frozenset({"rec-1"})))):
            result = await tool_fn.ainvoke(
                {
                    "record_id": "rec-1",
                    "timestamp": "2023-11-14T22:13:20Z",
                    "direction": "before",
                },
            )
        assert result.ok is False
        assert "Failed to fetch nearby Slack messages" in result.error


ORG = "org-1"
SLACK_MESSAGE = {
    "id": "rec-1", "org_id": ORG, "connector_name": "SLACK", "connector_id": "conn-k",
    "external_record_group_id": "C1",
}


class _Gate:
    """``RecordReadGate``'s decisions: ``own`` for the ids in ``own``, the rest as given or ``denied``."""

    def __init__(self, own: frozenset[str] = frozenset(), other: str = "denied", fail: bool = False) -> None:
        self.own, self.other, self.fail = own, other, fail
        self.asked: list[str] = []

    async def decide(self, record_id: str) -> str:
        self.asked.append(record_id)
        if self.fail:
            raise ConnectionError("graph down")
        return "own" if record_id in self.own else self.other

    async def decide_many(self, record_ids: list[str]) -> dict[str, str]:
        return {rid: await self.decide(rid) for rid in record_ids}


def _anchor_graph(record: dict[str, Any] | None = SLACK_MESSAGE) -> MagicMock:
    graph = MagicMock()
    graph.get_record_by_id = AsyncMock(return_value=dict(record) if record is not None else None)
    return graph


@pytest.mark.asyncio
class TestNearbyAccess:
    """H2 SN-1..SN-9: every call is anchored on an indexed Slack message the user may read themselves, and reads
    that message's own channel through its own connector; anything else answers as a record that does not exist."""

    async def _invoke(
        self, gate: _Gate | None, graph: MagicMock | None = None, *, user: str | None = "u1", **args: Any
    ) -> tuple[Any, AsyncMock]:
        impl = AsyncMock(return_value=fsn.FetchSlackNearbyMessagesSuccess(
            messages=[], message_count=0, anchor_iso_timestamp="2023-11-14T22:13:20Z", new_anchor_iso_timestamp=None,
            channel_id="C1", direction="before", limit=5, connector_id="conn-k",
        ))
        tool_fn = fsn.create_fetch_slack_nearby_messages_tool(
            config_service=MagicMock(), graph_provider=graph if graph is not None else _anchor_graph(), org_id=ORG,
            user_id=user, caller_user_id="caller-1", tool_state=args.pop("tool_state", None),
        )
        call = {"record_id": "rec-1", "timestamp": "2023-11-14T22:13:20Z", "direction": "before", **args}
        with patch.object(fsn, "_fetch_nearby_messages_impl", impl), patch.object(
            fsn, "RecordReadGate", MagicMock(return_value=gate)
        ) as built:
            result = await tool_fn.ainvoke(call)
        self.built = built
        return result, impl

    def _refused(self, result: Any, impl: AsyncMock) -> None:
        assert result.ok is False
        assert result.error == fsn.anchor_refusal("rec-1")
        impl.assert_not_awaited()

    async def test_sn1_a_readable_message_reads_its_own_channel_and_connector(self) -> None:
        result, impl = await self._invoke(_Gate(frozenset({"rec-1"})))
        assert result.ok is True
        kwargs = impl.await_args.kwargs
        assert (kwargs["channel_id"], kwargs["connector_id"]) == ("C1", "conn-k")
        # The model may repeat them; they must be the record's.
        _, impl = await self._invoke(_Gate(frozenset({"rec-1"})), channel_id="C1", connector_id="conn-k")
        impl.assert_awaited_once()

    async def test_sn2_a_record_the_user_cannot_read_answers_as_one_that_does_not_exist(self) -> None:
        denied, impl = await self._invoke(_Gate())
        self._refused(denied, impl)
        missing, impl = await self._invoke(_Gate(frozenset({"rec-1"})), _anchor_graph(None))
        self._refused(missing, impl)
        assert denied.error == missing.error

    async def test_sn3_a_full_publication_does_not_open_the_channel(self) -> None:
        result, impl = await self._invoke(_Gate(other="published_full"))
        self._refused(result, impl)

    @pytest.mark.parametrize("args", [{"channel_id": "C2"}, {"connector_id": "conn-other"}, {"channel_id": "C2", "connector_id": "conn-k"}])
    async def test_sn4_another_channel_or_connector_than_the_record_s_is_refused(self, args: dict[str, str]) -> None:
        result, impl = await self._invoke(_Gate(frozenset({"rec-1"})), **args)
        self._refused(result, impl)

    async def test_sn5_a_thread_reply_reads_its_channel(self) -> None:
        reply = {**SLACK_MESSAGE, "external_record_group_id": "thread_C9_1700000000.000100"}
        _, impl = await self._invoke(_Gate(frozenset({"rec-1"})), _anchor_graph(reply))
        assert impl.await_args.kwargs["channel_id"] == "C9"

    @pytest.mark.parametrize(
        "record",
        [
            {**SLACK_MESSAGE, "connector_name": "CONFLUENCE"},
            {**SLACK_MESSAGE, "external_record_group_id": None},
            {**SLACK_MESSAGE, "connector_id": ""},
            {**SLACK_MESSAGE, "org_id": "org-other"},
        ],
    )
    async def test_sn6_a_record_that_is_not_a_slack_message_of_the_org_is_refused(self, record: dict[str, Any]) -> None:
        result, impl = await self._invoke(_Gate(frozenset({"rec-1"})), _anchor_graph(record))
        self._refused(result, impl)

    async def test_sn7_without_a_user_nothing_is_read(self) -> None:
        result, impl = await self._invoke(_Gate(frozenset({"rec-1"})), user=None)
        self._refused(result, impl)
        self.built.assert_not_called()

    async def test_sn8_a_failed_check_reads_nothing(self) -> None:
        result, impl = await self._invoke(_Gate(fail=True))
        self._refused(result, impl)

    async def test_sn9_a_short_record_label_is_resolved_first(self) -> None:
        shortener = MagicMock()
        shortener.resolve = MagicMock(return_value="rec-1")
        gate = _Gate(frozenset({"rec-1"}))
        result, _ = await self._invoke(gate, record_id="R3", tool_state={"record_id_shortener": shortener})
        assert result.ok is True and gate.asked == ["rec-1"]
        shortener.resolve.assert_called_once_with("R3")

    async def test_sn10_the_gate_is_the_request_s_user_and_caller(self) -> None:
        graph = _anchor_graph()
        await self._invoke(_Gate(frozenset({"rec-1"})), graph)
        self.built.assert_called_once_with(graph, ORG, "u1", caller_user_id="caller-1")
