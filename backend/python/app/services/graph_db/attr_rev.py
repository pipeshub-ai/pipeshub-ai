"""The fields the store sets on every write of a record: ``attrRev`` (a counter) and ``changedAt`` (the store's clock,
epoch ms).

Claim writers compare-and-set on ``attrRev`` (``compare_and_set_nodes``), and the projector's feed reads ``changedAt``.
Each store sets them in the statement that writes, whoever the writer is: a computed value of the ``records``
collection on ArangoDB (``ATTR_REV_COMPUTED_VALUES``), a trigger on PostgreSQL (graph_0043), and the record write
statements on Neo4j (``_cypher_attr_bump``). A caller never writes them; the providers drop them from a record payload,
since a document read and written back would carry a stale ``attrRev``.
"""

#: Release switch, off in the release whose stored schemas first accept the fields (expand, then write: a strict record
#: schema of the release before would refuse a record that holds them, and so would its validator on a read-modify-write).
#: Off, ArangoDB gets no computed values and Neo4j's statements bump nothing; PostgreSQL's trigger (graph_0043) fires only
#: in a session where ``pipeshub.attr_rev_write`` is ``on``, which every app unit and every migration transaction sets from this
#: switch. The migrator does not import the app: ``backend/db/lib/release.py`` holds the same value, and a test keeps them equal.
ATTR_REV_WRITE = False

ATTR_REV = "attrRev"
CHANGED_AT = "changedAt"
STORE_SET_FIELDS = (ATTR_REV, CHANGED_AT)

#: The claim fields of a record: written only by the claim writers (``app/modules/attributes/claims.py``) through
#: ``compare_and_set_nodes``, never by a whole-record replacement.
CLAIM_FIELDS = ("sourceAttributes", "extractedAttributes", "valuesAsOf", "sourceVersion")
#: What a whole-record replacement (``update_node_if_match``) keeps from the stored record on every store: the counter counts on
#: and the claims stay. A replacement payload that carries a claim field is refused, since the stored one would win silently.
RECORD_FIELDS_A_REPLACE_KEEPS = (*STORE_SET_FIELDS, *CLAIM_FIELDS)


def refuse_claims_in_replacement(collection: str, node: dict) -> None:
    """Raise ``ValueError`` when ``node``, a whole replacement of a ``records`` document, carries a claim field."""
    if collection == "records" and (carried := sorted(f for f in CLAIM_FIELDS if f in node)):
        raise ValueError(f"a record replacement cannot carry the claim fields {carried}: write them through the claim writers")

#: ``computedValues`` of the ArangoDB ``records`` collection. ``@doc`` is the document as written (an update's merge), so
#: a payload without ``attrRev`` counts on from the stored value.
ATTR_REV_COMPUTED_VALUES = [
    {"name": ATTR_REV, "expression": "RETURN (IS_NUMBER(@doc.attrRev) ? @doc.attrRev : 0) + 1",
     "computeOn": ["insert", "update", "replace"], "overwrite": True, "failOnWarning": False, "keepNull": True},
    {"name": CHANGED_AT, "expression": "RETURN DATE_NOW()",
     "computeOn": ["insert", "update", "replace"], "overwrite": True, "failOnWarning": False, "keepNull": True},
]


def without_store_set(doc: dict) -> dict:
    """``doc`` without the store-set fields (the same object when it has none)."""
    if not any(name in doc for name in STORE_SET_FIELDS):
        return doc
    return {k: v for k, v in doc.items() if k not in STORE_SET_FIELDS}
