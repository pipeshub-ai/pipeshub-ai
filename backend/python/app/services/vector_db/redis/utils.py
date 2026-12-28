"""Utility helpers for the Redis vector provider.

Redis FT query syntax notes
---------------------------
- TAG fields: ``@field:{value}``  (values with special chars must be escaped)
- TEXT fields: ``@field:word``
- NUMERIC fields: ``@field:[lo hi]``
- Logical AND: space-separated or ``( … ) ( … )``
- Logical OR: ``( … | … )``
- Parentheses group sub-queries.

Tag value escaping
------------------
Qdrant virtual-record IDs are UUIDs (safe).  org-IDs may contain characters
like ``-`` which are safe in Redis tag values.  We still escape any char that
Redis treats as special inside ``{}``.
"""

import re
import struct
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

import numpy as np

from app.services.permissions.scope_fields import (
    SCOPE_FENCE_FIELD,
    SCOPE_GENERATION_FIELD,
    SCOPE_KEYS,
    SCOPE_LIST_KEYS,
    SCOPE_VERSION_FIELD,
)
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db import scope_expr as sx
from app.services.vector_db.errors import PartialResult
from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    SearchResult,
    VectorPoint,
)

if TYPE_CHECKING:
    from app.services.vector_db.filters import ScopeFilter


# Characters that need escaping inside a Redis tag value
_TAG_ESCAPE_CHARS = set(r",.<>{}[]\"':;!@#$%^&*()\- +=/\\|~`") | set("\t\n\r\x0b\x0c")      # whitespace ends a token unless escaped

# Characters that must be escaped in a RediSearch full-text (TEXT field) query.
# See https://redis.io/docs/latest/develop/interact/search-and-query/advanced-concepts/query_syntax/
# IMPORTANT: space is NOT included — spaces are word separators, not operators.
# Escaping them fuses multi-word queries into a single token that never matches.
_TEXT_QUERY_ESCAPE_CHARS = set(',.<>{}[]"\'`@!:;#$%^&*()+=-~|\\')


def escape_tag_value(value: str) -> str:
    """Escape a single tag value for use in a Redis FT query."""
    return "".join(f"\\{c}" if c in _TAG_ESCAPE_CHARS else c for c in str(value))


def escape_redisearch_text(query: str) -> str:
    """Escape a free-text query string for safe use in RediSearch FT queries.

    Characters that would otherwise be interpreted as operators (``@``, ``{}``,
    ``:``, ``-``, etc.) are backslash-escaped so they are treated as literals.
    """
    if not query:
        return ""
    return "".join(f"\\{c}" if c in _TEXT_QUERY_ESCAPE_CHARS else c for c in query)


def redisearch_any_term_query(query: str) -> str:
    """A free-text query that matches documents containing *any* of its words.

    RediSearch intersects space-separated terms, so a keyword query only
    matched documents holding every word — an agent's five-to-ten keyword
    search almost never did, and the lexical leg returned nothing. As a union
    the documents matching more, and rarer, terms still rank first under BM25,
    as they do on the other providers. Parenthesised so a filter appended to
    it narrows the whole union rather than its last term.
    """
    terms = [escape_redisearch_text(term) for term in query.split()]
    if not terms:
        return ""
    if len(terms) == 1:
        return terms[0]
    return f"({' | '.join(terms)})"


def query_words(query: str) -> list[str]:
    """The words of :func:`redisearch_any_term_query`, each once (the index compares them without case)."""
    return list({word.lower(): word for word in query.split()}.values())


def weighted_terms_query(weights: dict[str, float], filter_query: str) -> str:
    """The points holding any of the words, for the ``DISMAX`` scorer: a point scores the sum over the words of weight times the number of
    times it holds the word, and nothing of the index enters the score.

    How Redis (8.4) reads weights decides the shape, and a wrong one leaks what other points hold:

    - the weight of a word sits on the group around it: on the word itself it is dropped from the stemmed forms Redis adds;
    - the match lists each word twice: a group left with one word, because no point of the index holds the others, loses its weight of 0;
    - the filter comes last: a leading group of several conditions takes in everything after it, and its weight of 0 with it.
    """
    words = {escape_redisearch_text(word): weight for word, weight in weights.items()}
    match = " | ".join(f"{word} | {word}" for word in words)
    scored = " ".join(f"((~({word}))=>{{$weight: {weight:.9f}}})" for word, weight in words.items())
    return f"(({match})=>{{$weight: 0}}) {scored} (({filter_query})=>{{$weight: 0}})"


