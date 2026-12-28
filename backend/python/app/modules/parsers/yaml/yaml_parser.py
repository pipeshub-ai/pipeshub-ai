"""YAML Parser.

Thin wrapper around :class:`JSONParser` — YAML is decoded to plain Python
data via ``yaml.safe_load_all`` and handed to the same schema-aware,
natural-language chunking walker used for JSON, tagged with
``DataFormat.YAML`` so provenance is preserved on blocks/groups.

Two things extend what plain ``safe_load`` accepts:

- unknown local tags (CloudFormation ``!Ref``/``!Sub``, GitLab CI
  ``!reference``, Ansible ``!vault``, Home Assistant ``!include``) are kept
  as ``{"!Tag": value}`` instead of aborting the load;
- files PyYAML still cannot load -- templated YAML such as Helm charts,
  Ansible/Jinja and ERB, or hand-written files with syntax errors -- are
  chunked verbatim by :class:`StructuralYAMLParser` rather than failing.
"""
from __future__ import annotations

import asyncio
from typing import Any

import yaml

from app.models.blocks import BlocksContainer, DataFormat
from app.modules.parsers.json.json_parser import JSONParser
from app.modules.parsers.loop_offload import YAML_DECODE_THRESHOLD_BYTES
from app.modules.parsers.yaml.structural_yaml_parser import StructuralYAMLParser
from app.modules.parsers.yaml.template_dialect import detect_template_dialect
from app.services.parsing.interface import ParseError, ParseErrorCode, ParseResult
from app.utils.cpu_offload import offload_if_large
from app.utils.logger import create_logger

logger = create_logger("yaml_parser")


def _decode_utf8(content: bytes) -> str:
    return content.decode("utf-8")


class _TagKeepingLoader(yaml.SafeLoader):
    """SafeLoader that keeps unknown ``!local`` tags as data.

    Only ``!``-prefixed local tags are affected; ``!!python/...`` resolves to
    the ``tag:yaml.org,2002:`` namespace and stays rejected.
    """

    # One loader reads every document of a file, and they are walked and serialised together, so they share one budget.
    _alias_expansion = 0

    def construct_document(self, node: yaml.Node) -> Any:  # noqa: ANN401
        self._alias_expansion += _alias_expansion_of(node)
        if self._alias_expansion > _MAX_ALIAS_EXPANSION:
            raise ParseError(ParseErrorCode.INVALID_INPUT, "YAML content uses aliases that expand to too much data")
        return super().construct_document(node)


# What aliases may add to a file, in units of one node or 64 characters of text. A file without aliases adds nothing.
_MAX_ALIAS_EXPANSION = 1_000_000
_UNIT_CHARS = 64
# Sizes stop growing here, far over any document that fits in memory: a chain of aliases doubles them without end.
_SIZE_CEILING = 1 << 60


def _alias_expansion_of(root: yaml.Node) -> int:
    """How much larger than it is written *root* becomes when every alias in it is followed.

    The loaded data shares an aliased node, but everything after it (merge keys, the walk, ``json.dumps``) visits it once
    per reference, so a few lines of aliases to aliases can stand for billions of nodes. Raises ``ParseError`` for an
    alias that contains itself, which has no size.
    """
    sizes: dict[int, int] = {}
    open_nodes: set[int] = set()
    written = 0
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, done = stack.pop()
        key = id(node)
        if isinstance(node, yaml.ScalarNode):
            if key not in sizes:
                sizes[key] = 1 + len(node.value) // _UNIT_CHARS
                written += sizes[key]
            continue
        if not done and key in sizes:
            continue
        children = [part for pair in node.value for part in pair] if isinstance(node, yaml.MappingNode) else node.value
        if done:
            open_nodes.discard(key)
            sizes[key] = min(1 + sum(sizes[id(child)] for child in children), _SIZE_CEILING)
            continue
        if key in open_nodes:
            raise ParseError(ParseErrorCode.INVALID_INPUT, "YAML content has an alias that contains itself")
        open_nodes.add(key)
        written += 1
        stack.append((node, True))
        stack.extend((child, False) for child in children)
    return sizes[id(root)] - written


