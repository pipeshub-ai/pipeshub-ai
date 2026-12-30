"""CHAT is a record-type name a citation carries, never a type of the shared records collection (memory v2, 3.13, CHAT-01).

A chat record lives in the conversation store and memory's own collection. `RecordType` is the records collection's
own type set: the stored record schema enumerates it, so a value there would admit a `records` row of that type and
change the records schema. Nor may a chat add an origin: record counts are by origin, a closed set in SQL. The name
is `CHAT_RECORD_TYPE` in the Node memory module (`agent-harness/domain/chat-records.ts`).
"""

from app.config.constants.arangodb import OriginTypes
from app.connectors.sources.localKB.api.knowledge_hub_models import OriginType
from app.models.entities import FIELDS_ONLY_RECORD_TYPES, RecordType
from app.schema.arango.documents import record_schema


def test_records_admit_no_chat_type() -> None:
    assert "CHAT" not in {t.value for t in RecordType}
    assert "CHAT" not in record_schema["rule"]["properties"]["recordType"]["enum"]
    assert "CHAT" not in FIELDS_ONLY_RECORD_TYPES


def test_chat_adds_no_origin() -> None:
    assert {o.value for o in OriginTypes} == {"CONNECTOR", "UPLOAD"}
    assert {o.value for o in OriginType} == {"COLLECTION", "CONNECTOR"}
