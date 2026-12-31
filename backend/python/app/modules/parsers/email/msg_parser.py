"""The parsing service's parsers for mail files (.msg, .eml): the mail as an HTML page, parsed as HTML."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.modules.parsers import parse_pool
from app.modules.parsers.email.eml_to_html import eml_to_html
from app.modules.parsers.email.msg_to_html import msg_to_html
from app.services.resource_governor.kinds import ParseKind

if TYPE_CHECKING:
    from app.services.parsing.interface import IParser, ParseResult

MSG_PARSE_TIMEOUT_SECONDS = 60
MAIL_TO_HTML = {"msg": msg_to_html, "eml": eml_to_html}


class MsgParser:
    extension = "msg"

    def __init__(self, html_parser: IParser) -> None:
        # Built with remote fetching off: a mail's remote images are never requested.
        self._html = html_parser

    async def parse(self, content: bytes, record_name: str, config: dict[str, Any] | None = None) -> ParseResult:
        html = await asyncio.to_thread(
            parse_pool.run_blocking, MAIL_TO_HTML[self.extension], bytes(content), bool(config and config.get("redact_secrets")),
            label=record_name, size=len(content), timeout=MSG_PARSE_TIMEOUT_SECONDS, kind=ParseKind.TEXT,
        )
        return await self._html.parse(html.encode("utf-8"), record_name, config)

    def supported_formats(self) -> list[str]:
        return [self.extension]


class EmlParser(MsgParser):
    extension = "eml"
