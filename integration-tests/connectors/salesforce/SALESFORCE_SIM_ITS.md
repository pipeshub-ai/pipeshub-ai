# Salesforce simulator ITs

What each case guards. All run against the Salesforce simulator (`connectors-simulator`, `connsim/sources/salesforce`)
behind a TLS front (the connector calls only an https Salesforce host), with marker `salesforce` (every case) and
`salesforce_sim` (the cases below that change, replace or fault the org). `DESIGN.md` has the set-up and
`salesforce_integration_test.py` the base lifecycle (TC-SF-001 to TC-SF-017).

Access is always PipesHub's own permission query (`filter_accessible_record_ids`, what search uses) per person, compared
with the simulator's oracle (`GET /_sim/salesforce/expected`). A difference is MISSING (in scope, not in PipesHub),
STALE (out of scope, still readable), DUPLICATE (two PipesHub records for one Salesforce record), LEAK (read but not
allowed) or DENIED (allowed but not read). Files are compared per document.

## Base lifecycle (`salesforce_integration_test.py`, scenario.py org)

| Id | Guards |
|---|---|
| TC-SF-001..003 | records type by type, every user's access, the hierarchy |
| TC-SF-004 | incremental: a record edit and a new case |
| TC-SF-005 | Chatter posts and replies, new and edited, send the deal again |
| TC-SF-006 | permission grant and revoke (manual share, unshare) |
| TC-SF-007 | owner change moves access, and back |
| TC-SF-008 / 009 | a deactivated or frozen user loses everything and gets it back |
| TC-SF-010 | a file unlinked from one record; a new version replaces the content |
| TC-SF-011 | delete and undelete (a deal with its task and file) |
| TC-SF-012 | deletes of every kind (case, task, product, account with children) |
| TC-SF-013 | modified-date sync filter narrowed (full sync) then cleared |
| TC-SF-014 | a second full sync keeps every file readable |
| TC-SF-015 | a 503 on reads fails the sync and removes nothing |
| TC-SF-016 / 017 | a long Chatter thread; more than 1,000 records |

## Access on a generated org (`salesforce_sim_access_test.py`, generated_org.py)

The simulator's `perm` org (seed 7): 60 people, roles with a 12-deep chain, View/Modify All Data, a View All
Opportunities permission set, manual shares to users, groups, roles and roles-and-subordinates, owner- and
criteria-based sharing rules, account/opportunity/case teams, territories (an Active model and a Planning one that
must grant nothing), a sharing set, queues, partner, customer and high-volume portal users, Chatter Free, a site
guest, inactive, frozen and re-created users.

| Id | Guards |
|---|---|
| TC-SF-ACC-01 | records in scope: nothing MISSING, STALE or DUPLICATE |
| TC-SF-ACC-02[kind] | one case per kind of person (19): admin (View+Modify All), View All Data, View All Opportunities permission set, re-created user (same e-mail, new id), inactive, deep role chain, no role, frozen, territory member, manager, three reps, partner, customer and high-volume portal users, Chatter Free, site guest, no Salesforce account |
| TC-SF-ACC-02b | files follow Salesforce's file sharing (owner, shares, any linked record) as far as the connector models it: no person is denied a file they may read |
| TC-SF-ACC-02c | no file on an `InternalUsers` link reaches a portal user. Strict xfail: the connector never reads `ContentDocumentLink.Visibility` |
| TC-SF-ACC-02d | archived tasks (closed, older than a year: only `queryAll` returns them) are synced. Strict xfail: tasks are read with `/query` |
| TC-SF-ACC-03 | created-date sync filter: only records created in the window, for everyone; cleared, all back |
| TC-SF-ACC-04 | a burst of changes (`clock/advance`: creates, edits, deletes, undeletes, shares, owner transfers, moved deals, group changes, deactivations, freezes), then a full resync: parity again |

## Identity (`salesforce_sim_identity_test.py`, Neo4j only)

| Id | Guards |
|---|---|
| TC-SF-ID-01 | with an inactive placeholder User beside a person's login (same e-mail, same org), their per-record access lands on the login. Strict xfail: `_sync_permissions_edges` keys `email_to_user_id` by e-mail over every matching node and the last one wins |
| TC-SF-ID-02 | three connectors' first syncs started together leave one User node per new person. Non-strict xfail: whether their user syncs overlap depends on timing (on a busy PipesHub they queue) |
| TC-SF-ID-03 | two writers of one new person as a connector writes it (`batch_upsert_app_users`), the second looking before the first commits, leave one User node. Strict xfail: look up by e-mail, then create, with no uniqueness on (orgId, email) |

## Failures and indexing (`salesforce_sim_failure_test.py`)

| Id | Guards |
|---|---|
| TC-SF-FLT-01 | the API limit (403 `REQUEST_LIMIT_EXCEEDED`) fails the sync, removes nothing; the next sync catches up |
| TC-SF-FLT-02 | a person whose UserRecordAccess read fails (503) keeps their access; others' changes apply; the next clean sync applies theirs |
| TC-SF-IDX-01 | manual indexing: a new record is synced and readable, `AUTO_INDEX_OFF`, until indexed on demand |

## Not covered, and why

- Object-type sync filters: the connector offers none (dates and manual indexing only).
- Token expiry and refresh: the platform refreshes at `login.salesforce.com`, which the TLS front does not answer
  (DESIGN.md).
- Incremental sync on the generated org: its clock is simulated (it drifts ahead of PipesHub's), so changes there are
  checked with a full resync (TC-SF-ACC-04); incremental changes are covered on the wall-clock scenario org
  (TC-SF-004 to 012).