_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def query_fields(query: str) -> frozenset[str]:
    """The index fields an FT query refers to (every ``@name`` outside an escape).

    Every value this module writes into a query is escaped (:func:`escape_tag_value`,
    :func:`escape_redisearch_text`), so an unescaped ``@`` always opens a field
    modifier and a backslash always protects the character after it.
    """
    found: set[str] = set()
    i, n = 0, len(query)
    while i < n:
        c = query[i]
        if c == "\\":
            i += 2
            continue
        if c == "@":
            m = _FIELD_NAME.match(query, i + 1)
            if m:
                found.add(m.group())
                i = m.end()
                continue
        i += 1
    return frozenset(found)


def field_conditions_to_redis_query(conditions: List[FieldCondition]) -> str:
    """Convert a list of FieldCondition objects to a Redis FT query fragment."""
    parts: List[str] = []
    for cond in conditions:
        field = cond.key  # already has "metadata." prefix
        redis_field = "@" + field.replace(".", "_")  # dots not allowed in field names
        if cond.is_range():
            # A NUMERIC field: ``(`` makes the end exclusive, so the range is closed-open.
            low = "-inf" if cond.gte is None else str(int(cond.gte))
            high = "+inf" if cond.lt is None else f"({int(cond.lt)}"
            parts.append(f"{redis_field}:[{low} {high}]")
            continue
        if cond.values_count_lte is not None:
            # RediSearch TAG fields carry no length predicate. Callers must peel
            # these off with split_values_count_conditions() and apply them to
            # the results; silently dropping one here would widen a delete.
            raise NotImplementedError(
                f"values_count_lte on '{field}' cannot be expressed as a Redis "
                "FT query; split it off before building the query"
            )
        if cond.value is None and cond.values is None:
            # Skipping it would leave the rest of the query wider than the caller asked.
            raise ValueError(f"filter condition on '{field}' carries no value to match")
        if cond.values is not None and not cond.values:
            # An empty list matches nothing, and ``{}`` is a syntax error in a
            # tag query. A tag cannot both be and not be "x".
            parts.append(f"({redis_field}:{{x}} -{redis_field}:{{x}})")
        elif cond.values is not None:
            escaped = "|".join(escape_tag_value(str(v)) for v in cond.values)
            parts.append(f"{redis_field}:{{{escaped}}}")
        elif cond.value is not None:
            escaped = escape_tag_value(str(cond.value))
            parts.append(f"{redis_field}:{{{escaped}}}")
    return " ".join(parts)


_NOTHING = "(@metadata_orgId:{x} -@metadata_orgId:{x})"      # a tag cannot both be and not be "x": matches nothing


def scope_query(node: "sx.Node", outside: dict[str, tuple[str, ...]], *, top: bool = True) -> str:
    """A scope tree (:mod:`~app.services.vector_db.scope_expr`) as an FT query. Every group is parenthesised (the union binds loosely).
    ``outside[field]``: the values of a list field that are NOT in a :class:`~app.services.vector_db.scope_expr.Within` (the tag values the index
    holds minus the allowed ones): RediSearch has no "all values are in the set", only "has none of these". Tag values compare without case,
    so an id with capitals is refused (:func:`refuse_unsafe_ids`)."""
    if isinstance(node, sx.Has):
        return f"@{node.field}:{{{'|'.join(escape_tag_value(v) for v in node.values)}}}" if node.values else _NOTHING
    if isinstance(node, sx.Is):
        return f"@{node.field}:[{node.value} {node.value}]"
    if isinstance(node, sx.Within):
        allowed = f"@{node.field}:{{{'|'.join(escape_tag_value(v) for v in node.values)}}}" if node.values else _NOTHING
        gone = outside.get(node.field, ())
        return f"({allowed} -@{node.field}:{{{'|'.join(escape_tag_value(v) for v in gone)}}})" if gone else f"({allowed})"
    if isinstance(node, sx.All):
        return "(" + " ".join(scope_query(p, outside, top=False) for p in node.parts) + ")" if node.parts else "*"
    if isinstance(node, sx.Some):
        return "(" + " | ".join(f"({scope_query(p, outside, top=False)})" for p in node.parts) + ")" if node.parts else _NOTHING
    return f"-({scope_query(node.part, outside, top=False)})" if not top else f"(* -({scope_query(node.part, outside, top=False)}))"


