# Paid calls (the trusted core's endpoint)

Read this before you change `app/services/paid_calls/`, `app/paid_calls_main.py`, the parse route's run block, or any
code that makes a paid model call from a parser.

## What it is

A parse makes paid model calls (page OCR for a scanned PDF). `PaidCalls` (`interface.py`) is the one interface for them. A
parser asks for a purpose; it never names a model, a prompt or a cache key. Two ways to serve it:

- **In the parsing process** (the default, `parsing.podMode=remoteLegacy`): the code that has always been there.
- **In core** (`remotePaidCore`): `RemotePaidCalls` sends the page to `paid_calls_main` (port 8094, in the application
  pod), which makes the call with the org's model, the gateway and the paid-result cache.

## Rules

- **The decision is core's.** The issuer computes the record's plan (`plan.compute_caps`) and signs it into the parse grant
  as `caps`. Parsing executes it and reads no AI setting. A grant without `caps` is refused by the endpoint and runs legacy
  in the pod (`paths.open_remote_record`). Core recomputes the plan on every call and refuses a grant that allows more
  (`caps.violation`).
- **Org and record come from the verified grant only**, never from the request. The cache key is computed in core.
- **The grant and the size are checked before the body is read** (`app.py`: `GrantFirstMiddleware`, then
  `BodyLimitMiddleware`), because FastAPI reads a body before it runs a dependency. `require_grant` still checks the plan.
  A new route that takes a body gets a limit in `build_app`.
- **The path is decided once per record, at `open_run`.** A record never switches mid-record, so a run's keys are never
  split between a local and a remote manifest. A remote record retries 429 within the page deadline and another
  address when a Ready pod refuses a connection (its `paid_calls_main` is restarting); it never treats that as "no
  endpoints". When it is exhausted the record fails transient (`PaidCallsUnavailable`) and is retried as a counted
  attempt: the parse had started, so the record may be what made the endpoint fail.
- **Only a model failure is `paid_call_failed`.** A Redis failure (run state, reply memo, ceilings) is 503
  `store_unavailable`, and an identical request still being served is 503 `in_flight` (one claim per run and digest, in
  Redis, so a retry on another replica waits for the first and replays its memo). The pod waits out both like a 429.
- **A ceiling is final** (`PaidCeilingExceeded`, 429 `paid_ceiling`): never retried. Ceilings count cache misses; hits are free.
- **A run's state is in Redis** (`run_state.py`) so any replica serves any call. Keep the manifest cadence of `paid_cache/run.py`.
- **No parsing-side module imports a paid entry point.** `tests/unit/services/paid_calls/test_parsing_paid_references.py`
  lists what still does (the baseline only shrinks). In a `remotePaidCore` process those entry points raise
  `PaidCallOutsideCore` unless a legacy record lifted the tripwire (`tripwire.py`).
- A new purpose is additive: a closed enum value, a ceiling in `ceilings.py`, a golden prompt test.
- No secrets in logs; the grant is a bearer token.

## Decisions

- One endpoint process per application pod, with its own admission by bytes in flight (`admission.py`), not inside indexing.
- The Service selects the pod label `pipeshub.ai/paid-calls`, which only this release's application pods carry, so a pod
  of the previous release never receives a call. The chart cannot compare versions (one image, no `lookup` under GitOps).
- The hop is encrypted by `parsing.paidCalls.tlsSecretName` (`PAID_CALLS_TLS_CERT_FILE` and `PAID_CALLS_TLS_KEY_FILE` on the endpoint, `PAID_CALLS_CA_FILE` on the client; one of the two files alone stops the start). Without it the hop is plain HTTP and the cluster must encrypt its pod network. Certificate checks are never turned off.
- An edition may bind per-call context around each paid call through `edition_services.paid_call_scope`; the shared code reads nothing beyond the grant's own claims.

## Tests

`(cd backend/python && python -m pytest tests/unit/services/paid_calls -q)`; chart rules, from the repository root: `python3 -m unittest discover -s deployment/helm/tests -p 'test_paid_calls.py'`.
