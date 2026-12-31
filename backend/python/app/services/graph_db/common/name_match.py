"""How the knowledge-hub listings match a name query.

File names join their words with "-", "_" or ".", and a name query was matched as one literal
substring, so "printer jam" found nothing while "printer-jam" found printer-jam.pdf. Both sides
are now compared with each of those characters read as a space, one for one, so a query that
matched before still matches.

Lowercasing is not context-free for one letter: a capital sigma lowercases to "ς" at the end of
a word and to "σ" elsewhere, so the same name lowercases differently with a space or a "." after
it, and a query typed alone ends in "ς" where the name continues. Both sides read "ς" as "σ".

A query with no space, separator or sigma matches the same names either way, so the listing
compares the plain lowercased name for it (the ``kh_norm`` bind value is false) and only a query
that needs the replacements pays for them.

A file's record is named without its ending, which its ``files`` node holds under the record's id. A query
that ends in one also finds the file of exactly the name before it ("report.pdf" finds the PDF "report").

Both backends build the expressions here so the rule has one definition.
"""

import re
from typing import Any

_FILE_NAME = re.compile(r"(.+)\.([A-Za-z0-9]{1,10})", re.DOTALL)
_SEPARATORS = ("-", "_", ".")
_REPLACEMENTS = (("ς", "σ"), *((separator, " ") for separator in _SEPARATORS))
# The bind values of `name_query_params` that hold what was typed, so are of any length.
NAME_QUERY_TEXTS = ("kh_search", "kh_stem", "kh_ext")


def name_query_key(query: str) -> str:
    """``query`` as the listing compares it: lowercased, "ς" read as "σ" and each "-", "_" or "." as a space."""
    key = query.lower()
    for old, new in _REPLACEMENTS:
        key = key.replace(old, new)
    return key


def file_name_query(query: str) -> tuple[str, str] | None:
    """``query`` as a file's whole name, lowercased: the name its record holds and its ending. None when it has no ending."""
    parts = _FILE_NAME.fullmatch(query)
    return (parts[1].lower(), parts[2].lower()) if parts else None


def name_query_params(query: str) -> dict[str, Any]:
    """The ``kh_search`` and ``kh_norm`` bind values for a name query, and ``kh_stem`` and ``kh_ext`` when it is a file's whole name."""
    key = name_query_key(query)
    file = file_name_query(query)
    return {"kh_search": key, "kh_norm": " " in key or "σ" in key, **({"kh_stem": file[0], "kh_ext": file[1]} if file else {})}


def cypher_name_key(expr: str) -> str:
    """Cypher for the name ``expr`` as ``name_query_key`` reads it when ``$kh_norm``, else lowercased."""
    lowered = f"toLower({expr})"
    normalized = lowered
    for old, new in _REPLACEMENTS:
        normalized = f"replace({normalized}, '{old}', '{new}')"
    return f"(CASE WHEN $kh_norm THEN {normalized} ELSE {lowered} END)"


def aql_name_key(expr: str) -> str:
    """AQL for the name ``expr`` as ``name_query_key`` reads it when ``@kh_norm``, else lowercased."""
    lowered = f"LOWER({expr})"
    olds = ", ".join(f"'{old}'" for old, _ in _REPLACEMENTS)
    news = ", ".join(f"'{new}'" for _, new in _REPLACEMENTS)
    return f"(@kh_norm ? SUBSTITUTE({lowered}, [{olds}], [{news}]) : {lowered})"


def cypher_file_name(name: str, node_id: str) -> str:
    """Cypher for whether ``node_id`` is the file ``$kh_stem`` with the ending ``$kh_ext`` (or one that starts with it, as while typing)."""
    return (f"(toLower({name}) = $kh_stem AND EXISTS {{ MATCH (kh_xf:File {{id: {node_id}}}) "
            "WHERE replace(toLower(kh_xf.extension), '.', '') STARTS WITH $kh_ext })")


def aql_file_name(name: str, node_id: str) -> str:
    """AQL for ``cypher_file_name``; an empty ``@kh_ext`` matches nothing, for a statement that always binds both."""
    return (f'(@kh_ext != "" AND LOWER({name}) == @kh_stem '
            f'AND STARTS_WITH(SUBSTITUTE(LOWER(DOCUMENT("files", {node_id}).extension), ".", ""), @kh_ext))')