def refuse_unsafe_ids(flt: "ScopeFilter") -> None:
    """Redis tags are matched without case (``c1`` would meet ``C1``), and a control character other than the whitespace ones cannot be written into a
    tag query at all, even escaped. Ids are lowercase (UUIDs, ObjectIds): a filter that names one with a capital or such a character is refused
    rather than allowed to meet a different id or to fail inside the server."""
    from app.services.vector_db.filters import ScopeFilterUnsupported

    if flt.trusts_nothing:  # matches nothing, no id is written
        return
    for name in ("current", "open_apps", "readable_groups", "readable_scopes", "excluded", "pending", "blocked"):
        for v in getattr(flt, name):
            if v != v.lower():
                raise ScopeFilterUnsupported(f"Redis: the filter's {name} list holds an id with capital letters, which a tag query cannot tell from a lowercase one")
            if any((ord(c) < 32 and c not in "\t\n\r\x0b\x0c" and c != "\x00") or ord(c) == 127 for c in v):
                raise ScopeFilterUnsupported(f"Redis: the filter's {name} list holds an id with a control character that a tag query cannot carry")


def filter_expression_to_redis_query(expr: FilterExpression) -> str:
    """Convert a FilterExpression to a Redis FT query string.

    - ``must`` conditions are ANDed together.
    - ``should`` conditions are ORed and wrapped (minimum-1 match).
    - ``must_not`` conditions are negated.

    Returns empty string (match-all) when the expression is empty.
    """
    parts: List[str] = []

    if expr.must:
        parts.append(field_conditions_to_redis_query(expr.must))

    if expr.should:
        or_clause = "|".join(
            f"({field_conditions_to_redis_query([c])})" for c in expr.should
        )
        parts.append(f"({or_clause})")

    if expr.must_not:
        for cond in expr.must_not:
            neg = field_conditions_to_redis_query([cond])
            if neg:
                parts.append(f"-({neg})")

    return " ".join(parts) if parts else "*"


# struct format codes per Redis VECTOR data type.
#   FLOAT32 -> 'f' (4 bytes/dim), FLOAT16 -> 'e' (IEEE-754 half, 2 bytes/dim)
_DTYPE_STRUCT_CODE = {
    "FLOAT32": "f",
    "FLOAT16": "e",
}
_DTYPE_NUMPY = {"FLOAT32": "<f4", "FLOAT16": "<f2"}


def vector_to_bytes(vector: "List[float] | np.ndarray", dtype: str = "FLOAT32") -> bytes:
    """Encode a float list as raw little-endian bytes for a Redis VECTOR field.

    The byte width MUST match the index field's ``TYPE`` — RediSearch rejects a
    query blob whose size does not equal ``dim * sizeof(dtype)``.  Use the same
    ``dtype`` that the target index was created with.
    """
    code = _DTYPE_STRUCT_CODE.get(dtype.upper())
    if code is None:
        raise ValueError(
            f"Unsupported Redis vector dtype {dtype!r}; "
            f"expected one of {sorted(_DTYPE_STRUCT_CODE)}"
        )
    if isinstance(vector, np.ndarray):
        # A row's bytes are what struct.pack makes of its values (both round to nearest even), without a Python loop.
        with np.errstate(over="ignore"):  # an overflow is checked for below and raised as struct.pack does
            packed = np.ascontiguousarray(vector, dtype=_DTYPE_NUMPY[dtype.upper()])
        if packed.dtype.itemsize < vector.dtype.itemsize and (np.isfinite(vector) & np.isinf(packed)).any():
            raise OverflowError(f"float too large to pack with {code} format")  # struct.pack's answer for the same value
        return packed.tobytes()
    return struct.pack(f"<{len(vector)}{code}", *vector)


