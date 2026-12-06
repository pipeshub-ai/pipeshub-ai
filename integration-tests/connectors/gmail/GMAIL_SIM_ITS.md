# Gmail connectors against the Gmail simulator: person-by-person access (`gmail_sim`)

Extends the `gmail_workspace` and `gmail_individual` suites ([DESIGN.md](DESIGN.md)): same simulator, same compose
profile (`gmail-sim`) and settings (`connectors/gmail_sim.env`), no extra secrets. Those suites check the graph for
one or two users; these probe sixteen people and compare what each can list and open with the simulator's oracle.

```bash
cd integration-tests && set -a && . connectors/gmail_sim.env && set +a && pytest -m gmail_sim -v
```

## How a test decides

`gmail_sim_world.py`. Per person, the records the knowledge hub lists and the records that open must be exactly:
for every message copy in a mailbox they can sign in to, outside trash and spam, the message, each attachment, and
(Workspace only) each linked Drive file. A sample of everything else must be refused. LEAK, DENIED, MISSING,
STALE-RECORD, DUPLICATE and UNSETTLED fail the test.

**Why PipesHub shows more items for a person than Gmail has messages:** each attachment, and each linked Drive file,
is its own `FILE` record that inherits its message's grant. The surplus is exactly those records; no one sees mail of
a mailbox that is not theirs.

The org admin who creates a Workspace connector is not in the Workspace; the product links them to the account the
service account acts as, so they see the Workspace admin's mailbox.

## Cases

| Id | Guards | File |
| --- | --- | --- |
| TC-GMSIM-WS-ACC-001 | First sync, 16 people: mailbox owners, To/Cc/Bcc copies, mail to a partner's list, mail to oneself, unicode and 900-character subjects, a suspended and an archived person, an empty mailbox, a group member with no mail, two PipesHub users the Workspace does not know, the creator | `gmail_workspace/gmail_workspace_sim_test.py` |
| TC-GMSIM-WS-SYNC-001 | New mail, reply, trash, spam, permanent delete, archive; then restore from trash and spam; one incremental sync each | same |
| TC-GMSIM-WS-SYNC-002 | Suspended, archived, deleted and reinstated accounts | same |
| TC-GMSIM-WS-SYNC-003 | Full resync: same record ids, a back-dated message picked up | same |
| TC-GMSIM-WS-SYNC-004 | Someone given a PipesHub account after the first sync gets their mailbox | same |
| TC-GMSIM-WS-SYNC-005 | A Drive file linked by two messages survives one of them being deleted. **Known bug, strict xfail** | same |
| TC-GMSIM-WS-SYNC-006 | A full resync removes the record of a message deleted at the source. **Known bug, strict xfail** | same |
| TC-GMSIM-WS-FLT-001 | `received_date` after / before / between on a synced connector, per person (thread granularity), then cleared | same |
| TC-GMSIM-WS-FLT-002 | A connector created with the filter stores nothing outside it | same |
| TC-GMSIM-WS-IDX-001 | Manual indexing: `AUTO_INDEX_OFF` until one record is asked for by its owner | same |
| TC-GMSIM-WS-IDX-002 | Mails off, or attachments off: synced and visible, not indexed | same |
| TC-GMSIM-WS-EDGE-001 | One thread, user and history record per page | same |
| TC-GMSIM-WS-EDGE-002 | 429 on threads, 503 on listings, 500 from the token endpoint | same |
| TC-GMSIM-WS-EDGE-003 | One mailbox answers 503: nothing removed, others sync, the run does not succeed | same |
| TC-GMSIM-WS-EDGE-004 | 401 part-way (expired access token) | same |
| TC-GMSIM-WS-EDGE-005 | A renamed Workspace address | same |
| TC-GMSIM-IND-ACC-001 | Personal: only the connected account's person and the creator; 14 others nothing | `gmail_individual/gmail_individual_sim_test.py` |
| TC-GMSIM-IND-SYNC-001 | Personal full resync | same |
| TC-GMSIM-IND-FLT-001 | Personal `received_date`, narrowed and cleared | same |
| TC-GMSIM-IND-IDX-001 | Personal mails off / attachments off | same |

Incremental add/trash, history expiry, streaming, delegation and token revocation are in the older suites.

## Not covered

* Search results (indexing needs an LLM; record access runs the same permission check).
* Gmail mailbox delegates: the connector does not read them, so a delegate sees less than in Gmail.
* Google Calendar: there is no Calendar sync connector (`Calendar` is registered for agent tools only).
* Content updates and renames: Gmail messages are immutable.