def _keep_tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return {"!" + suffix: value}


_TagKeepingLoader.add_multi_constructor("!", _keep_tag)


class YAMLParser:
    """Parser for YAML bytes -> BlocksContainer, delegating to JSONParser."""

    def __init__(
        self,
        json_parser: JSONParser | None = None,
        structural_parser: StructuralYAMLParser | None = None,
    ) -> None:
        self._json_parser = json_parser or JSONParser()
        self._structural_parser = structural_parser or StructuralYAMLParser()

    async def parse(
        self,
        content: bytes,
        record_name: str,
        config: dict[str, Any] | None = None,
    ) -> ParseResult:
        # ``isspace`` stops at the first non-blank byte; ``strip`` would copy a large payload.
        if not content or content.isspace():
            raise ParseError(ParseErrorCode.EMPTY_CONTENT, "YAML content is empty")

        try:
            text = await offload_if_large(
                _decode_utf8, content, threshold_bytes=YAML_DECODE_THRESHOLD_BYTES
            )
        except UnicodeDecodeError as e:
            raise ParseError(
                ParseErrorCode.PARSE_FAILED,
                f"Failed to decode YAML for '{record_name}': {e}",
                {"error": str(e)},
            ) from e

        try:
            # yaml.safe_load_all + the tree walk below are synchronous CPU
            # work; keep large documents off the event loop.
            documents = await asyncio.to_thread(self._load_documents, text)
        except yaml.YAMLError as e:
            return await self._parse_structurally(text, record_name, e)

        if not documents:
            raise ParseError(ParseErrorCode.EMPTY_CONTENT, "YAML content has no documents")

        data: Any = documents[0] if len(documents) == 1 else documents
        block_container = await asyncio.to_thread(self.parse_data, data, record_name)
        return ParseResult(
            block_container=block_container,
            metadata={"record_name": record_name, "document_count": len(documents)},
        )

    def supported_formats(self) -> list[str]:
        return ["yaml", "yml"]

    @staticmethod
    def _load_documents(text: str) -> list[Any]:
        """Sync YAML decode. Called via ``asyncio.to_thread`` from :meth:`parse`.

        ``load_all`` handles both single-document and multi-document
        (``---``-separated) YAML; single-document files yield one item.
        """
        return [doc for doc in yaml.load_all(text, Loader=_TagKeepingLoader) if doc is not None]

    async def _parse_structurally(
        self, text: str, record_name: str, yaml_error: yaml.YAMLError
    ) -> ParseResult:
        """Fallback for text PyYAML rejects: templated YAML or broken syntax."""
        dialect = await asyncio.to_thread(detect_template_dialect, text)
        logger.info(
            "YAML for '%s' is not loadable (%s); chunking structurally as %s",
            record_name,
            str(yaml_error).splitlines()[0] if str(yaml_error) else type(yaml_error).__name__,
            dialect.value if dialect else "plain text",
        )
        try:
            parsed = await asyncio.to_thread(
                self._structural_parser.parse_text, text, record_name, dialect
            )
        except Exception as e:
            raise ParseError(
                ParseErrorCode.PARSE_FAILED,
                f"Failed to parse YAML for '{record_name}': {yaml_error}",
                {"error": str(yaml_error), "structural_error": str(e)},
            ) from e
        return ParseResult(
            block_container=parsed.container,
            metadata={
                "record_name": record_name,
                "document_count": parsed.document_count,
                "parser": "structural",
                "template_dialect": dialect.value if dialect else None,
            },
        )

    def parse_data(self, data: Any, record_name: str) -> BlocksContainer:
        return self._json_parser.parse_data(data, record_name, data_format=DataFormat.YAML)