def bytes_to_vector(blob: bytes, dtype: str = "FLOAT32") -> list[float]:
    """The inverse of ``vector_to_bytes``."""
    code = _DTYPE_STRUCT_CODE.get(dtype.upper())
    if code is None:
        raise ValueError(f"Unsupported Redis vector dtype {dtype!r}; expected one of {sorted(_DTYPE_STRUCT_CODE)}")
    width = struct.calcsize(code)
    return list(struct.unpack(f"<{len(blob) // width}{code}", blob))


def vector_point_to_hash_fields(point: VectorPoint, dtype: str = "FLOAT16") -> Dict[str, Any]:
    """Convert a VectorPoint to a flat dict of HSET fields.

    Structure stored under key ``{collection}:{point_id}``::

        {
          "page_content": "...",
          "dense_embedding": b"...",  # binary FLOAT16/FLOAT32 blob
          "metadata_orgId": "...",    # flattened metadata fields (TAG indexed)
          "metadata_virtualRecordId": "...",
          ...                         # any additional metadata_* fields
        }

    Metadata is stored only in flattened ``metadata_*`` keys (needed for
    Redis FT TAG indexing).  On read, ``reconstruct_metadata`` rebuilds the
    nested ``metadata`` dict from those keys, avoiding data duplication.

    The ``dense_embedding`` is stored as a binary blob (not a JSON float array)
    so Redis can map it directly into the HNSW index without text parsing.
    The byte width is determined by ``dtype`` (FLOAT16 = 2 bytes/dim,
    FLOAT32 = 4 bytes/dim) and must match the ``TYPE`` used in ``FT.CREATE``.
    """
    fields: Dict[str, Any] = {
        "page_content": point.payload.get("page_content", ""),
    }
    if point.dense_vector is not None:
        fields["dense_embedding"] = vector_to_bytes(point.dense_vector, dtype)

    metadata = point.payload.get("metadata", {})
    for k, v in metadata.items():
        fields[f"metadata_{k}"] = _coerce_hash_value(v)

    for field in (
        CONNECTOR_IDS_FIELD,
        RECORD_GROUP_IDS_FIELD,
        ROOT_RECORD_GROUP_IDS_FIELD,
    ):
        fields[field] = join_tag_values(point.payload.get(field))

    for key in SCOPE_KEYS:  # only when the writer stamped them
        if key in point.payload:
            fields[key] = join_tag_values(point.payload[key]) if key in SCOPE_LIST_KEYS else point.payload[key]

    return fields


def join_tag_values(value: Any) -> str:
    """Serialize a membership array as a comma-joined Redis TAG string.

    UUIDs contain no commas. Never ``json.dumps`` the list — Redis TAG
    matching would then look for a JSON blob instead of individual ids.
    """
    if not value:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value if v is not None and str(v))
    return str(value)


def split_tag_values(value: Any) -> List[str]:
    """Reconstruct a membership array from a Redis TAG hash field."""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if v is not None and str(v)]
    return [p for p in str(value).split(",") if p]


def parse_search_rows(raw: Any) -> Tuple[List[tuple], int]:
    """Split an ``FT.SEARCH`` reply into ``(key, {field: value})`` rows.

    The reply is a flat ``[total, key1, fields1, key2, fields2, ...]`` list.
    Returns the parsed rows and how many rows the reply actually contained: a
    caller paging through results uses the raw count to decide whether it saw a
    full page, and using the parsed count instead would let one unreadable
    document end the walk early and silently skip the rest.
    """
    if not raw or not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return [], 0

    rows: List[tuple] = []
    raw_rows = 0
    items = list(raw[1:])
    i = 0
    while i < len(items) - 1:
        key = items[i]
        fields_list = items[i + 1]
        i += 2
        raw_rows += 1
        if not isinstance(fields_list, (list, tuple)):
            continue
        try:
            rows.append((key, _parse_fields_list(fields_list)))
        except Exception:
            continue
    return rows, raw_rows


