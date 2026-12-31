# Messaging — agent guide

This folder is PipesHub's broker layer: producers, consumers and their retry, commit and dead-letter rules on Kafka, Redis Streams and PostgreSQL. Read this before you change a consumer, a handler under `kafka/handlers/`, the error classifier, or anything a handler raises. Repo-wide rules are in the root [AGENTS.md](../../../../../AGENTS.md). How the indexing consumer loop, scheduling, retries and leases work is in [docs/indexing-service.md, 4.1 Consumer loop](../../../../../docs/indexing-service.md#41-consumer-loop); read it first. This file adds only what that document does not state plainly.

## How it fits

```mermaid
flowchart LR
  Prod["Producers<br/>(Node, connectors, indexing)"] --> Broker[("Kafka / Redis Streams / PostgreSQL<br/>MESSAGE_BROKER")]
  Broker --> Cons["Consumer<br/>main loop: reads, acks, commits"]
  Cons -->|handler on the worker loop| H["Handler<br/>True / False / raise"]
  H -->|raised| Cls["MessageErrorClassifier<br/>TERMINAL or TRANSIENT"]
  Cls -->|TRANSIENT, attempts left| Retry["retry with backoff"]
  Cls -->|TERMINAL or attempts exhausted| Sink["AbandonedMessageSink<br/>then ack / commit (dead letter)"]
```

Feature code gets a producer or consumer from `MessagingFactory`, never from a broker client (root rule).

## Files

| File | What it does |
| --- | --- |
| `error_classifier.py` | `MessageErrorClassifier.classify_by_exception`: TERMINAL or TRANSIENT for any exception |
| `disposition.py` | `AbandonedMessageSink`: told before a message is given up on, so its record can end in a visible state (best effort); `keep_stale_delete` |
| `message_log.py` | One delivery's log context and its one `message.end` line |
| `work_hold.py` | `work_held`, `embedding_held`: whether a plug-in put an organisation, a connector or the models it needs on hold |
| `dead_letters.py` | `keep_value`, `keep_message`: hand a message to the plug-in's store before it is dropped (Redis Streams, Kafka) |
| `backpressure.py` | `BackpressureCoordinator` (downstream 429s, one per process) and `BackpressureEpisode` (when a consumer logs that reads are held) |
| `kafka/consumer/consumer.py`, `redis_streams/consumer.py` | `KafkaMessagingConsumer`, `RedisStreamsConsumer`: entity, sync and config events |
| `kafka/consumer/indexing_consumer.py`, `redis_streams/indexing_consumer.py` | `IndexingKafkaConsumer`, `IndexingRedisStreamsConsumer`: record events |
| `postgres/consumer.py` | `PgMessagingConsumer`: both kinds on the PostgreSQL broker (no lane streams, no fair scheduler, no backpressure pause; the claim itself takes orgs and connectors in turn, `queue._fair_claim`) |
| `kafka/consumer/watermark_committer.py`, `scheduling/offset_tracker.py` | `WatermarkCommitter` (when to commit) and `PartitionOffsetTracker` (what is safe to commit) |
| `kafka/handlers/` | The handlers: `record.py`, `entity.py`, `ai_config.py` |
| `../../exceptions/non_retryable.py` | `NonRetryableError`: never retried, wherever it sits in the cause chain |

