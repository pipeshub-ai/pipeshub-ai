# Session revocation: live probes

These probes run against a real stack (a built image plus Mongo, Redis, Neo4j, Qdrant and a mail sink) and check, over
HTTP, that every token of a session stops working at once when something ends the session: a sign-out, a password
change, a role change, a lock, a deletion, a removed organisation. They cover this API, a second API instance on the
same stores, and the Python services reached directly (`GET /api/v1/health` on the query service, and the other two
services from inside the container).

They are not part of the unit tiers: they need a running stack, so CI does not run them on every pull request. The unit
and integration equivalents that CI does run are:

| What | Where | Tier |
|---|---|---|
| the session-start rule, every kind of event, no allowance | `backend/nodejs/apps/tests/libs/utils/userActivities.utils.test.ts`, `user-session.utils.test.ts`, `tests/modules/auth/logout.revocation.test.ts` | node unit (`unit-test.yml`) |
| the records the Python services read, written by every store | `tests/libs/utils/session-ended-marker.test.ts`, `session-end-writes.test.ts`, `tests/stores/pg-session-marker.itest.ts` | node unit; `pg-stores.yml` (PostgreSQL 17 and 18) |
| the Python services' rule and failure behaviour | `backend/python/tests/unit/api/middlewares/test_auth_session_ended.py` | python unit |
| notification sockets that outlive a session | `tests/modules/notification/notification.session.test.ts` | node unit |

Run the probes by hand (or from a nightly job that starts a stack) with:

```
stack/up.sh a <image> 61 48601 two          # stack "a": API 48601, second instance 48602, Python 48606, mail 48608
export STACK=a NODE=http://127.0.0.1:48601 NODE2=http://127.0.0.1:48602 PY=http://127.0.0.1:48606 \
       MP=http://127.0.0.1:48608 SINK_IP=10.249.61.30 PROJECT=sessrev-a APP_CONTAINER=sessrev-a-app-1 \
       APP2_CONTAINER=sessrev-a-app2-1 STATE_DIR=.session-revocation OUT_DIR=.session-revocation/out \
       SECRETS_FILE=stack/secrets-a.env
python3 bootstrap.py                         # the organisation, its mail sink and the people the probes use
python3 p_logout.py after-logout b           # one probe: <label> <person>
python3 p_race.py race b 15                  # 15 rounds of a refresh racing the sign-out: 0 tokens may survive
python3 p_self.py self d 5                  # the person's own password change: the token it answers with works, the old one does not
# p_socket.py needs aiohttp: run it in the python-deps image with --network host; ui.mjs is the browser journey (Playwright)
stack/down.sh a <image> 61 48601
```

Tokens are never printed (only their length). The state files hold ids and addresses only.

## The cases as one table
`p_cases.py <label>` checks, in one PASS/FAIL table, what a sign-in and its tokens must do: sign-out, reset by the mail link, the person's own
password change, removal by an administrator, refresh-token rotation (asked for with the `x-pipeshub-refresh-rotation` header; the replay grace is
60 s, so the run waits for it) and personal access tokens. Each run changes people's passwords and removes one, so it needs a fresh stack; removing a
person needs MongoDB as a replica set (`MONGO_RS=1`). `CASES="1 2"` runs a subset.

It uses people `c` to `j`, with `g` a member (the removal case), so on that fresh stack bootstrap them with these arguments
instead of the defaults above (`b` is the only admin):

```
MONGO_RS=1 stack/up.sh a <image> 61 48601 two
python3 bootstrap.py b:admin c d e f g h i j
python3 p_cases.py cases
```