def parse_aggregate_rows(raw: Any) -> Tuple[List[tuple], int, int]:
    """Split an ``FT.AGGREGATE ... WITHCURSOR`` reply into rows and a cursor id.

    The reply is ``[[total, row1, row2, ...], cursor_id]`` where each row is a
    flat ``[name, value, ...]`` list and the document key arrives as ``__key``
    because the caller asked for it via ``LOAD @__key``. A cursor id of 0 means
    the walk is finished. Returns ``(rows, cursor_id, unparsed_row_count)``.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return [], 0, 0

    results, cursor = raw[0], raw[1]
    try:
        cursor_id = int(_decode(cursor) or 0)
    except (TypeError, ValueError):
        cursor_id = 0

    rows: List[tuple] = []
    unparsed = 0
    if isinstance(results, (list, tuple)):
        for row in list(results)[1:]:
            fields = _parse_fields_list(row)
            key = fields.get("__key")
            if not key:
                unparsed += 1
                continue
            rows.append((key, fields))
    return rows, cursor_id, unparsed


def within_values_count(fields: Dict[str, Any], limits: List[tuple]) -> bool:
    """True when every ``(field, upper_bound)`` holds for this document.

    Mirrors the "absent field counts as zero" semantics of the other providers'
    array-length filters.
    """
    for redis_field, limit in limits:
        raw = fields.get(redis_field)
        if isinstance(raw, bytes):
            raw = raw.decode(errors="replace")
        if len(split_tag_values(raw)) > limit:
            return False
    return True


def fields_match(fields: dict[str, Any], expr: FilterExpression) -> bool:
    """Whether a point's own fields allow what the index found it by. Redis can store a change without indexing it: after a
    background scan met the memory limit it indexes none until it restarts, and still finds a point by what it held
    before. A field the reply does not carry decides nothing."""
    return (
        all(_meets(fields, c) is not False for c in expr.must)
        and (not expr.should or any(_meets(fields, c) is not False for c in expr.should))
        and not any(_meets(fields, c, exactly=True) for c in expr.must_not)
    )


def _meets(fields: dict[str, Any], cond: FieldCondition, *, exactly: bool = False) -> bool | None:
    """None when the field is not there, or the condition names no value (a range). The index compares tags without case;
    ``exactly`` does not."""
    raw = fields.get(cond.key.replace(".", "_"))
    if raw is None or (cond.value is None and cond.values is None):
        return None

    def tag(value: object) -> str:
        return str(value).strip() if exactly else str(value).strip().casefold()

    wanted = {tag(v) for v in (cond.values if cond.values is not None else [cond.value])}
    return not wanted.isdisjoint(tag(t) for t in _decode(raw).split(","))


def _coerce_hash_value(v: Any) -> Union[str, int, float, bytes]:
    """Coerce a metadata value to a type Redis HSET accepts.

    Redis commands only accept bytes, str, int, or float.  Booleans, None,
    lists, dicts, and other types are serialized to their string representation.
    """
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(v).lower()  # "true" / "false"
    if isinstance(v, (int, float, str, bytes)):
        return v
    # Lists, dicts, and other complex types → JSON-like string
    import json
    try:
        return json.dumps(v)
    except (TypeError, ValueError):
        return str(v)


def _scope_payload(doc: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in (*SCOPE_KEYS, SCOPE_FENCE_FIELD):
        if key not in doc:
            continue
        if key in SCOPE_LIST_KEYS:
            out[key] = split_tag_values(doc[key])
        elif key in (SCOPE_VERSION_FIELD, SCOPE_GENERATION_FIELD, SCOPE_FENCE_FIELD):
            out[key] = int(doc[key]) if str(doc[key]).lstrip("-").isdigit() else doc[key]
        else:
            out[key] = doc[key]
    return out


def hash_doc_to_payload(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild a VectorPoint payload from a flattened Redis HASH document."""
    return {
        **_scope_payload(doc),
        "page_content": doc.get("page_content", ""),
        "metadata": reconstruct_metadata(doc),
        CONNECTOR_IDS_FIELD: split_tag_values(doc.get(CONNECTOR_IDS_FIELD)),
        RECORD_GROUP_IDS_FIELD: split_tag_values(doc.get(RECORD_GROUP_IDS_FIELD)),
        ROOT_RECORD_GROUP_IDS_FIELD: split_tag_values(
            doc.get(ROOT_RECORD_GROUP_IDS_FIELD)
        ),
    }


def coerce_payload_hash_value(value: Any) -> Union[str, int, float, bytes]:
    """Coerce a set_payload value to a Redis HASH field.

    Lists become comma-joined TAG strings (UUIDs have no commas).
    """
    if isinstance(value, (list, tuple)):
        return join_tag_values(value)
    return _coerce_hash_value(value)