The full map is [docs/indexing-service.md, 6. Where things live](../../../../../docs/indexing-service.md#6-where-things-live).

## Rules

- **Raise typed errors, or keep the HTTP status on the exception.** The classifier decides retry or dead letter from the exception's type and status. It walks the whole cause chain for typed errors (`NonRetryableError`, the `CONTENT_ERRORS`, `ValidationError`, `JSONDecodeError`, ...), classifies `botocore` root exceptions by AWS `Error.Code` before HTTP status (`_classify_boto_error`, so retryable throttling and socket-timeout codes that AWS answers with HTTP 400 stay transient while client/config errors stay terminal), and then reads a status from the **root cause** with `extract_status_code`: `.status_code`, an int `.status`, an int `.code`, `.response.status_code`, aiohttp's `ClientResponseError` or botocore's `HTTPStatusCode`. 408, 409, 429 and every 5xx are retried; any other 4xx is terminal (`classify_by_http_status`). Pinned by `test_error_classifier.py` and `test_exception_classification_integration.py`.
- **Anything the classifier does not recognise is TRANSIENT.** It is the last line of `_classify_by_exception_impl`, and `classify_by_exception` itself never raises (a classifier failure is TRANSIENT too). So a bare `Exception("401 Unauthorized")` with no cause is retried up to `MAX_DELIVERY_ATTEMPTS` before it is dead-lettered. To stop retries, raise `NonRetryableError` (or chain `from` it), or let the client's exception with its status through.
- **A deliberate verdict must use a `DocumentProcessingError` subclass.** A plain `DocumentProcessingError` raised `from` a model or store outage (`_outage_types` and `_is_boto_outage` in `error_classifier.py`: `LLMUnavailableError`, botocore transport/throttling/availability outages, and the blob storage, Neo4j, ArangoDB and PostgreSQL outage types) is read as an outage and retried (rule 0c4): it is the processor's catch-all, which says only where the error was caught. To fail the record for good after an outage, raise a subclass from it, as `ProviderRateLimitedTooLongError` does. A new outage type belongs in `_outage_types` only when it never says anything about the file. Pinned by `test_error_classifier.py`.
- **Let handler failures reach the consumer.** A handler returns `True` when done or when the message is not for it, `False` only to ask for the message again, and raises on failure. Catching an exception and returning `False` turns every failure into a retry, because the consumer can only read `False` as "deliver again". Log the failure once and raise; the contract is in [docs/logging.md, "Messaging consumers"](../../../../../docs/logging.md#messaging-consumers). Pinned by `test_handler_failures_reach_classifier.py`.
- **A message is never abandoned silently.** Before a consumer given a `disposition_sink` (the indexing consumers and `PgMessagingConsumer`) dead-letters a message it tells its `AbandonedMessageSink` (`RecordEventHandler` for record events), so the record can be left FAILED instead of QUEUED forever. This is best effort: `notify_abandoned` logs a sink failure and returns, and the consumer settles the message anyway, so the record can stay QUEUED. The exceptions to the order are a stale PostgreSQL delivery and a PostgreSQL hand-back given up at the backstop (the handler has released the record lease by then): `_abandon(..., claim_first=True)` dead-letters first and tells the sink only if this consumer still held the claim. The sink takes the record lease before it fails a QUEUED record too, and leaves one another delivery holds alone (a dead-lettered PostgreSQL row lets the record's next message run); once it has swapped a record to FAILED it wakes the next queued copy, even when a later step fails. `KafkaMessagingConsumer` and `RedisStreamsConsumer` have no sink and settle a terminal failure without telling anyone. A new give-up path goes through the consumer's existing abandon step (`__abandon_message` in the indexing consumers); see `test_disposition.py`.
- **Work on hold waits; it does not fail.** Where work starts, ask `work_held` (`work_hold.py`) before anything is written: a record event (`RecordOnHold`) and a pipeline stage job (`StageInBackoff`). Pass `models=True` where the work calls the organisation's AI models (both of these and the sweeps): it then also waits while one of those is paused. Work that only embeds (record titles) asks `embedding_held`, the same answer for every organisation, and goes back on its topic. A hold can last days, so its backlog must leave the queue, or it takes buffer places and claim turns from everybody else: a waiting connector record is acknowledged and marked with `set_aside_updates` (`rate_limit_deferral.py`), a QUEUED stage job is acknowledged as an unpublished claim, and the stranded-record and stage sweeps, which pass over what is on hold, send them again afterwards. Only what a sweep's own event could not replace goes back to the queue, with no attempt counted and `held_delay_s()` of waiting: an upload, an already indexed record, a forced or partial re-index, any flag that is not in `_FLAGS_OF_PLAIN_EVENTS` (`kafka/handlers/record.py`); add a flag there only when it asks for no work. A delete is never held. A connector's sync does not ask here. Without a plug-in under `WORK_HOLD` nothing is held. Pinned by `test_5c_*` and `test_5d_*` in `tests/integration/pg_runtime/`.
- **A dropped message is kept first, when a plug-in can keep it.** On Redis Streams and Kafka the acknowledgement is the end of a message, so every give-up path calls `keep_value` or `keep_message` (`dead_letters.py`) before it settles one; PostgreSQL keeps a `dead` row itself. They do nothing in a build whose plug-ins provide no `DEAD_LETTERS`. When keeping fails the message is not settled: it is read again (Redis: stays pending; Kafka: rewound, its copy queued again, or, when that fails too, back in the buffer). Not kept: an event that indexes one record (`WAIT_TOLERANT_EVENT_TYPES`) and that a consumer gave up on after parsing it (the record itself ends FAILED), a message that names no organisation (the signed one, or the payload's where unsigned messages are accepted), and anything on the broadcast consumer. Such an event refused for its age at parse is kept: on these two brokers the sink is told no record then (only a `deleteRecord`, next rules), so the record stays QUEUED until the stranded-record sweep sends it again (PostgreSQL reads the stale message for the sink, and the record ends FAILED). Pinned by `test_dead_letters_kept.py`.
- **An outage of a service is never an attempt.** A call the parsing service refused before it did any work for the record (open circuit, connection never made, 429, `424` with `details.reason=ai_settings_unavailable`, Docling not serving) is handed back by the record handler (`_wait_out_dependency`, `DependencyUnavailableRequeue`) and never charged. `dependency_outage` (`app/services/parsing/outage.py`) is the only classifier; a new outage type is added there, not to `error_classifier.py`. The outage's start rides in the message (`dependencyOutageSinceMs`): kept before a parse returned, dropped by a counted failure or any hand-back after a parse (consumers' `_requeue_message`, `drop_outage`), and an outage hand-back neither counts nor clears the delivery count (`keeps_delivery_count`). A request that reached the service stays counted: the record may have caused it. Pinned by `test_record_dependency_unavailable.py` and `test_dependency_outage_brokers.py`.
- **A stalled download from the connector is not an attempt either.** `make_api_call` (`app/utils/api_call.py`) gives up on a connection or a read that stalls past its limits (`_CALL_SOCK_READ_S`) and raises `ApiCallTimedOut`, which it does not retry for a download to the spool, wherever its body was held when it stalled (any other caller keeps its retries, `ApiCallTimedOut.retryable`); a body written to the spool file has no overall limit, so a large file from a slow but steady source finishes, while what it reads into memory keeps the overall one (`_CALL_TOTAL_S`). The record handler hands a stalled download back after `DOWNLOAD_STALL_REQUEUE_DELAY_S` (`DownloadStalledRequeue`, `download_stall.py`) without counting an attempt; it counts toward the delivery backstop, so a source that never answers still ends the record. A reader waiting on the record (parse now, a resumed enrichment) gets the ordinary failure instead. Pinned by `test_connector_stream_stalled.py`, `test_api_call_spool.py` and `TestTimeouts` in `test_api_call.py`.
- **Poison is only what can never parse.** The parse step (`__parse_message` in `IndexingKafkaConsumer`, `_parse_message` in `IndexingRedisStreamsConsumer`) answers `None` for bytes that are not UTF-8, text that is not JSON, a rejected envelope, or JSON that is not a `StreamMessage`; that message is dead-lettered at once. The generic consumers (`RedisStreamsConsumer`, its broadcast subclass and `KafkaMessagingConsumer`) dead-letter JSON that is not an object (a list, a number, a boolean or `null`) on its first delivery too. A key-store or network failure while parsing must raise instead, so the message is read again. Never log the message value; log its size. Pinned by `test_kafka_indexing_poison_offset.py`, `test_redis_read_phase_parse_failure.py`, `test_postgres_undecodable_message.py`, `test_error_classifier_poison.py`, `test_redis_streams_consumer_message_end.py` and `test_kafka_consumer_message_end.py`.
- **`deleteStoredDocuments` is not the only record of its files.** Its sender saves them first (`app/connectors/services/owed_files.py`) and the storage-release loop sends a new message until they are gone, so the type stays out of `WAIT_TOLERANT_EVENT_TYPES`: a stale one may be refused. Send one before a graph delete only through `save_then_send`, and take a file out of its entry (`settle_owed_files`) only when it is gone or is to be kept, never after a failed read or removal. Pinned by `tests/unit/connectors/services/test_owed_files.py`; the whole path is in [docs/indexing-service.md](../../../../../docs/indexing-service.md), "The stored files of a delete".
- **A `deleteRecord` refused for its age is saved before it is settled.** It stays out of `WAIT_TOLERANT_EVENT_TYPES`, and once refused nothing else names what its record left (stored model results, text in conversations). So each indexing consumer calls `keep_stale_delete` (`disposition.py`), which reads the message again with only the age waived and has the sink save an entry for the janitor (`app/connectors/services/conversation_redaction_intents.py`); a failure to save it raises, so the message is read again until it is saved, on PostgreSQL as a hand-back that counts no attempt and has no limit (`StaleDeleteNotSaved`). Never save one from a message whose signature did not verify. Pinned by `test_stale_delete_kept.py`.
- **A message that only waited in the broker is not stale.** Each indexing consumer and each simple consumer gives the envelope opener the broker's own time for the message (`accepted_at`: the Redis entry id, a `LogAppendTime` Kafka timestamp, the insert time of a PostgreSQL queue row), never a time the producer wrote. An event type joins `WAIT_TOLERANT_EVENT_TYPES` (`app/core/envelope.py`) only when its handler decides from what is stored when it runs, so that running late or twice changes nothing. The rule and what it costs are in [docs/org-context.md](../../../../../docs/org-context.md), "Signature age". Pinned by `test_late_message_brokers.py`.
- **Kafka indexing offsets are settled in one place.** With fair scheduling, an offset is marked done in `PartitionOffsetTracker` and committed only through `WatermarkCommitter`; without it, `_commit_offset` commits the record's own offset. Both run on the main loop. Don't call `consumer.commit` from new code. A failed commit is not a handler failure: it is logged once as `index.commit_failed`, and once settling has started the delivery is not charged a retry or published again. Pinned by `test_kafka_watermark_committer.py`, `test_kafka_commit_coalesce.py`, `test_partition_offset_tracker.py` and `test_indexing_end.py`.
- **Log backpressure once per episode.** An indexing consumer asks its `BackpressureEpisode` (`engaged()`, `cleared(now)`) whether to log; never log on each loop turn, where the condition flips on nearly every finish. Details in [docs/indexing-service.md, 4.1](../../../../../docs/indexing-service.md#41-consumer-loop) ("Backpressure log"). `BackpressureCoordinator` is shared by service clients on the worker loop and consumers on the main loop, so it takes a thread lock on every access. Pinned by `test_kafka_backpressure_log_episodes.py`, `test_redis_backpressure_log_episodes.py` and `test_backpressure_threads.py`.
- **A consumer change covers every broker.** A fix to one broker's loop usually has a twin in the others: Kafka and Redis Streams, each with a fair and a FIFO loop, and PostgreSQL. Change each one that has the same behaviour, with a test per broker (as `test_parse_now_priority_kafka.py`, `_redis.py` and `_postgres.py` do), or say in the PR why one broker does not need it.
- **A large download's spool file is released in `process_event`'s `finally`, first, and never travels.** `SpoolHandle` (`app/utils/spool.py`) is a local of the handler: not in `payload`, not republished, not age-trimmed while live. Its disk-full and budget-full refusals (`SpoolFull`, also a volume too full to make the run) become `SpoolFullRequeue` (`spool_requeue.py`; not counted toward the delivery backstop), never a memory fallback and never a connector-stream retry; only a file that cannot be opened (`SpoolUnavailable`) falls back to memory, before any byte. The parse is given the handle as an argument (`on_event(event, spool_handle=...)`), never inside `payload`, and `FILE_READING_ROUTES` names the types that read the file; any other type reads it into bytes in `_dispatch_event`. Pinned by `test_record_spool_lifecycle.py`, `test_download_spool.py` and `test_spooled_input_parity.py`. Design: [docs/indexing-service.md, 4.4a](../../../../../docs/indexing-service.md#44a-the-record-spool-large-downloads-go-to-disk).
- **Tests wait for an event, never a fixed `sleep`.** Wait on the task's done callback, an `asyncio.Event`, or `until(...)` from `tests/support/eventually.py`; use `done_without_waiting` to prove a call never waits.

## Decisions

- **Unknown errors are retried** (the classifier's default). Dropping a message on an error nobody classified loses work for good; a retry costs at most `MAX_DELIVERY_ATTEMPTS` runs. The price is that code must keep statuses and types on its exceptions: connectors that lost them retried revoked tokens as transient (#5941, #5705, #6018).
- **Handlers raise instead of returning `False`** (#5643, #5705). The entity, sync and AI-config handlers turned every exception into `False`, so permanent failures were retried as transient.
- **A failed commit is not a handler failure** (#6149). Treating it as one settled a Kafka delivery twice: it charged the handler and published another copy.
- **A FIFO batch stops at the first message not dispatched, and a partition whose head keeps failing is paused** (#5653, #5691). Going on lost messages; re-reading at once spun at about 2,000 polls a second. Both are described in docs/indexing-service.md 4.1.
- **Undecodable messages are poison** (#5626, #5697). Retrying a message that can never parse stalled its partition or the Redis read.
- **Backpressure is logged per episode** (#6020 for Kafka, #6237 for Redis Streams), not on every flip, which wrote hundreds of lines a minute on a saturated node.
- **Consumer tests wait for the done callback** (#6015). Sleeps made them slow and flaky.

## Changing this code

### Adding an exception a handler can raise

- Decide whether a retry could succeed. If not, subclass `NonRetryableError` (or a `CONTENT_ERRORS` type for a content failure); if it wraps a client error, raise it `from` that error so the status stays on the root.
- Add a case to `test_error_classifier.py`.

### Editing the classifier

- Typed rules that scan the chain come before the HTTP status rule; keep a new one in the right place (`_classify_by_exception_impl`'s order is part of the behaviour).
- Keep `classify_by_exception` free of raises, and keep the TRANSIENT default.

### Editing a consume loop or a handler

- Find the same code in the other brokers' consumers and change it too, with a test per broker.
- Keep broker calls (ack, commit, seek) on the main loop and handler work on the worker loop (`worker_loop.py`).
- A handler logs its own failure once and raises; `message.end` is written by the consumer.

### Removing a classifier rule or a give-up path

- Without its rule, the exception falls through to the later rules, not straight to TRANSIENT: a store 4xx at the root becomes TERMINAL through the HTTP status rule (the reason `EntityLookupUnavailableError` and `RecordSchemaNarrowError` have rules of their own). Trace the rules that follow and the retryable status sets for the root's status, check the result is what you want, and update the test that pinned it.
- A removed give-up path must not leave a message dropped without telling the `AbandonedMessageSink`.

## Tests

From `backend/python`:

```bash
pytest tests/unit/services/messaging/
pytest tests/unit/services/messaging/test_error_classifier.py tests/unit/services/messaging/test_handler_failures_reach_classifier.py
docker compose -f ../../deployment/docker-compose/integration/docker-compose.integration.messaging.yml up -d
pytest tests/integration/messaging -m integration   # skips when the brokers are not reachable
```

The rules above are pinned by the tests named in each rule. Integration tests under `tests/integration/messaging/` (`test_kafka_fair_scheduling_it.py`, `test_redis_fair_scheduling_it.py`, `test_redis_pending_recovery_it.py`, ...) run the loops against real brokers.

## Keeping this file true

When you change a rule, a decision, a file or symbol named here, or a checklist step, update this file in the same PR. Cite files and symbols, not line numbers.