def reconstruct_metadata(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild the nested ``metadata`` dict from flattened ``metadata_*`` keys.

    Also handles legacy documents that still carry the nested ``metadata`` blob.

    Because Redis HASH fields are always strings, values that were originally
    int, float, or bool are recovered via ``_recover_typed_value``.
    """
    if "metadata" in doc and isinstance(doc["metadata"], dict):
        return doc["metadata"]
    return {
        k[len("metadata_"):]: _recover_typed_value(v)
        for k, v in doc.items()
        if k.startswith("metadata_")
    }


def _recover_typed_value(v: Any) -> Any:
    """Best-effort recovery of original Python types from Redis string values.

    Redis HASH fields are always returned as strings.  We wrote booleans as
    "true"/"false", ints as their decimal repr, and complex types as JSON.
    This function reverses that coercion so downstream code sees the original
    types (int comparisons, bool checks, etc.).
    """
    if not isinstance(v, str):
        return v
    # Booleans (written by _coerce_hash_value as "true"/"false")
    if v == "true":
        return True
    if v == "false":
        return False
    # Empty string → was None on write
    if v == "":
        return None
    # Integer
    try:
        return int(v)
    except ValueError:
        pass
    # Float (only if it contains a dot or 'e' to avoid int→float promotion)
    if "." in v or "e" in v.lower():
        try:
            return float(v)
        except ValueError:
            pass
    # JSON compound types (lists, dicts)
    if v.startswith(("{", "[")):
        import json
        try:
            return json.loads(v)
        except (json.JSONDecodeError, ValueError):
            pass
    return v


def _decode(val: Any) -> str:
    """Decode bytes to str; pass-through for already-decoded strings."""
    if isinstance(val, bytes):
        return val.decode(errors="replace")
    return str(val) if val is not None else ""


def _parse_fields_list(fields_list: Any) -> Dict[str, Any]:
    """Convert a flat alternating [name, value, ...] list into a dict.

    All field names are decoded to str so look-ups are consistent regardless
    of ``decode_responses`` setting.
    """
    fields: Dict[str, Any] = {}
    if not isinstance(fields_list, (list, tuple)):
        return fields
    items = list(fields_list)
    i = 0
    while i < len(items) - 1:
        fname = _decode(items[i])
        fval = items[i + 1]
        fields[fname] = fval
        i += 2
    return fields


def _as_map(obj: Any) -> Dict[str, Any]:
    """Normalise a Redis map reply to a ``{str: value}`` dict.

    Handles both RESP2 (flat ``[k, v, k, v, ...]`` list) and RESP3 (native
    dict) representations, decoding all keys to ``str``.
    """
    if isinstance(obj, dict):
        return {_decode(k): v for k, v in obj.items()}
    return _parse_fields_list(obj)


def decode_hash_doc(raw: Any) -> Dict[str, Any]:
    """Decode an HGETALL reply into a ``{str: str}`` dict for payload reconstruction.

    - Bytes keys/values are decoded to str.
    - The ``dense_embedding`` field (binary blob) is skipped — it carries no
      useful information outside of the HNSW index and would corrupt string
      processing downstream.
    """
    if not raw:
        return {}
    if isinstance(raw, dict):
        items_iter = raw.items()
    else:
        # RESP2 flat [k, v, k, v, ...] list
        items_list = list(raw)
        items_iter = (  # type: ignore[assignment]
            (items_list[i], items_list[i + 1])
            for i in range(0, len(items_list) - 1, 2)
        )

    result: Dict[str, Any] = {}
    for k, v in items_iter:
        key = _decode(k)
        if key == "dense_embedding":
            continue
        result[key] = _decode(v) if isinstance(v, bytes) else (v if v is not None else "")
    return result


def parse_ft_hybrid_reply(reply: Any) -> List[Tuple[str, float]]:
    """Parse an ``FT.HYBRID`` reply and return ``(full_key, score)`` pairs.

    Redis 8.4 ``FT.HYBRID`` returns a map (not the ``FT.SEARCH`` array shape).
    Under RESP2 (``decode_responses=False``) it arrives as a flat key/value list::

        [b"total_results", 2,
         b"results", [
             [b"__key", b"records:id1", b"__score", b"0.03"],
             [b"__key", b"records:id2", b"__score", b"0.03"],
         ],
         b"warnings", [],
         b"execution_time", b"3.2"]

    Each result entry is a flat field list from ``LOAD 2 @__key @__score``.
    The caller is responsible for fetching the full document payload via a
    pipelined ``HGETALL`` on each returned key.
    """
    pairs: List[Tuple[str, float]] = []
    if not reply:
        return pairs

    top = _as_map(reply)
    raw_results = top.get("results")
    if not isinstance(raw_results, (list, tuple)):
        return pairs

    for entry in raw_results:
        fields = _as_map(entry)

        score_raw = fields.get("__score") or fields.get("@__score") or "0"
        try:
            score = float(_decode(score_raw))
        except (TypeError, ValueError):
            score = 0.0

        key_str = _decode(fields.get("__key") or fields.get("@__key") or "")
        if key_str:
            pairs.append((key_str, score))

    return pairs


def ft_search_warnings(reply: Any) -> list[str]:  # noqa: ANN401
    """The ``warning`` entries of a RESP3 ``FT.SEARCH`` reply (``Timeout limit was reached`` for a query cut short by its ``TIMEOUT``).
    A RESP2 reply has no such field, so it reports none."""
    if not isinstance(reply, dict):
        return []
    return [_decode(w) for w in _as_map(reply).get("warning") or ()]


# RediSearch's query warnings: every one says the reply may hold only part of the matches (cut by the TIMEOUT, by the prefix expansion
# limit, by a shard out of memory or by slots that could not be read), but for the notice that a TIMEOUT above the foreground maximum was
# lowered to it, which changes no answer. Only the first is a run out of time.
_TIMED_OUT_WARNING = "Timeout limit was reached"
_COMPLETE_WARNINGS = ("effective timeout was capped",)


def ft_search_cut(reply: Any) -> str | None:  # noqa: ANN401
    """Why an ``FT.SEARCH`` reply holds only part of its matches (``timeout``, or ``partial`` for another limit), None for a whole one."""
    warnings = [w for w in ft_search_warnings(reply) if not any(text in w for text in _COMPLETE_WARNINGS)]
    if not warnings:
        return None
    return "timeout" if any(_TIMED_OUT_WARNING in w for w in warnings) else "partial"


def ft_search_total(reply: Any) -> int:  # noqa: ANN401
    """How many documents an ``FT.SEARCH`` matched, from a RESP3 map or a RESP2 list."""
    if isinstance(reply, dict):
        total = reply.get("total_results", reply.get(b"total_results"))
    else:
        total = reply[0] if isinstance(reply, (list, tuple)) and reply else None
    if total is None:
        raise ValueError(f"FT.SEARCH reply has no total: {type(reply).__name__}")
    return int(total)


# Says nothing about the reply it comes with: a scan of the stored documents (``FT.ALTER``) once ran out of memory. Every reply carries it until
# the server restarts, whatever the query names, so refusing on it would stop every delete until then.
_UNFINISHED_SCAN_WARNING = "Index contains partial data"


def whole_ft_reply(reply: Any, index: str, *, ids_only: bool = False) -> Any:  # noqa: ANN401
    """A RESP3 ``FT.SEARCH`` / ``FT.AGGREGATE`` / ``FT.CURSOR READ`` reply in the RESP2 shape this module's parsers read.

    Raises ``PartialResult`` when the server says it answered with part of the matches. Over its memory limit it answers every query with
    none, and over RESP2 that reads as "nothing matches": a delete would report success and leave every point. ``ids_only``: the
    command ran with ``NOCONTENT``. A row whose document changed while the query ran has None for its fields, as over RESP2."""
    found, cursor = (reply[0], reply[1:]) if isinstance(reply, (list, tuple)) and reply and isinstance(reply[0], dict) else (reply, None)
    if not isinstance(found, dict):
        return reply
    warnings = [w for w in ft_search_warnings(found) if not any(text in w for text in (*_COMPLETE_WARNINGS, _UNFINISHED_SCAN_WARNING))]
    if warnings:
        raise PartialResult(f"{index}: {'; '.join(warnings)}")
    top = _as_map(found)
    flat: list[Any] = [top.get("total_results", 0)]
    for row in _resp3_results(found):
        if cursor is None:
            flat.append(row["id"])
        if not ids_only:
            fields = row.get("extra_attributes")
            flat.append([part for pair in fields.items() for part in pair] if isinstance(fields, dict) else fields)
    return flat if cursor is None else [flat, *cursor]


def _resp3_results(reply: dict) -> list[dict[str, Any]]:
    return [_as_map(entry) for entry in _as_map(reply).get("results") or ()]


def parse_ft_scored_keys(reply: Any, field: str | None = None) -> list[tuple[str, float]]:  # noqa: ANN401
    """``(full_key, score)`` pairs of an ``FT.SEARCH`` reply, in its order.

    With ``field`` None the command ran with ``WITHSCORES NOCONTENT``: ``[total, key, score, ...]``. Otherwise with ``RETURN 1 <field>``:
    ``[total, key, [field, value], ...]``, the score read from that field (a KNN distance). Another shape raises: reading on would return a
    short, wrong answer. A RESP3 reply (a map) holds the same in ``results``: ``id`` with ``score``, or the field in ``extra_attributes``.
    """
    if isinstance(reply, dict):
        return [(_decode(e["id"]), float(_decode(e["score"] if field is None else _as_map(e["extra_attributes"])[field])))
                for e in _resp3_results(reply)]
    items = list(reply[1:]) if reply else []
    if len(items) % 2:
        raise ValueError(f"FT.SEARCH reply has {len(items)} items after the count, not key/score pairs")
    pairs: list[tuple[str, float]] = []
    for key, value in zip(items[::2], items[1::2]):
        score = value if field is None else dict(zip((_decode(f) for f in value[::2]), value[1::2]))[field]
        pairs.append((_decode(key), float(_decode(score))))
    return pairs


def parse_ft_search_reply(reply: Any, *, with_scores: bool = False) -> List[SearchResult]:
    """Parse a plain ``FT.SEARCH`` reply (ON HASH, no RETURN clause) into SearchResult objects.

    With ON HASH and no RETURN/NOCONTENT, Redis returns all hash fields::

        [total_count,
         b"prefix:id1", [b"page_content", b"...", b"metadata_orgId", b"..."],
         b"prefix:id2", [...], ...]

    Without ``WITHSCORES`` no score is available and every hit gets 0.0. With ``with_scores`` (the command ran with ``WITHSCORES``) each
    key is followed by its score, then its fields.
    The ``dense_embedding`` binary blob is present in the field list but is
    decoded and discarded by ``decode_hash_doc``.
    """
    results: List[SearchResult] = []
    if isinstance(reply, dict):          # RESP3: each result's fields are a map, its score a number
        for e in _resp3_results(reply):
            key_str = _decode(e["id"])
            payload = hash_doc_to_payload(decode_hash_doc(e.get("extra_attributes") or {}))
            score = float(_decode(e["score"])) if with_scores else 0.0
            results.append(SearchResult(id=key_str.rsplit(":", 1)[-1] if ":" in key_str else key_str, score=score, payload=payload))
        return results
    if not reply or not isinstance(reply, (list, tuple)):
        return results

    items = list(reply[1:])
    step = 3 if with_scores else 2
    if with_scores and len(items) % step:
        raise ValueError(f"FT.SEARCH WITHSCORES reply has {len(items)} items after the count, not a multiple of 3 (key, score, fields)")
    i = 0
    while i < len(items) - (step - 1):
        raw_key = items[i]
        fields_list = items[i + step - 1]
        score = 0.0
        if with_scores:
            # The command and this parser are one contract: a reply that is not "key, score, fields" means WITHSCORES was dropped or the shape
            # changed, and reading on would return a short, wrong answer. float() raises (ValueError, or TypeError for a field list).
            score = float(_decode(items[i + 1]))
        i += step

        if not isinstance(fields_list, (list, tuple)):
            continue

        doc = decode_hash_doc(_parse_fields_list(fields_list))
        payload = hash_doc_to_payload(doc)

        key_str = _decode(raw_key)
        point_id = key_str.rsplit(":", 1)[-1] if ":" in key_str else key_str
        results.append(SearchResult(id=point_id, score=score, payload=payload))

    return results
