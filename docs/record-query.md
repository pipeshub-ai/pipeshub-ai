# Record query: exact filters, totals and links over records

Questions that filter, count, total or follow links across records ("how many
tickets did Ravi work on in March across Zendesk, Salesforce and INT", "which
accounts won a deal over $100,000") are answered by one permission-scoped
query engine, not by the model reading a page of search results. Search is
top-k and lossy by design, and models miscount lists of 20 or more items; the
engine sees every record the user may read and returns exact totals.

Read this before touching `app/modules/retrieval/record_fields.py`,
`app/modules/retrieval/record_query/`, `get_record_query_candidates` in the
graph providers, or the `find_records` agent tool.

## Layers

1. **Field registry** (`record_fields.py`): every field a query may filter,
   group or total on, with its kind, the record types that carry it, where the
   graph stores it, its allowed values and what a missing value means.
2. **Query model and engine** (`record_query/`): a typed `RecordQuery`, an
   engine that pages candidates from the provider, decides each one with the
   same access check every entity tool uses (`admitted_node_ids`), and
   aggregates over admitted rows only.
3. **Provider candidates** (`IGraphDBProvider.get_record_query_candidates`):
   one window of candidate records matching the query's conditions, in a
   stable order, with the fields the engine needs. Not an access decision.
4. **Agent tool** (`knowledgegraph__find_records`): with the record-query
   flag on, the one listing tool. It takes the conditions of the three it
   replaces (`find_records_by_entity`, `find_records_by_person`,
   `find_records_by_value`) and the query's aggregates; totals first, then
   the recall check's possible matches.

## Field registry

| Field | Kind | Records | Stored as |
| --- | --- | --- | --- |
| `source` | value | all | `Record.connectorName` |
| `record_type` | value | all | `Record.recordType` |
| `container` | id | all | `Record.recordGroupId` (descendants included), or a whole source (below) |
| `created` | date | all | `Record.sourceCreatedAtTimestamp` (ms) |
| `updated` | date | all | `Record.sourceLastModifiedTimestamp` (ms) |
| `status` | value (`Status`) | ticket | `Ticket.status`; not read on a pull request, whose state is `state_category` (GitLab stores its own words in its status) |
| `source_status` | text | ticket | `Ticket.sourceStatus` |
| `priority` | value (`Priority`) | ticket | `Ticket.priority` |
| `resolved` | date | ticket, pull request | `Ticket.resolvedAtTimestamp`; a pull request's `closedAtTimestamp`, else its `mergedAtTimestamp`, once it is done or cancelled (none while open; unknown when closed without either date) |
| `due` | date | ticket | `Ticket.dueDateTimestamp`; a ticket with none is unknown, never "no due date", unless its connector is in `CORE_FIELD_WRITERS["due"]` (`carried_fields.py`; Core fields a connector writes, below) |
| `amount` | number | deal | `Deal.amount` |
| `close_date` | date | deal | `Deal.closeDate` |
| `deal_outcome` | value: WON, LOST, OPEN | deal | derived from `Deal.isClosed`, `Deal.isWon` |
| `resolution_days` | number | ticket | derived: `resolved - created`, whole days |
| `state_category` | value: not_started, in_progress, open, done, cancelled | ticket, project | `Ticket.stateCategory` / `Project.stateCategory`; a ticket without one: `state_category_of(Ticket.status)` |
| `item_type` | value (source names) | ticket | `Ticket.type` |
| `labels`, `component`, `release`, `iteration` | list of values | ticket; `labels` also pull request | `Ticket.labels`, `.components`, `.fixVersions`, `.iterations`; a pull request's `labels`; a Confluence page's or blog post's `Webpage.labels` only for a connector in `PAGE_LABEL_CONNECTORS` (`carried_fields.py`, empty in this build, so a page's labels are never carried), where a page with none stored, with no `labelsReadAt`, or read longer ago than `PAGE_LABELS_FRESH_MS` (30 days, `app/models/page_labels.py`) is unknown: it neither matches nor is excluded and joins the not-known count, and an answer that names `labels` says `page labels as read on or after <day>`: the freshness bound (30 days back) when a `labels` condition lets the store drop pages, else the oldest read it took, plus `<N> pages: label list older than 30 days or never read` for the pages it left not known |
| `milestone` | value | ticket, pull request | `Ticket.milestone`, a pull request's `milestone`; unknown for a pull request whose connector stores none (`PULL_REQUEST_MILESTONE_CONNECTORS` in `carried_fields.py`: GitLab keeps no milestone on a merge request) |
| `points` | number | ticket | `Ticket.storyPoints` |
| `project_status` | text | project | `Project.status` |
| `health` | value (source names) | project | `Project.health` |
| `progress` | number, 0-1 | project | `Project.progress` |
| `start_date`, `target_date`, `completed` | date | project | `Project.startDateTimestamp`, `.targetDateTimestamp`, `.completedAtTimestamp` |
| `subject` | text, matched whole | mail, group mail | `Mail.subject`; an empty subject, or a connector's placeholder for none (`record_fields.NO_SUBJECT`: Outlook's `No Subject`, Gmail's `(No Subject)`), is no subject; the record index reads it through the same `field_value`, so it holds no term for such a mail. A record of a connector in `MAIL_FIELDS_NOT_ANSWERED` (both Gmail connectors) answers no mail field: `subject` is unknown for it, `missing` too, whatever it stores. Never one word of a subject: its describe line says so, and `text.phrases` reads only body text. Grouped by it, a mail whose row has no `mail` part is `unknown (subject not read)`, not `(no subject)` |
| `sender_address` | value, whole address | mail, group mail | `Mail.fromAddress`, in the one stored form of `app/utils/mail_address.py` (NFC, lower case, domain as its A-label); a question's value is put in the same form (`record_fields.mail_query_value`) and compared whole, so `Bob <BOB@Acme.com>` asks for `bob@acme.com`; a value that is no address is refused, never read as a domain |
| `sender_domain` | value, domain | mail, group mail | `Mail.fromDomain`; a subdomain is another domain (`notacme.com` and `eu.acme.com` are not `acme.com`); a leading `@` is dropped (`@acme.com` is `acme.com`), a whole address is refused |
| `recipient_address` | value, several | mail, group mail | `Mail.toAddresses` and `Mail.ccAddresses` together (To and Cc, never Bcc); unknown unless both lists are stored. A list at `MAIL_RECIPIENTS_STORED_MAX` (500) entries is read as cut: a mail it does not name an asked address in is unknown, not a miss |
| `recipient_domain` | value, several | mail, group mail | `Mail.recipientDomains` (the domains of To and Cc); the same cut rule |
| `has_attachment` | value `TRUE`, `FALSE` | mail, group mail | `Mail.hasAttachments`: a real attachment, inline pictures not; absent is unknown, so the field has three states |
| `thread` | value, an opaque key | mail, group mail | `<Mail.mailboxId>:<Mail.threadId>`, composed at read (`record_fields.thread_key`) and compared whole, case kept; unknown where either is absent, so two mailboxes' threads never share a key. The key is passed back as shown; an answer names a thread by its subject. A grouping by it counts each copy of a mail (two connectors on one mailbox hold two) |
| `extension` | value, lower case, no dot | file | `File.extension` (the file node); none for a folder; `unknown` stored is unknown |
| `size_bytes` | number, whole bytes | file | `Record.sizeInBytes`, else the file node's `sizeInBytes` (files written before the record held it); none for a folder (`File.isFile` false); unknown for a file with 0 or none stored |
| `mime_type` | value, lower case | file | `Record.mimeType`; `application/unknown` or none stored is unknown |
| `is_folder` | value: TRUE, FALSE | file | `File.isFile` (the file node), inverted: TRUE for a folder, FALSE for a file; unknown for a file record whose file node is absent or holds no boolean; `lazy` (listed by `describe=["FILE"]`) |
| `channel_type` | value: PUBLIC, PRIVATE, DM, GROUP_DM | chat message | `RecordGroup.channelType` of the record's root group (`Record.rootRecordGroupId`, its channel); absent is unknown |
| `shared_channel` | value: EXTERNAL, ORG, NONE | chat message | `RecordGroup.channelSharing` of the record's root group; absent is unknown, never NONE |
| `in_thread` | value: TRUE, FALSE | chat message | `Message.inThread`, written on each save that read the messages (a thread's records, and a channel message or run of them that are all thread replies, are TRUE); absent is unknown, so a record saved before the field existed reads not known until it is read again. `isReply` is not read: older records hold it false without having read it. There is no `has_replies`: the channel record that holds a thread's parent is not saved again when the first reply comes, so its stored `hasReplies` can stay false |
| `has_file`, `has_link`, `edited` | value: TRUE, FALSE | chat message | `Message.hasAttachments`, `.hasLinks`, `.hasEdits`: any message the record holds carries a shared file (a legacy message attachment is not a file), links a web address (`<https://...>` in Slack's text or mrkdwn, a rich_text link element in its blocks, or a legacy attachment's title link, text, pretext, field values or its own blocks; mentions, channels and mail addresses do not count), or was edited (`slack/common/message_flags.py`). Written true or false on every save, never null; a record saved before they existed holds none and is unknown, except that one with a live file stored as its `ATTACHMENT` has an attachment. Only a chat record's row reads that file (`attachedFile`), so a mail never matches `has_file`. The stored `isEdited` is not offered. A save that only adds them leaves the revision, so it publishes no indexing event |
| `writer_kind` | value: HUMAN, APP, MIXED | chat message | `Message.writerKind`: whether people, apps or both posted the record's messages (`slack/common/writers.py`, one definition for the authors, the bot-message filter and this field). Leave app noise out with `in [HUMAN, MIXED]`. Absent is unknown; a record of only system messages has none |
| `posting_app` | value, list | chat message | `Message.appIds` (key: the app id, else the bot id) and `Message.appNames` (the app's name, never the per-message `username`). A grouping is by key, its group value `app:<key>`, labelled with the name on its newest admitted record; the cap on groups counts keys, so a rename splits no group. `describe` shows the same `app:<key>` values, each with its newest name, so every value it shows selects the records it counted. A value in the `app:<key>` form matches that one app across a rename and never a name; any other value matches a stored name, case aside, and never a key (an app may be named like another's key). A save that read the messages writes all three properties, `null` where it cannot tell, so an earlier save's list never outlives it. `[]` for a record people wrote (a miss); absent or null (unknown) for older records, a record with more than 20 apps, or an app message that names no app. No list of apps exists beside the records, so an app is seen only through records the asker can read. When a sync ran with app messages left out, the connector holds `appMessagesSkipped` and an answer on either field over it is not exact |
| `person` | person in a role | all | `ENTITYRELATIONS` edge `edgeType`; `{"role": r, "missing": true}` is "nobody holds r". An edge of r decides it on any record: the condition is false. With no edge of r it is true only where the connector's role carriers say it writes r for the record type and the connector does not write r on some of its records only (`PARTIAL_ROLE_WRITERS`) or, for the assignee, where the source tells of every one (`STATED_ASSIGNEES`) and the record's own node names nobody; an assignee the node names decides it like an edge; else unknown |
| `organization` | organisation | all | `ENTITYRELATIONS` `FOR_ACCOUNT` / `MENTIONS` |
| `linked_to` | record | all | `RECORD_LINK` edge, any `relationshipType` (only records the user can read); a `relation` matches the link in either direction, and the answer says so in a fixed line |

**Other names.** `record_type` `TICKET` is described to the model as an
issue, ticket, task or story from a tracker or help desk; `issue` is read as
`TICKET` (`RECORD_TYPE_ALIASES`), `story` is not: it is an `item_type`.
Field names have aliases too (`FIELD_ALIASES`: a source's own name for a
field, such as `sprint`, `fix_version`). A domain pack may
add aliases of its own (`docs/domain-packs.md`); the core's names are read
first and always win. A value field with fixed values echoes them as
declared ("Not started" is `not_started`). A word many trackers use for such
a value is read as the one the connectors store for it (`VALUE_ALIASES`:
"Urgent" is `HIGHEST`); any other word is refused with the values and, where
the source's own words have a field (`own_words_in`: `source_status` for
`status` and `state_category`, `project_status` for the `state_category` of a
project, release or iteration), with that field.

**Normalised fields and source fields.** `points` is the normalised
estimate, one number per item: a source's story points, estimate or weight,
and where a source has several estimate fields, the first one filled. Since
it can combine source fields, no alias lands a source's own field name on it
(`story_points` is not another name of `points`): `describe` looks that
name up in the attribute catalog, where the source's own field keeps its
exact name.

**People and record attributes.** A `person` attribute stores the source's
accounts (`u:<source id>`, the id the connector gives `SourcePerson` and its
user sync) or addresses (`e:<address>`); a `reference` attribute stores the
records it points at (`x:<external record id>`, a record of the key's own
connector). Only `app/modules/attributes/source_refs.py` builds or reads those
forms (a guard test holds it); they are not the permission scope tokens and
are never compared with them. A value in no form is unknown, never a value.
`in` on a person key takes what a person condition takes (`me`, an email, a
full name, ids from `search_entities`), resolved by the tool after the key is
bound, so a key the asker may not see fails closed before anyone is looked up;
`in` on a reference key takes record ids. The words of one `in` are alternatives:
a required condition is refused only when none of them names anyone. A name or
email that resolves to nobody the asker may see answers with one fixed sentence
(`NOT_RESOLVED_MSG`), the same whether or not such a person exists, required or
inside `any_of` or `not`: names resolve only for people linked by a role to a
readable record, and the sentence offers a grouping by the key instead. Before the scan
(`record_query/attribute_refs.py`) a person becomes their accounts on the
key's connector (`get_connector_accounts`: a member's `userAppRelation`, an
outsider's source key) and addresses, and `me` the accounts of every node of the
asker and their address, as a person condition's `me`; a record becomes its external id only when the asker can read it and it
is of the key's connector (`get_records_by_record_ids`). A record holding an
account no person is known for is unknown for every person asked about, not a
miss, unless the connector lists the accounts it could not name
(`UNRESOLVED_ACCOUNTS`, empty here); so is a bot's account, stored as given.
The prune holds the resolved values, or only the key when every other value is
unknown. A grouping or a summary counts who or what a value names, read over the
matches before either is bounded (`identities`: every account, address and node of one person
is one group, every unnamed value one more; a read of people that reaches its
node limit is read again in halves, and one person, the asker for `me` or the ids an
`in` gives that reach it refuse the query; past `MAX_IDENTITY_VALUES` distinct values
the count says it is not exact), so a person's rank never depends on how
their records split across accounts. After the scan only the values an answer
shows are named, the rows beside the page (a text ranking, possible matches)
included (`name_views`; the judge reads possible matches named, and a failure to
name them leaves the exact answer with the recall check marked as not run): a person by `labels_for`, a readable record by its title
(`get_records_by_connector_external_ids`), anything else by one fixed label, each
marked `attributes.Named` so a title is never read as a stored form. A stored id
is never shown. Resolving before the scan stops at the query's deadline; naming
after it gets the rest of the deadline or `NAMING_FLOOR_SECONDS`, and a count it
cannot name in time fails. A mode that offers no people (taxonomy) refuses a
person key in a condition, a grouping or `describe`, and a `describe` by name
finds no person attribute (`held_by_name`), judged by the stored definition's
type, not the cached one. A `describe` summary says when its people may be
counted apart. A question that matched nothing never reads a person or record
key's values for its retry hint. Resolving the words of `in` runs within the
question's deadline. That refusal, and any other
reply before the scan about a bound key (a name of nobody or of several people,
a record asked by name), is given only once a readable record holds every key;
until then the answer is the holder check's, as for a key that does not exist.

**Mail fields.** The six fields above and `subject` are `lazy`: the tool's base text leaves them out and points to `describe=["MAIL"]`, which lists the fields only that record type has, from the registry (no data, so no access check), with the recipes: mail involving an address is an `any_of` of `sender_address` and `recipient_address` (no `participant` field); a company name is not a domain. Every one of them is unknown for a record of a connector in `MAIL_FIELDS_NOT_ANSWERED` (both Gmail connectors), and for a mail whose row has no `mail` part. The connectors in `mail_fields.MAIL_FIELD_WRITERS` store the fields: both Outlook connectors (team and personal), from what the mail delta read already selects (`outlook_folders.mail_core_fields`). A value Graph did not return is left out, so it reads as unknown. The personal connector does not read the mailbox's Graph object id, so its mail has no `thread` key. A Microsoft 365 group post stores only its thread, not its sender, recipients or attachment flag. An Outlook mail stored before its connector wrote the fields holds none of them and is unknown for each until a sync writes it again (a new or changed mail, or any mail on a full sync), never a miss. Gmail is not a writer. For the six, absent is unknown, never "none", and `missing` is unknown too; an empty stored text (a `threadId` the source gave none for) is not stored, in the evaluator and in every store's prune alike. One reader, `record_fields.recipients_may_be_missing`, says whether a mail's stored recipients may lack one it has: a recipient list (`toAddresses`, `ccAddresses`, `recipientDomains`) is absent or at the writers' cut (`MAIL_RECIPIENTS_STORED_MAX`), or the mail's `recipientsPartial` mark (To or Cc named an entry that is not an address) is not false. The mail schema stores the mark (generation 2 of the `mails` rule) and a writer of the lists writes it beside them, so `RECIPIENTS_PARTIAL_STORED` is on: every store's row holds it in the `mail` part, and a mark absent beside stored lists reads as partial. On such a mail a `recipient_address` or `recipient_domain` hit is a hit and no hit is unknown, never a miss; every store's prune keeps it (all three lists stored, none at the cut, and the mark false, before a mail is dropped); and a grouping by either field says more groups may exist only when a row in hand is such a mail. `subject` keeps its own rule (its row above): on a mail of a connector that answers mail fields, an empty subject is no subject, so `missing: true` matches it and a subject value does not. With members' emails hidden (`HIDE_EMAIL`), a grouping or describe of `sender_address` or `recipient_address` is refused (it would list every address among the matches); a typed address still filters. Bcc is in no field, pushdown key or index term: a mail is read only by its mailbox's audience, and only the sender's copy holds Bcc. `content_state` reads a mail's `Mail.isDraft` where the record stores no state: `draft`, else `current`, so a draft is `content_state: draft` (no `draft` field); unknown where the flag is not stored or the connector answers no mail field, for a value, for `missing: true` and `missing: false` and in a grouping alike.

**A file's own facts.** `extension`, `size_bytes`, `mime_type` and `is_folder` are what
every file connector already stores for a `FILE` record, so they need no
source call and no connector change. They are read for `FILE` records only
(`FILE_TYPES`): the record node holds `mimeType` and `sizeInBytes` for other
types too (a mail's `text/html`), where the fields do not apply. A question
whose top-level condition, grouping or aggregate names one of them, and that
names no record type anywhere (an `any_of` branch counts), scans `FILE` records only (`FILE_FIELDS`, pushed as
`record_types`), so mail does not use up the scan cap.

- **Names.** The unit is in `size_bytes` because the tool description lists
  field names only; its description asks the model to convert the user's unit
  (1 MB = 1,000,000 bytes unless they say MiB). Other names, kept for ever:
  `size` and `file_size` (`size_bytes`), `file_extension` (`extension`),
  `media_type` and `content_type` (`mime_type`). `file_type` is not one: it
  could mean an extension, a kind of document or a media type.
- **Value forms.** `extension` is read lower case with one leading dot removed
  and `mime_type` lower case, so a group never splits `pdf`, `PDF` and `.pdf`.
- **Folders.** A folder is a `FILE` record whose file node says
  `isFile: false`; it has a media type, but no extension and no size, so it is
  counted in `lacking` and matches `{"field": "size_bytes", "missing": true}`.
  `record_type` has no folder value, so `is_folder` is what tells the two apart:
  `TRUE` for a folder, `FALSE` for a file. "How many files are in folder X" is
  `inside` X with `{"field": "is_folder", "in": ["FALSE"]}`, which leaves the
  subfolders out and keeps a file stored with a size of 0 (`size_bytes`
  `missing: false` would drop it). A `FILE` record whose file node is not in its
  row, or holds no boolean, is unknown for `is_folder`, never `FALSE`; a record
  outside `FILE` does not carry it. It is `lazy`: the tool's base text names it
  only in the pointer to `describe=["FILE"]`, with the recipe for a count or
  list of files. No stored value changed: every store's row already read
  `isFile` for `size_bytes` and `extension`.
- **Not known.** A file is never without a size or a media type at its source,
  so one stored with none is unknown (`RecordField.missing_is_unknown`), never a
  miss. A stored size of 0 is unknown too: many writers store 0 when the source
  gave no size (Google Drive, Notion, SharePoint, Outlook attachments), so it
  says nothing of an empty file. The placeholders `application/unknown` and an
  extension of `unknown` read the same (`RecordField.unknown_values`). On these
  fields `missing` is unknown either way for such a file, and a record outside
  `FILE` neither lacks nor carries them. An aggregate leaves such files out and
  counts them apart (`value_unknown`): "whose size_bytes is not known".
- **Not fields.** Who owns a file, last changed it and was given it directly
  are the `owner`, `editor` and `shared_with` roles. `shared` is no field and
  no query reads `Record.isShared`: each connector means something else by it
  (a shared link, a facet, a file shared with the user), so a total over it
  would be wrong; asked as a field it is refused with the `shared_with` form. A
  folder path is not a field: connectors store different paths (some with the
  file name, some lower-cased, some none), and `inside` already answers "in
  this folder and below".

**A role is not a field.** `{"field": "assignee"}` (or any other role in
`ROLE_EDGES`) is refused with the form that asks for it:
`{"person": {"name": ..., "role": "assignee"}}` in a condition,
`{"person_role": "assignee"}` in a `group_by`.

**Releases and iterations.** `RELEASE` (a Jira version, a GitHub or
GitLab milestone) and `ITERATION` (a Jira sprint, a GitLab iteration, a
Linear cycle) records are stored as projects are and carry the project
fields above. They are structured records: the record query and the graph
reach them, and they are never parsed, classified or embedded. A ticket's
`iterations` holds its timeboxes' names; `iterationIds` holds the external
record ids of their `ITERATION` records in the same order (Jira:
`jira-sprint-<project id>-<sprint id>`), so two sprints of one name in a
project stay two. A connector that does not record them leaves it empty.

**Internal fields.** `record_fields.INTERNAL_FIELDS` holds fields only an
added condition's resolution names: `iteration_id`, over `iterationIds`, a
list field pushed and compared as `iteration` is. They are never offered to
the model: the find_records description, `describe`, the "unknown field"
message, the record index and domain-pack aliases list `FIELDS` only, and
only the exact name reaches an internal field.

**Adding a field, a record type or a store fragment.** Each has one place
to be registered; the engine gains no branch for one field, one record type
or one connector.

- A field is a `RecordField` in `record_fields.FIELDS`. Its `store` and
  `property` say which node holds it; `row_key` names the key the record
  query row carries it under when the providers rename the property (the
  row's `createdAt` is `Record.sourceCreatedAtTimestamp`). The evaluator
  (`evaluate.field_value`, through `stored_value`) and the agent's row view
  (`engine.row_view`) read a field only through the registry, and a unit test
  checks that each provider's row builds the key the registry names. Only a
  derived field (`deal_outcome`, `resolution_days`) or one whose stored text
  needs reading (`close_date`, `state_category`) has its own branch in
  `field_value`.
- A record type is a `RecordTypeSpec` in `record_types.RECORD_TYPES`: its
  family (work or content) and the typed node it is stored with. Every set
  of record types the fields and conditions use (`TICKET_TYPES`,
  `PROJECT_TYPES`, `WORK_ITEM_TYPES`, `CONTENT_TYPES`, ...) is derived from
  that table; a hand-written list of record types under `record_query/` or
  in `record_fields.py` fails a unit test.
- A store fragment (the text of one rule in Cypher, AQL or SQL) is a method
  of the `RecordQueryFragments` protocol in
  `app/services/graph_db/common/record_query_fragments.py`, built by each
  dialect's builder, and named in its `KINDS` as one of two kinds. A key
  fragment (`live_record`) takes only the alias and narrows a scan, so a
  query built from key fragments returns record ids and sort keys, never a
  record's property. A fact fragment (`admitted_records`) reads record
  facts and takes `admitted: AdmittedIds`, keyword only, required, never
  defaulted: the access check's proof for exactly the ids it binds, so no
  fact is read for a record the check has not admitted; a unit test holds
  every method to its kind. No fragment restates who may read what. A
  fragment writes only a plain identifier (an alias, a parameter name) into
  its statement and binds every id as a parameter. A store difference is a per-dialect constant there, never a store-name
  branch in shared code. Existing inline fragments move there when a change
  touches them.
- No connector name appears in code under `record_query/` (a unit test reads
  its string literals): a difference between sources is declared by the
  connector or registered, never branched on by name.

**List fields** (`labels`, `component`, `release`, `iteration`): `in`
matches when any stored value is wanted, case-insensitively; a ticket
carrying none is a miss, one stored before the property existed is unknown.
`group_by` counts a record under each of its values (the result says so)
and lists `(no <field>)`, `(no <field> kept)` and `unknown (<field> not stored)`
apart (the last says `not stored or not read` when that is so of a record in it).
Their keys are `WITHOUT_VALUE`, `NOT_KEPT` and `VALUE_UNKNOWN` in `evaluate.py`,
which no stored value has, also after a `strip()` (a ticket may be labelled
"none"). They begin with a control character: a writer that refuses or drops
those (XML, a spreadsheet) must map them first. A group's key is its value except
for one that begins with that character, so a filter by a group takes the
`label`. Other keys have no such mark: `no_value`, `other`,
`no_state_category:<status>`, and all of `described`.

**Pull requests.** `labels`, `milestone` and `resolved` read a pull request as
they read a ticket, so a condition on one of them that names no record type counts
pull requests too (before, a pull request was unknown for `labels` and a miss for
the other two). `status`, `priority`, `item_type`, `due`, `points` and
`resolution_days` stay ticket fields: a pull request's state is `state_category`.
The record index document holds none of the three for a pull request, from the
projection or the backfill (documents projected before held none, and an
index-served filter would read that as no value), so they are answered from the
graph.

A pull request without a value it may hold is unknown, never empty: a milestone
on a connector that stores none (GitLab merge requests), labels on a node written
before they were stored, and a resolved date on a closed pull request with neither
date, or on one whose state category is not known; and all three on a pull request
whose node is not written yet. A `missing` condition on these
is unknown too, a grouping puts them under `unknown (<field> not stored)`, not
under `(no <field>)`, and a `min`, `max` or `avg` of `resolved` counts them as not
known. An open pull request has no resolved date.

**Core fields a connector writes.** `CORE_FIELD_WRITERS` in `carried_fields.py`
maps a core field to the connectors that store it for every record of the
field's types, so that a record of theirs holding none has none. A record of
the field's types that holds no value and whose `connectorName` is not in the
field's set may have one at its source: it is unknown for a value, a range,
`missing: true` and `missing: false` alike, and a grouping by the field puts it
under `unknown (<field> not stored)`, not under `(no <field>)`, so a total over a
scope that holds such a connector tells those records as not counted. A stored
value always decides, whatever the connector. A record of a listed connector,
and every field the table does not name, is judged by the field alone. No
store prunes on such a field or on a core field's `missing` before the
evaluator (`Pushdown` has no key for either), so every store returns these
records. The first entry is `due`: Jira (Cloud and Data Center, team and
personal, and `JIRA PERSONAL`, the name Jira Cloud personal tickets synced
before its rename still carry), GitLab (team and personal) and Linear store the source's due date on
every ticket they write. Zendesk is not in it: its tickets stored before it
wrote due dates are not known to be written again, so a Zendesk ticket with no
due date is unknown until a pass that read every stored ticket says otherwise.
Salesforce is not in it: it stores none on a case. Nor is the custom source:
a pushed item's fields are what its pusher sent, and one left out says
nothing. A test keeps every connector whose code passes a due date to a record
either in the set or in a named not-yet set. A connector joins a set in
its own change, once every record it stored before is known to hold the field.
The record query names no connector; it reads the table.

A record with both a ticket and a pull request node reads the ticket's values, and
the candidate scan prunes on the ticket's labels too: a pull request's labels are
read only where the record has no ticket.

**Fields we do not keep for a type.** For these four fields and the state category,
`carried_fields.py` says of every record type whether its records can hold a
value; conditions and groupings both read it. It goes by what the connectors
store, not by what the source has: a page may have labels there that we do not
keep. It is apart from `record_types.py`, which also steers walks and
parents. A new record type needs an entry in it.

| Its records | Types | A condition on the field | A grouping by it |
| --- | --- | --- | --- |
| carry it | tickets, cases and tasks: all five; projects, releases and iterations: the state category; pull requests: the state category and labels | judged by the value; unknown when none is stored | under the value, `(no <field>)` for an empty list, else `unknown` or `no state category` |
| never carry it (we do not keep it for the type) | files, pages, messages, projects for labels, and so on | outside it, **with or without a negation**, counted in `never_carried` | `(no <field> kept)` |
| may hold one that is not read | the labels of mails; the state of deals (their closed and won flags) and comments (their resolution); any field of a record without a known type | unknown | `unknown (<field> not stored or not read)` |

A record that holds a ticket carries all five, whatever its type, one that
holds a project its state category, and one that holds a pull request its state
category and labels. In `any_of` and `all_of` a
record that never carries the field is an unknown with a mark, so another
condition can still match it, and "not labelled x" does not take in files. When
one condition that must hold (a top-level one, or one in a top-level `all_of`)
is unknown for that reason alone, the record is settled as a miss, whatever is
not known of the others (`settle`): a file is never a "maybe" for "labelled x
and about Acme". Below a `not` or an `any_of` it is not settled, and stays
unknown for the other reasons only.

**State categories.** A ticket stored before state categories were has no
`stateCategory`; the evaluator reads it from the stored status with the
same `state_category_of` a write uses, so no migration is needed. A
project's status names no state category. A record whose status maps to no
state category is never guessed into one: a `state_category` filter counts
it unknown and the result names it by raw status ("No state category: 7
records with status 'Ready for triage'"), a grouping by `state_category`
lists it as `no state category: status '...'`, and `describe` does both. The
grouping lists a match of a type we keep none for (a file) under
`(no state_category kept)`, one whose type node is not written yet under
`unknown (state_category not stored)`, and with a deal or a comment among them that
line says `not stored or not read`. A row
shows `state_category`, with the source's status when it says something else
("done (Jira: Won't do)", the app named as in the user's apps, else its
connector).

**"Open" is not the state `open`.** People call every item that is not done
open; the state `open` holds only the items whose source does not say whether
work has started, so a tracker that says it stores none. The tool's
description names the three states that belong together (`not_started`,
`in_progress`, `open`). When a question names `open` alone, or two of the
three, one line after the total says how many records its other conditions
match in the states left out (`policy.OPEN_LEFT_OUT`): a second count by the
engine, through the same access check, on the first page of such a question
only. It holds archived records when the question's own count does. One that
names `not_started` or `in_progress` alone means just that.

**"Issues" are not the type `ISSUE`.** People call every ticket of a tracker
an issue; the stored type `ISSUE` holds only the tickets whose source gives them
no other type, so a Linear sub-issue, bug or feature is not among them. When a
question names `ISSUE`, alone or with `SUB_ISSUE`, one line after the total says
how many more tickets its other conditions match, by type, and to ask for issues
by `record_type` `TICKET` without `item_type` (`policy.ISSUES_LEFT_OUT`). They
are counted as the states left out are; a count that stops early is not said, and
one that is not exact says why, and how many tickets could not be judged. A
question that names another type too means just those.

A top-level `state_category` or list-field `in` is pushed into the scan as a
prune of known misses (`state_categories`, `lists`): a record whose type
node stores a value outside the wanted ones is dropped (one with an empty list
too, so `lacking` does not count it); one with nothing stored, or no type node,
stays, and the evaluator reads its state category
from its status or counts it unknown. So "open records" fills the scan cap
with candidates, not done tickets, and its total stays exact. The wanted
values go down in the evaluator's canonical form (`attributes/canonical.py`:
NFC, trimmed, upper case); a store compares a stored list value trimmed and
upper case, and keeps a record with a stored value outside printable ASCII,
whose canonical form it cannot compute (NFC, Unicode case mapping), so a
padded or decomposed label is never pruned while the evaluator counts it.
A negated condition, or one inside `any_of`, pushes nothing; the one exception is
an `any_of` whose every branch needs an attribute key, pushed as
`any_attributes` (the claim maps hold one of the keys, or were never read).

A top-level `in` on a mail field a store can compare whole (`sender_address`,
`sender_domain`, `recipient_address`, `recipient_domain`, `has_attachment`,
`thread`) is pushed as `mail`: a mail is dropped only when its Mail node stores
every property the condition reads, none of them holds an asked value (in the
stored form, compared exactly), no list among them is at the cut, and its
connector answers mail fields; every other record stays. `thread` goes down as
its two halves, each a superset of the keys asked, and each drops a mail only where the other half is stored too (`held`): a mail with either half blank composes no thread, so it is unknown, not a miss. An `any_of` whose every
branch is one of these (mail involving an address) goes down as their union,
`any_mail`: dropped only when a known miss on every branch. `subject` stays in
the evaluator (case-folded, with the connectors' placeholders). A question that
names a mail field at the top level, in its grouping or aggregate, or in an
`any_of` of mail fields alone, and names no record type, scans mail records only
(`record_types`), as file fields do.
The prune is a
per-candidate check on the type node of records the indexed conditions
already selected, so no index on `stateCategory` is added: the scan is
driven from `Record`, never seeded from `Ticket`.

Each role is one stored edge type, and `record_fields.ROLE_EDGES` is the only
list of them: assignee `ASSIGNED_TO`; reporter `REPORTED_BY`; creator
`CREATED_BY`; author `AUTHORED_BY`; owner `OWNED_BY`; reviewer `REVIEWED_BY`;
editor `LAST_MODIFIED_BY`; shared_with `SHARED_WITH`; recipient
`ADDRESSED_TO`; lead `LEAD_BY`; mentioned `MENTIONED_IN`; involved
`INVOLVED_IN` (also asked as participant); commenter `COMMENTED_BY` (also
asked as commented; see "Commenters" below). A Slack chat record (record type `MESSAGE`
from either Slack connector, a run of messages) names every writer in it as author, so author holds one person
everywhere but there (`record_people.holds_one_person`, `MULTI_AUTHOR_SOURCES`); another source's message, such as a
custom source's, names one author, and no author edge on it is no author. A writer gets an edge only when they
resolve to a person here: an app or bot, a user of another PipesHub organization, a writer past the
per-record person limits, or one whose person node could not be written gets none, so on a Slack chat record no author edge is
unknown, never "no author" (`record_fields.writers_may_lack_edges`). A total counts records, and a
group by author counts a record under each of its linked writers.
**The author mark.** `authorsPartial` (a boolean on the record, never null, record schema generation 29) is the author
row of `PARTIAL_MARK_OF`, beside `commentersPartial` (see "Commenters"). It is true while a chat record of a connector
that links its writers (`chat_authors.CHAT_AUTHOR_WRITERS`) may have a human writer of this org with no author edge:
shown with neither an id nor an email, past the per-record limits, a person node that could not be written, an edge the
store refused. An app and another org's member never set it. `link_record_people` is its one writer: true when such a
record is created without its authors; on a write that reads them, true before the edges are replaced, then whether a
human writer got no edge, from the edges the store wrote (a person removed after the look-up is saved without its edge,
and `replace_record_entity_relations` returns it); a write with `authors=None` leaves it as stored. Absent (a record stored before it) reads as
true. No store indexes the mark: an index of true marks could not find an absent one, so the probe below reads it as
a filter on a scan the question already bounds. Slack's `message_authors` drops
only messages with no `user`, which Slack sends for app posts (`bot_message`, with a `bot_id`), so no human writer is
lost before the writer.
A grouping by author, or by person in no role, reads each chat row's own mark
(`evaluate.may_be_in_another_group`): true or absent, the record may be in another author's group
(`other_groups_at_least`); false, it is in exactly its authors' groups, none for an app-only burst. A false mark never
decides "no author" for a condition: `_role_held` still reads no edge on a chat record as unknown.
Chat records stored before their connector named every writer as author hold
their writers only as involved. `backfill_chat_authors` copies those members to
author, page by page and with no call to the source, on every chat record that has
no author edge yet and whose mark is not false (a record the writer settled, an app's burst among them, keeps the edges
it wrote), and stamps the connector `CHAT_AUTHORS_COPIED_VERSION` (`chatAuthorsVersion`) with its last
page. A claim on a connector stamped with either version pages nothing (`CHAT_AUTHORS_COPIED_VERSIONS`), so a process
that read the stamp before another settled it never lowers it. The Slack connectors start it beside each sync. The runner then asks the store whether a chat record of the
connector has no mark (`chat_records_unmarked`, stopping at the first) and only when none is left stamps
`CHAT_AUTHORS_VERSION`: the pass copies edges, not the source's writers, so it cannot settle an old record's mark; a sync
that rewrites the record does. Until that stamp is there, an author question over the connector, in the author role or
with a person named in no role, says the line. After it, a question with an author condition says it only when a chat
record in the question's scope that the asker can open may lack an edge: the commenters' probe (`engine.marked_readable`,
the question's own scan with its people dropped, chat records, `authorsPartial` not false, so an unmarked record written
after the stamp still counts, stopped at the first readable record). A failed probe says the line. The line is "at least"
(`policy.CHAT_AUTHORS_NOT_ALL_READ`) while every author condition can only match more once an edge is added, and
"not exact" (`CHAT_AUTHORS_NOT_ALL_READ_NO_BOUND`) for one such an edge can make false: "nobody wrote it", or any
author condition under `not`, which is no lower bound; a count of it that also stops early is never shown as "at least"
either (`policy.NO_LOWER_BOUND`). The stamps are read in a share of the question's deadline, and one not read in time
is read as not stamped. A source or record type every record must have leaves out a chat connector it excludes. No role means any of them. A
question that means either of two roles ("who wrote it": creator or author)
says so with `any_of`. `find_records_by_person` takes the same roles, in the
same order. `MENTIONED_IN` and
`INVOLVED_IN` are mostly stored person -> record (`EDGES_FROM_PERSON`), every
other role record -> person, but a connector may write one the other way
round. So every person path matches a role's edge type in either direction,
with the far end required to be a person node (`users` or `person`), which
keeps a record group's `MENTIONED_IN` out: record query, and the person
listings (`person_query_ref` puts every asked type in both the record ->
person `outTypes` and the person -> record `inTypes` of each provider's
person branch), so the two never disagree on one edge.

A chat record's channel fields are read from its channel, the record group named by its `rootRecordGroupId`. Both
Slack connectors decide them with one function each (`slack/common/channel_fields.py`) from the conversation object:
the kind by `is_im`, then `is_mpim`, then `is_private` (PRIVATE when true), PUBLIC when `is_private` is false or
`is_channel` is true, and left out (unknown) otherwise; the sharing as EXTERNAL when `is_ext_shared`,
ORG when `is_org_shared`, NONE when `is_shared` is false, and left out otherwise. A channel group stored before they
were read holds neither, so its records are unknown for both, and a save of the group that did not read them leaves
them as they were (every store merges a group update). Only a chat record carries them: an attachment's root group is
its channel too, and it reads neither. A top-level condition, grouping or aggregate on either field scans chat
messages only, unless the question names a record type anywhere; a condition nested in `not`, `any_of` or `all_of`
does not narrow the scan (`pushdown._fields_that_narrow`).

**A person is an email.** A human can be several graph nodes: one `users`
node per account and, for someone outside the org, a `person` node that
`record_people` writes. Nodes sharing an email (case-insensitive) are one
person; a node without one is a person on its own
(`app/modules/retrieval/person_identity.py`, provider
`get_person_nodes`). A node without an email is keyed by its source's user
id, per connector, except where the source's ids are global across its
products (an identity namespace, `connectors/core/interfaces/connector/identity.py`;
only Atlassian Cloud today): there Jira and Confluence key an account alike,
so it is one node, and the people merge job (`people_merge_job.py`, after
every sync of such a connector) folds the nodes written under the older
per-connector keys into it: it takes a folded node off its key, moves its
edges in bounded batches, and deletes it only after a grace period, once it
has no edge left. A node with an email is never folded. Never by name. The engine expands every person condition's ids to all
nodes of those people before pushdown, inside the user's org only (an id of
another org stays as given and matches nothing); the id `me` is the user
asking. `group_by` person groups by person, keyed by one of their ids and
labelled by the person label rule below. `search_entities` returns one hit per person with
`entityIds` listing the nodes it found, and `find_records_by_entity` on a
person lists every node's records. Outsiders are people the same way
members are: the entity index rebuild projects `person` nodes (org pass
version 4), indexing writes their points from `get_record_people`, and every
person path in both providers (membership, listing, the access-checked walk,
record query) reads `users` and `person` alike, each node gated to the org.
Like a member, an outsider is found only through a record the user can open.

**Person labels.** `person_identity.label_for(person, viewer)` is the only
place a person becomes text: `Person.label`, `group_by` person groups
(`evaluate.groups`), `find_records_by_person` (`people._label`) and the
`people` argument's replies (`people_args`) all call it. A member is their
name, with their email only while the install shows emails (`HIDE_EMAIL` is
not exactly `true`, read by `app/utils/hide_email.py` as Node reads it). A
non-member is their name and "not a member", never an email, whatever their
node holds: a Person node merges identities from several sources and does not
record which record supplied its email, so no access rule could allow it. An
email is shown only as a field of an admitted record, under that record's
field visibility. When two shown people have the same label,
`labels_for` adds the apps their shown records come from (the admitted rows
only, named by `context.app_names`); when they are still equal, their id,
which the person condition takes back as `person.ids`. Never an email, never
a count of records the user cannot see. With emails hidden a member's email
is no match key either (`find_users(match_email=False)`, and the `people`
argument's name rules): `me` still resolves, and an email typed for a
non-member is still looked up (the reply names them only through readable
records and prints no address). `find_members` lists members from the member
list and writes its own lines (`ops/members.py`) under the same switch: with
emails hidden it matches and prints names only
(`get_organization_users(match_email=False)`).

A person who is not a member and has no name is not listed in entity search or in
people filters. No name means a node with no name, or with a name that carries an
e-mail address: it gets no entity point (a point stored before is left out when
read), is not shown as a result's author or last modifier, and the assistant's
people lookups label it "unnamed (not a member)".

**A link to a record the user cannot read is a link to none.** The engine runs the
access check on every `linked_to` id before pushdown and keeps only the readable
ones, so the scan is never seeded from one it must not name: the answer is the
one for an id that exists nowhere, and the records linking to it cannot tell it
exists.

**No value is a miss; not written yet is unknown.** A field the sync writes
(a ticket's priority or status, a deal's amount, and a ticket's due date where
its connector is in `CORE_FIELD_WRITERS["due"]`) that holds no value means
the record has none: a miss for any value or range, counted in `lacking` and
named ("N lack due"), and a match for `missing` and under `not`. So a Jira
ticket with no due date is never a possible match for "past due", and a
negated condition that admits it says so ("3 with no due"), counted in
`included_without_value`. A record is unknown for the field only while its
value cannot be known yet: its connector is not known to store the field
(Core fields a connector writes, above; a Zendesk ticket with no due date is
a possible match for "past due"), its type node (ticket, deal, project,
mail) is not in the row, a derived field's input node is not written
(`resolution_days` reads the ticket, `deal_outcome` the deal;
`DERIVED_INPUT_NODE`), a list field was stored before the property existed,
or the state category (said apart by raw status), or its type may hold one
that is not read (above). Unknown is counted as `unknown`, said on its own
line apart from `lacking`, and is never "no". A record of a type that never
carries a list field or a state category is neither: it is in `never_carried`,
on a line of its own ("5 are of a kind whose labels we do not keep"), which does
not say that the source has none.

**A ticket whose source sets no priority holds no value**, so it is a match
for `priority missing: true` and a miss for `priority in [UNKNOWN]`. That
holds where the source leaves the priority empty. It does not yet hold where
"no priority" is a value the source sends and the connector passes it through
the shared priority mapper (`app/connectors/utils/value_mapper.py`), which
maps `none`, `no priority`, `0` and `p0` to `UNKNOWN`: a GitHub issue whose
Priority field is set to a "No priority" option stores `UNKNOWN`. So for that
source a ticket with no priority may be under `in [UNKNOWN]` rather than
`missing: true`.

**A Zendesk ticket without a priority holds no value.** Zendesk's priority is
optional (urgent, high, normal or low, null when unset), and the connector now
stores null as no value. It stored `UNKNOWN` for it before, and a ticket keeps
what was stored until the connector reads it again: when the ticket changes,
or when every ticket is re-read (the re-read that starts with the ticket
values). Until then a Zendesk ticket holding `UNKNOWN` is unknown for
`priority`: `missing` either way, `in` any values, and a grouping by priority
(`unknown (priority not stored)`), never `UNKNOWN` and never "no priority".
A `find_records` row (and so its citation) shows no priority for it, not
`UNKNOWN` and not its project's.
The connector wrote `UNKNOWN` only for a null priority (the mapper keeps any
other unmapped word as written), so every `UNKNOWN` on a Zendesk ticket is that
older form. The table of such forms, by field and connector, is
`record_fields.OLDER_NO_VALUE_FORMS`; on any other connector `UNKNOWN` stays a
value.

**Linear's "No priority" (priority 0) holds no value.** The Linear connector
maps Linear's numbers itself, not through the shared mapper: 0 is no value,
1 to 4 are `HIGHEST`, `HIGH`, `MEDIUM` and `LOW`, and a number Linear does not
document is `UNKNOWN`. It stored priority 0 as `UNKNOWN` until this change; a
run-once rewrite at start-up (`app/migrations/linear_no_priority_migration.py`)
clears that on every store, so counts of Linear tickets missing a priority,
and of Linear tickets under `UNKNOWN`, move then.

**Not classified yet is unknown too.** Topics, categories, subcategories,
departments, languages and an organisation's `MENTIONS` edges are written by
classification. With the Labs flag `ENABLE_CLASSIFY_ON_FIRST_USE`
(`docs/indexing-service.md`) a record stays `extractionStatus` NOT_STARTED
until first used, and any record is QUEUED or IN_PROGRESS while it waits; it
has none of those edges whatever it is about. So the providers push such a
condition down as "edge exists, or not classified yet or failed"
(`extractionStatus` missing or NOT_STARTED, QUEUED, IN_PROGRESS, PAUSED,
FAILED), and a scan seeded from such an entity or organisation also reads
the org's records in those states. A row reports which of the query's classified entities it links to
(`entities`); one that links to none and is not classified yet is unknown,
counted as `unknown["classification"]` and reported as such, never as a
miss. A record whose classification FAILED is unknown too, under its own
reason (`unknown["classification_failed"]`): its taxonomy is just as unknown,
but first use does not ask for it again, which would retry it on every query;
a reindex with `stages: ["classify"]` retries it. SKIPPED stays a miss:
classification does not apply to that record (the pipeline policy leaves its
kind unclassified, or it has nothing to classify), so it has none of those
edges by design, not by delay. An organisation
condition still matches on a connector's `FOR_ACCOUNT` edge before
classification. When the flag is on, find_records asks for classification of
up to 50 such records a query, the shown rows first, through the same
`classify_on_first_use_later` path a search uses (each record once per ten
minutes per process); with it off nothing is queued.

## RecordQuery

```text
where:      Condition                     # optional; AND of the top-level list
  Condition = all_of[Condition] | any_of[Condition] | not(Condition)
            | field in [values]           # value fields; case-insensitive
            | field between from..to      # dates (inclusive days) and numbers
            | field missing               # carries no value: no property or an empty list
            | person(role?, name | ids)   # a full name, an email or "me"; or person entity ids
            | organization(ids)
            | linked_to(record ids, relation?)
            | attached_to(record ids)     # the files those records carry
            | entity(type, id)            # any entity find_records_by_entity takes
            | mentions(kind?, name?, amount?, quantity?, date?, percent?)  # a value in the text
aggregate:  count | sum(field) | min(field) | max(field) | avg(field)
group_by:   field | person(role?) | organization | month(date field)  # top N groups
sort:       newest (default) | oldest | "<date or number field> asc|desc"  # one key
limit:      rows per page (default 20, max 50); cursor
```

**`missing`** (`{"field": name, "missing": true}`) holds when a record
carries no value for the field: no property, or an empty list. It is decided by
the engine, never pushed into the scan. It is unknown only for a pull request
whose value may not be written ("Pull requests" above); unknown never says the
field has a value.

**Ids, not names.** `container`, `parent`, `inside`, `linked_to` and
`attached_to` take ids. A name, a key or a link would match nothing, and its
zero would be called exact, so a value that has not the form of an id (a
UUID) is refused before any read, with where to look the id up. The form
alone decides: a name that exists and one that does not get the same words.
The id of a container in `inside` or `parent`, which walk down from records,
is refused with the conditions to use only when it is one the asker can reach
(`EntityAccessContext.record_group_ids`, `app_ids`) or one this turn showed
them; any other id reads as one that names nothing.

**A whole source as `container`.** A record names the group it is in, never
its source, and a file uploaded into a knowledge base names no group. So a
`container` condition whose ids are all sources of the asker (`app_ids`)
never reaches the store: the engine narrows the connectors it reads to them
(`engine._without_apps`). Sources and containers inside one in the same
condition are refused, since the source's records would be missing from an
exact count.

**A person by name** is resolved by the tool before the engine runs, as
`find_records_by_person` resolves one (`people.match_people`): `me` is the
user asking, an email or a full name goes through the provider's
`find_users`, nodes sharing an email are one person, and the first five
people found are probed with a one-record person listing in the condition's
role. One person with a readable record: the condition takes all their
nodes and the result says who they are. Several: the reply lists them to
pick by email (while the install shows emails) or by the id shown with
namesakes, never a guess; the query does not run. None, for a person
every match needs (top level, or in `all_of` from there): the reply says so,
points at search and names the members who share a word of the name
(`members.similar_members`): none but those `find_members` lists for that
word, none in a run that tool is kept from, and not one of exactly the name
asked, who then has no readable record and reads as a name no one has. None, inside `any_of` or `not`: the condition matches
nothing (`NO_PERSON_ID`), the rest of the query runs, and the result says the
name is no one linked to a readable record. A name no one has and one whose
people share no readable record with the user read the same either way. A
person is named back only through a record the user can read.

**Mentions** are values named-entity extraction found in a record's text
(`app/modules/named_entities`): `kind` (one or a list, any of them), `name`
(a prefix), `amount` `{from, to, currency}`, `quantity` `{from, to,
dimension}`, `date` `{from, to}`, `percent` `{from, to}` as a fraction. The
date range is inclusive by day: `YYYY-MM-DD`, or epoch ms where a UTC
midnight `to` covers that whole day (as `find_records_by_value`'s
`date_to`); the graph's exclusive end is computed from it. Only in the
top-level `where` list. The engine resolves each to the matching records of
the connectors in scope (`EntityFilterResolver`, at most the scan cap; a
value too broad across the org is matched again within the records the user
can read, and only too many of those asks for a narrower one) and pushes them down as `records`, which the
scan seeds from. A mention is a text mention, never a field: it filters,
the result says so, and nothing totals or groups the mentioned values. A
record the mention did not find is unknown for it, not a miss
(`unknown["mentions"]`), which only the recall check ever meets. Mentions
need named entities on (`KnowledgeGraphPolicy.named_entities`).

**The latest months.** A grouping keeps its `top` groups by count, so a line
over the last twelve months with `top: 6` would show the six busiest, not the
last six. Code that calls the engine can ask for the latest months instead:
`RecordQuery.keep_latest_months()`, for a grouping by month only (any other
raises `ValueError`, and the option is off while the grouping is not by month).
The groups are then the `top` latest months that hold a match (20 at most),
oldest first; a month without one is not listed. `other` holds the matches of
the older months, with their aggregate, and `other_groups` how many such months
there are.

- When the count stopped (`approximate`), the months are the latest of the
  records counted, not the latest there are: the scan reads records in the
  query's own order, not by the grouped date. Later months may then be missing
  from `groups` and from `other`, so do not read the last month shown as the
  last there is. A result with groups that is not `approximate` counted every
  record.
- Past `MAX_GROUP_KEYS` months (`groups_capped`) `other` can hold later months
  too.
- One date far ahead (a due date in 2099) is a month like any other and takes a
  place: bound the date in `where` for a line that ends today.
- Months are UTC months, as in every grouping. A match without the date, or with
  one no calendar shows, is in `unassigned`.
- The option is a private attribute, so a query that names it is refused and no
  tool schema shows it: `find_records` ranks months by count, as it does every
  grouping. It is not in the query's JSON either: set it again after reading a
  stored query, and put it in any key made from the JSON.

## Result

- `total`: exact count of admitted records matching, or a lower bound with
  `approximate: true` when a limit stopped the count. Never silent, except
  that a count which admitted no record reads as exact: a value, id or name
  found only in records the user cannot read answers as one found nowhere.
  The scan cap counts admitted records (`SCAN_CAP`, 20,000), never
  candidates, so a total never shows how many unreadable candidates there
  were. Two stops: the cap of admitted records ("approximate"), and the
  deadline or the candidate ceiling ("incomplete by time or size": a lower
  bound that does not say more records match). Copies of one document are
  separate records and each is counted: the total is of records. A stop by
  the deadline or the ceiling before any record was admitted is
  `stopped_before_any`: the answer states no number and no "exact" (it
  would otherwise tell a restricted asker "none" as a fact).
- Archived content: a query that names `content_state` nowhere (a
  condition, the grouping, the aggregate or `describe`) leaves records stored
  as `archived` out of rows, totals and groups, as their source does.
  The split runs after the access check, over admitted records, so
  `archived_not_counted` and its fixed line (`policy.ARCHIVED_NOT_COUNTED`,
  "2 archived pages are not counted; add describe: ["content_state"] to
  include them") count only archived records the asker can open that matched
  the rest of the query. The line names `describe`, not a condition: a
  `content_state` condition leaves out every record with no stored state.
  An approximate answer gives the line with no number. A record with no
  stored state is not stated: counted as before, and unknown (neither a match
  nor a miss) under a `content_state` value condition; `missing` stays a
  fact, except on a mail, whose state comes from its draft flag: with no
  flag read it is unknown for `missing` too. The rule is one predicate on the stored `contentState`
  (`engine.split_archived`), whatever the connector, applied on every path
  that lists records: the count, the recall check (an archived hit is never
  a possible match) and text alone (archived hits leave the ranking after it
  is made, with a line that has no number; a phrase counted over the whole
  scope counts only texts a live, readable, not archived record holds, so
  its "at least" stays a lower bound; when those rows cannot be read nothing
  is listed and the call says it failed). Search ranking does not read it,
  and `content_state` is never a recall search word. Confluence Cloud writes
  the state from the space listing its removal check reads on every sync,
  after it has synced back
  any page the account can see again (bounded batches of the states that
  changed, no extra source call), and declares the field, both
  behind the release switch `content_state.CONTENT_STATE_WRITE` (off in the
  release whose record schema first accepts the field). The conditions for
  turning it on are listed beside that constant.
- `not_exact`: fixed lines that withhold "exact" from a total that is not
  approximate (a hierarchy zero the source has not confirmed, a membership
  awaiting a re-sync, a source whose role carriers are not known yet while a
  record the asker can open waits for them: "nobody assigned" as the first
  question to a new source; not for the commenter role, which role carriers
  never decide and which has its own line, see "Commenters"). Also when a
  source was left out (`policy.SOURCES_LEFT_OUT`, `sources_left_out`, and
  `checked_all` is then false): the access context can name apps whose
  records are to be read one by one (`by_record_app_ids`), and say that
  something was left out (`left_out`). A caller reads such apps by asking for
  them (`EntityAccessContext.reading_by_record`, as a dashboard does): the
  access check decides each record, as it does everywhere, and a container
  the query names must be one the check opens, or those apps are left out. To
  a caller that does not ask, the line says that they are missing, unless
  the query keeps to other apps. Both are optional parts of
  `get_entity_access_context`, whose description says what a store that
  returns them answers for; no store returns them yet.
  Beside a line that says the total is no lower bound
  (`policy.NO_LOWER_BOUND`) it starts "not exact" in place of "at least"
  (`policy.SOURCES_LEFT_OUT_NO_BOUND`), and a dashboard tile then shows no
  number. A count that stopped early says either as well. The knowledge
  tools that list instead of count (by person, entity, value and name,
  `text` alone, a search inside an entity) and the people picker read only
  the apps that are listed too. Each of their answers then says that it may
  be missing some, whether it found any or not, and none calls itself all
  there is (`EntityAccessContext.leaves_out`, `reach_notes` in
  `knowledge_graph/ops/entity_filters.py`). The line depends on the context
  alone, never on what was asked, so it tells nothing about a name or an id.
  A holder check of an attribute key ends where the sources that were read
  end (`RecordQueryResult.read_to_end`); a key no record of them holds answers
  as one that does not exist, and both answers say that a source was not read.
  The records an attribute does not apply to are counted among the records
  that were read, beside the same "at least".
- `kinds`: the record types behind the total, `lacking`,
  `included_without_value` and the matches without the value grouped by
  (grouped by commenter, those whose commenters were not read apart). The
  answer names them ("By type: 280 TICKET, 1 FILE."), so that an
  attached file is not told as a ticket, unless the question keeps to one
  record type or the count stopped.
- `value`: the aggregate, over admitted rows only.
- `groups`: `[{key, label, count, value}]`, top N by count; `groups_capped`
  when more distinct keys than `MAX_GROUP_KEYS` were met, and, for a grouping
  by parent and for the latest months (above), `other`: the matched records in
  no group shown, so groups, unassigned and other add up to the total.
- `other_groups`: how many groups hold a match and are not in `groups`, for
  every grouping, over admitted records only. It counts groups; `other.count`
  counts records. It is a lower bound, and `other_groups_at_least` says so, when
  `groups_capped`, `approximate`, `stopped_before_any` or `not_exact` is set, when the conditions could
  not judge a record (`unknown`), and when a match could be in a group that is not
  known: by organisation, a record whose classification has not succeeded; by
  person, a record with nobody in the role, unless its connector is known to
  write the role (a chat record counts even then unless its `authorsPartial` is false: a writer can lack an edge); by either, every match when the request may not see people and
  companies; by a field or a month, a record whose value is not known (stored
  before the field was, no stored content state, its type's node not written
  yet, a status that maps to
  no state category, a source's field not read yet, a type whose stored value is
  not read). A record known to carry no
  value does not make it one, nor does a parent the asker cannot open. A count
  that stopped before it admitted any record (`stopped_before_any`) has no
  groups, and its 0 says nothing. It is for code that calls the engine: the
  tool's answer never states it.
- `unassigned`: the matched records in no group, by reason, for every
  grouping. For a field where a record has at most one value, and for a month,
  the groups shown, the matches in groups not shown and these add up to the
  total. For a list field, people or organisations, the records in at least
  one group and these do. `other` holds the matches in groups not shown only
  for the groupings named above; for another single-valued one they are the
  total less the groups and `unassigned`. For `group_by` organization (the one
  grouping classification feeds) the reasons are never merged into one:
  `unknown (not classified yet)`, `unknown (classification failed)` and
  `(no organization)` for classified records naming none. With at most one
  organisation a record, groups plus these add up to the total; a record
  naming two organisations counts in both groups. For a field, a month or a role,
  records known to hold none are `(no <name>)` and those whose value is not
  known are apart, never merged: for a role (a chat record with no author edge,
  a role its connector is not known to write) `unknown (<name> not known)`, and
  for the commenter role `unknown (commenters not read)`; for a field or a month
  (a field that can be not known and is not: a stored placeholder, a value every record has at its source) `unknown (<name> not stored)`;
  for a source's attribute or a mail field not answered `unknown (<name> not read)`, and for a source's
  attribute `(<name> does not apply)` for records outside the key. A list field and state
  category add `(no <name> kept)` for a type that keeps none and say
  `unknown (<name> not stored)` (or `not stored or not read`); state category
  also gives `no state category: status '<status>'` per raw status; a parent
  grouping says `(no parent you can open)`.
- When records not classified yet or failed outnumber the matches (over half
  of matches plus those), one line says the answer is mostly unknown and a
  classification pass would make it exact.
- `lacking`: `{field: count}` of admitted candidates ruled out only because they
  hold no value for the field.
- `never_carried`: `{field: count}` of admitted candidates ruled out, with or
  without a negation, because their type never carries the field. They are in
  neither `lacking` nor `unknown`.
- `included_without_value`: `{field: count}` of matches a negated condition
  admitted only because they hold no value for the field.
- `unknown`: `{field: count}` of admitted candidates a condition could not judge;
  `classification` counts records not classified yet, `classification_failed`
  those whose classification failed. One record two conditions could not judge
  is counted under both.
- `unjudged`: how many records those are in all, each counted once, admitted
  records only; like every count, a lower bound when `approximate`. It is for
  code that calls the engine: the tool's answer never states it.
- `rows`: a page, readable names first (title, type, source, status, people
  by role, dates, amount), with record ids for fetch. A row also states each
  date and number the question filters or sorts by (`due`). Where the request's
  policy has no people and companies (`KnowledgeGraphPolicy.people_and_companies`)
  a row carries no person or organisation: the engine drops them from every
  row as it reads it, so rows, possible matches and the judge's input hold
  none. Each row gets a
  record-level Citation ID through `cite_listed_records`, as navigate,
  lookup_record and list_files rows do, quoting the row's own facts (type,
  source, status, priority, dates, amount, outcome); totals and groups are
  computed, not quoted, and are not cited.
- Under a conversation selection or bound, the result says that every figure
  counts only the sources the conversation is limited to (`LIMITED_SCOPE_NOTE`).
- `applied`: the conditions as the engine read them (values as stored).
- `next_cursor`, an opaque keyset cursor (see Paging), absent at the end; a page that
  stopped before the end says so (`page_stopped`).
- The recall check's line: possible matches, or why it did not run, and
  the judge's verdicts on them (below).

## Permissions

A record the asker cannot read never reaches a total, a group, a value list, a
row, a name or a note, on any route. How that holds:

- **One authority.** The access check (`entity_permissions.admitted_node_ids`,
  reached through `admit`) is the only code that says a user may read a
  record. No query builder re-states the rule: a second copy is a second
  place for a permission bug.
- **Order: scan (keys), admit, decide, read.** The scan
  (`get_record_query_candidates`) runs over records the asker may not read
  and returns ids, sort keys and walk edges only. Each window of ids then
  goes through the check, and only the admitted ids are read and evaluated;
  every count, group and line is computed over those rows.
- **A store may narrow before the check, never admit.** Pushed conditions
  (record types, containers, state categories, list values, attributes, a
  walk's roots) prune the scan. That is safe because the scan returns keys
  only and the check runs on everything the scan returns: a wrong prune
  costs recall, never access.
- **Facts take the proof.** `entity_permissions.AdmittedIds` holds the ids the
  check admitted for one asker in one org. Only `admit()` builds one, and
  `AdmittedIds.for_system_job` for a job with no asker (the record index
  backfill, which stores each record's access payload for every later read
  to check). Every provider method and fragment that returns record facts
  takes `admitted: AdmittedIds`, required, and no bare ids, and checks its
  org. In `record_query_fragments.py` a key fragment builds part of a scan
  and returns no property; a fact fragment takes the proof.
- **Failure is an error.** A failed or timed-out grants read, check or scan
  raises and the tool gives its fixed failure line, never an empty answer
  and never "allowed". Ids not checked when the deadline passes are not
  admitted.

Unit tests read the source and fail the build on an `AdmittedIds` built
outside `entity_permissions.py`, `for_system_job` outside its allowlist, a
fact read under `record_query/` or the knowledge-graph tools without
`admitted`, and a grant term in the fragment builders. **A new read of record
facts takes `AdmittedIds`.**

### Who else may read the answer

In a chat other people can read, an answer is shown to a reader only while they can open **every record it rests on**,
listed or only counted. So the reply has to name them. `tally` keeps the id of each row a figure speaks of: the
matches, the rows left out for a value they lack ("12 lack due"), and the undecided ones ("Not counted: 3 ..."). The
engine adds the archived records it left out, and hands all of them on as `RecordQueryResult.told_ids`; the tool adds
every possible match and the records behind "Left out: ...". A record that just does not match is in no figure and is
not named.

- **`tallied`.** What only a figure rests on is kept apart from what the run read (`remember_tallied`, `sourcesRead.tallied`
  on the answer, `harness/tallied` in the journal). It counts for everyone but the person who asked: they keep a number
  they were told, and the answer keeps its text once one of those records is deleted. A record whose row is shown counts
  as read.
- **Not whole unless accounted for.** `told_ids` is None, and the reply is marked as one no id names (`note_unnamed`: nobody
  but the asker is shown the answer), when the count stopped early, and for whatever tells more than the rows say: links,
  `inside`, `parent`, mentions, organisations, attributes, added conditions and aggregates, a note beside the figures, a
  person named with no match beside them, a phrase counted without a filter. A refusal, a failure and a cancelled call are
  marked too. The list in `_tells_of_rows_alone` names what is accounted for, so a new kind of condition or note is not until
  someone says what it rests on.
- **At most 2,000 records an answer** (`MAX_SOURCES_READ`). Past it nothing is tallied and the answer is not whole.
- **A zero** with no figure beside it rests on nothing: it says what the asker can open holds none.

`test_find_records_names_what_it_tells.py` holds the rule as a property: leave out one record at a time, and wherever the
reply changes by a letter, that record is named.

## Provider contract

Two calls. The engine scans once, decides access, then reads rows by id:

`get_record_query_candidates(org_id, *, connector_ids, pushdown, scan_cap,
timeout_seconds, within)` returns `RecordCandidates(keys, capped)`:

- Candidates are the queryable records in `org_id` and `connector_ids`:
  not deleted, not a placeholder, not an internal record, whatever their
  indexing (`*_queryable_record` in `graph_db/common/record_visibility.py`),
  narrowed by `within` exactly as `get_permitted_entity_records` narrows
  them. Fields and grants are written by sync, and `check_access` decides
  every candidate, so a record counts before its text is indexed, and a
  record whose text can never be indexed (failed, unsupported, empty) still
  counts. Search keeps its own searchable gate.
- Every pushed-down condition is evaluated inside the query.
- One query per call, run once per record query: at most `scan_cap` rows
  are kept (the query reads one more, so `capped` says candidates were left
  past the cap, never only that the scope fills it) and returned as keys only,
  `CandidateKey(id, sort_ts)`, in the entity candidate order (newest first by
  `sort_ts`, then id). The scan is never re-run per window, so its cost is
  linear in the cap. The engine reads a capped scan again, with the cap
  times four up to sixteen times `SCAN_CAP`, only while fewer than `SCAN_CAP`
  records have been admitted (the cap counts what the user can read, so a
  user who reads few of many candidates still gets an exact total); a record
  already decided is not decided twice. The cap stops the scan, so a capped scan holds the
  matches it read first, not the newest ones: sorting every match first
  would read all of them, which on a large organisation outlasts the
  deadline. The result says so: its rows are "ordered among the records
  the scan read, so not necessarily the newest overall", and a date window
  or another narrower condition gives the exact order. Seeds that reach a
  record over several edges skip repeats as they walk (ArangoDB traversals
  with `uniqueVertices: "global"`, Neo4j `WITH DISTINCT`), so the cap is
  never preceded by a blocking step that reads the whole seed.
- The query is built from fixed fragments with parameters; no caller text
  reaches Cypher or AQL.

`get_record_query_rows(org_id, *, admitted, pushdown, timeout_seconds)`
returns the rows of the ids in `admitted`, the access check's proof
(Permissions, below), read in windows of `WINDOW` ids; a proof for another
org is refused. Rows carry: `_key`, `externalRecordId`, `recordName`, `recordType`,
`connectorName`, `connectorId`, `recordGroupId`, `externalParentId`, `externalGroupId`, `webUrl`, created/updated
timestamps, the ticket fields (with `stateCategory`, `type`, `labels`,
`milestone`, `fixVersions`, `components`, `iterations`, `iterationIds`, `storyPoints`),
`project` (status, priority, leadName, health, progress, startAt,
targetAt, completedAt, stateCategory, from the Project type node), `pullRequest`
(status, stateCategory, labels, milestone, closedAt, mergedAt), `webpage` (labels, labelsReadAt, from the Webpage type node), the deal fields, `mail` (subject, fromAddress, fromDomain, toAddresses, ccAddresses, recipientDomains, hasAttachments, isDraft, mailboxId, threadId, from the Mail type node), `people: [{role, id, collection, name, email}]` (`collection` `users` for a member, `person` for an outsider),
`organizations: [{id, name}]`, `links: [{id, relation}]`, `extractionStatus`,
the fields first use needs (`indexingStatus`, `virtualRecordId`,
`contentRev`, `mimeType`), and `entities: [{type, id}]`, the query's
classified entities the record links to. A row of another org, or of a
deleted record, is never returned.

With a `walk` key, the candidates are only the records walked from its
roots: one hop over `link_relations` (record links, either direction), then
the records they contain (`CONTAINMENT_RELATIONS` in
`graph_db/common/containment.py`: PARENT_CHILD children and ATTACHMENT files,
bound as a query parameter) into `record_types`, one level past `depth`, at most
`scan_cap` records. The walk itself comes back as `RecordCandidates.walk`,
`WalkEdge(id, parent_id, connector_id)` for every (record, parent) pair
between walked records, one for a pair joined by both relations, with
`walk_capped` when the cap stopped it. With several roots, the
edges to a root that another may reach are among them; roots do not count
against the cap. With several roots or links, what the walk reads is bounded
too, at `WALK_EDGES_PER_NODE` for each record of the cap: Neo4j counts edges
(from one root as well), ArangoDB each start's visit to a record, with the
roots added to the cap. A walk that met this bound is called capped though
every record may be there. The walk of `parent` over a tree that fits the cap
does not meet it on ArangoDB, nor on Neo4j while no more parents are named
than the cap allows records. ArangoDB reads at most `WALK_PARENTS_PER_RECORD`
parents of each walked record, and a walk with a record that has more is
called capped too. Neo4j walks level by
level, never a variable-length path (a diamond costs one read per level);
ArangoDB runs one breadth-first traversal with PRUNE. Neither decides
access: the engine prunes the walk.

`count_record_query_rows(org_id, *, admitted, pushdown, fields, timeout_seconds)`
says of the admitted ids what their rows say of `fields`, each different
combination once with how many records hold it. `run_record_query(folded=True)`
uses it instead of the rows for a caller that shows numbers and never which
records they were counted from: many thousand records of a few kinds come back
as a few rows. The access check is asked as before, for each record.

- `folded.folds` lists what may be counted so: conditions on a field or a
  person, a grouping by a field, a month or a person, the built-in aggregates,
  and no rows. Every other question is read record by record, and so is any
  kind added later until it is listed there, and a field whose place on a node
  `record_fields.ROW_NODES` does not say.
- `folded.row_fields` says which values the evaluator reads for a query. A
  combination is an `AskedRow`: reading a value that was not asked for raises,
  through `get`, `[]` and `in`, in a section too, and it cannot be copied into
  a dict. So a field forgotten there is never read as "no value": the question
  is then read record by record once, in the time that is left, and a WARNING
  line `record_query.counted_one_by_one` names the field. Add it to
  `row_fields`. A caller that lets no line be written (`closing_line=False`)
  finds the name in `not_asked` and logs it when its answer is made.
- `record_fields.ROW_NODES` says which property of a type node each name in a
  row is read from. The row reads of Neo4j and PostgreSQL and their counts are
  built from it. ArangoDB's row read names its properties itself.
- The result names no record: `matched_ids` and `matched_virtual_ids` are
  None, so a caller that needs them fails instead of finding none.
- The scan cap is kept to the window: a stopped count can be up to a window
  above it, and says "at least" all the same.
- What a value rests on is read with it: the source of a mail or of a pull
  request's milestone (a value that source never sends is not known, instead of
  none), whether a file is a folder, both halves of a mail's thread key, for a
  recipient every recipient list of the mail (one of them may be cut), for a
  person in a role the source (several people write some records), for
  `content_state` a mail's own draft flag, for `labels` the source and, once a
  source stores its pages' labels, a page's own list with the time it was read,
  for a chat record's channel kind and
  sharing its root record group, for whether it has a file also whether one is
  stored with it (`attachedFile`, for records saved before the flag was), for
  the commenter role how many commenters the source counted and how many of
  them are linked, and grouped by assignee or by person whether the record's
  own node names an assignee (`assigneeStated`), so that one nothing links is
  told apart from nobody, and grouped by author or by person a chat record's
  own `authorsPartial`.
- What rests on a source and not on a record is no part of a combination: that
  the authors of its older chats, or its commenters, are not all read yet is
  asked once for the question, folded or not, and said in the same words.
- Neo4j and PostgreSQL each answer with one statement of their own. The
  default, for a provider without one (ArangoDB), reads the rows and folds them
  in Python. Two values are one combination only where they are the same number
  (1 and 1.0). The names of the properties are parameters, so that a store
  plans few texts.

## Attributes: a source's own fields

A field name with a `/` is an attribute key from the attribute catalog
(`<connector id>/<field id>`, for example a Jira custom field). It is used
wherever a declared field is: `where` (`in`, `from`/`to`, `missing: true` or
`false`), `group_by` (keyword and enum keys), `aggregate` (number keys) and
`describe`. Code: `record_query/attributes.py` (binding, each row's resolved
value, summaries) and `agents/actions/knowledge_graph/ops/record_attributes.py`
(the catalog view, the holder check, `describe` and the hints).

- **Found, never listed.** The catalog reaches the model only through
  `describe: ["<a name>"]`, which searches it by name among the sources the
  asker reads and shows at most five attributes, each with its key and at
  most ten values counted over the records the asker can open (or the
  range, for numbers and dates). Only attributes a readable record holds
  are ranked and cut to five (checked a hundred names to a scan, over the
  records holding any of them), and the spelling fallback runs when none of
  those matches the name: an attribute only hidden records hold never
  pushes one out or stands in for one.
- **One answer for a key the asker cannot see.** A key of a source the asker
  does not read, a restricted or row-only one, one that does not exist, and
  one no readable record holds all answer the same `No attribute "<key>" on
  records you can open` line. When a query names several such keys, the
  line names the first one in query order (`where`, `group_by`,
  `aggregate`, `describe`) that no readable record holds, so which key it
  names never tells a key that exists from one that does not. A readable
  record holds a key only when its own stored claims name it with a value:
  a record where the key is unknown (its values still being read) is no
  evidence, since that makes it unknown on every record of the connector.
  The last is checked lazily: a scan of the asker's whole scope for one holder, skipped
  when a positive condition on the key already matched, and tried first
  under the question's own conditions that read no attribute (a project, a
  person, a date range), where a readable holder proves the key visible. A
  misuse of a key (a range on a keyword, a sum of a date, a group on a
  number) names its label and type, so it is answered only after that check:
  before, the key answers as one that does not exist. No count of candidates
  stops the check, so its answer never depends on how many records the asker
  cannot read hold the key. It ends at the first readable holder, when the
  candidates run out (only then "no such attribute"), or at the deadline
  ("not found on the records you can open that were checked; narrow the
  question…", never remembered). The question and all its checks share one
  deadline. With very many hidden holders newer than any readable one the
  check runs to that deadline; listing the asker's readable records first is
  the planned answer to that. The check reads no coverage and no stored
  catalog (`Catalog.holder_binding`): whether a readable record holds a key
  is read from its stored claims, which neither changes.
- **A failed read says so only for a key the asker holds.** When a
  coverage read or a catalog confirm fails, the holder check runs over
  every key the question names first; its "no such attribute" or "not
  found on the records … that were checked" is the answer, and "could not
  be checked" / "could not be read" is said only once a readable record
  holds every key. So a key no readable record names answers the same with
  or without the failure; the failure is logged either way
  (`record_query.coverage_unreadable`, `record_query.catalog_unconfirmed`).
  Each of those reads waits at most `COVERAGE_READ_SECONDS` (2 s, one KV
  document), never the question's whole deadline, so the holder check keeps
  its time. One case is left: when very many records the asker cannot read
  name a key and none they can read does, the check can reach the deadline
  and answer "not found on the records you can open that were checked"
  where a key that does not exist answers "no such attribute". Answering
  "does not exist" at the deadline would wrongly deny an asker who holds
  the key in a large scope, and scanning without a bound is worse; it
  closes when the holder check is served by a reader that filters by access
  in the store.
- **The process cache finds; the store decides.** The catalog each process
  keeps for `CATALOG_CACHE_SECONDS` (60 s) only finds candidates. Before a
  definition's label, type or values are used, the question re-reads the
  current pointer of that key's scope (`GenerationalCatalogStore.load_scopes`
  on the cache's own store: one uncached KV read per scope, for the scopes
  of the keys the question binds and of the at most five name hits
  `describe` is about to show; the generation behind an unchanged pointer
  is immutable and comes from memory). A field closed or removed since the
  catalog was cached answers as one that never existed, in the same
  question, in every process; a scope that differs from the cached copy
  drops the org's cached catalog. A pointer that cannot be read fails the
  question as above and never falls back to the cached copy. A scope of
  the asker's sources that cannot be read when the catalog is loaded
  (`Catalog.unread`) stops only what names it: a key of that scope answers
  "could not be read", whether or not it exists, and `describe` of a name
  names the source not read; other sources' keys answer as usual. A question
  that names no attribute reads nothing, and domain-pack attributes come
  from the process and need no confirm. What can still be up to 60 s late
  is finding a field by name or key that was added or opened after the
  catalog was cached: that is the side that fails closed.
- **Values are exact.** `in` compares the stored value, trimmed, case
  included; enum labels are read as their option ids. When nothing matched,
  the answer lists the values that exist in the asker's scope.
- **A key answers only once it is indexed.** A key its connector's values
  pass reads answers only while the key's coverage
  (`/services/attributeCoverage/`) is `indexed`, meaning every record of
  the connector was read with it. Any other state, no entry and no coverage
  document make the key unknown on every record of that connector, never
  absent and never a value, and the answer says its values are still being
  read. Coverage is read once per connector of the keys the question binds;
  a failed read fails the question ("could not be checked - try again",
  after the holder check above), never read as nothing indexed. The key's values
  chunk is the one stored on its definition, else chunk 1; the reader never
  works out a chunk from a key's place in a list.
- **Resolved per row.** A value is known only when the record's values chunk
  was read at the record's current source version (`valuesAsOf`,
  `sourceVersion`); a map written with the record holds both at once. A
  stale or never-read value is unknown: counted apart, never a match and
  never missing. So is a value read before its key's type or cardinality
  changed: each chunk's write stamps the catalog's type generation it read
  before the source call (`"g<chunk>"` in `valuesAsOf`), and a key the
  catalog retyped since (`type_gen` above the stamp, or no stamp) is
  unknown on that record until it is read again
  (`values_pass.connector_stale`, the one test the record query and the
  projector share). A retyped key prunes nothing in the scan. A record of another connector is outside the key: never
  missing. So is a record of the key's own connector of a type the connector
  writes no values on (`attribute_key_scope.KEY_RECORD_TYPES`: Jira, Zendesk,
  Linear and GitHub write them on tickets only, so a Jira attachment or
  comment holds no Jira key), and one outside the narrower scope
  the key names (`retrieval/attribute_key_scope.py`): a Notion key
  (`<connector id>/<data source id>:<property id>`) applies only to a row whose
  parent at the source (the row's `externalParentId`) is that data source, and
  a Salesforce key (`Case.Region__c`) only to a record of its object's type,
  and a GitHub label key (`<connector id>/labels:<repository id>`) only to an
  issue whose group at the source (the row's `externalGroupId`) is that
  repository's work items (`KEYS_SCOPED_BY_REPOSITORY`). Jira, Zendesk and
  Linear keys name no narrower scope: `KEYS_CONNECTOR_WIDE` pins each with the
  reason, and a guard fails on a value-writing connector in no such table.
  Such a record, and a record of another connector, is in no condition on the
  key, negated or not (`missing`, `in` and a range alike: the evaluator leaves
  it out as it does a field the record's type never carries, so a `not` does
  not turn the miss into a match), is not unknown, is not counted as empty,
  and the answer counts it as a record the attribute does not apply to
  (`never_carried`, the key's own line), or, when an attribute prune kept the
  scan from reading such records, says they are not counted (below); an
  aggregate of the key neither sums it nor counts it as missing, and grouped
  by the key it is `(<key> does not apply)`, never `(no <key>)`
  (`evaluate._outside_attribute`). Inside an `any_of`, a branch on a key the
  record is outside of is no branch of the record's while another branch
  applies to it, so `not(any_of(...))` over two data sources' keys judges each
  row by its own data source's branch alone (what it lacks, and what it
  matches on a missing value); a record outside every branch stays out. Inside
  an `all_of` such a part keeps the record out, as a condition that must hold
  does and as the store's prune reads it: a nested `all_of` with such a part
  is outside the key too, whatever its other parts say, so a `not` above it
  never turns a false sibling into a match and an `any_of` above it drops it;
  among the query's own conditions a failed one stays a plain miss.
  Inside that floor a definition
  may narrow further with stored applicability contexts
  (`AttributeDefinition.applicability`), judged against the row alone
  (`attribute_key_scope.applicability_subject`: its connector and record
  group; no row carries the source's own type of a record, such as a Jira
  issue type, yet): a stored value decides, and the contexts judge only a
  record known to hold none (one read in a chunk older than its last change,
  or never read, is unknown, as on any record, since it may hold a value
  now); a context that rules the record out leaves it out as above; a
  dimension the row does not carry leaves a record with no value undecided
  (`attributes.UNDECIDED`): it lacks the key or the key does not apply to it,
  and `evaluate.settle` judges the conditions
  under both readings (every reading of up to `_MAX_UNDECIDED_READINGS` such
  keys at once; past that each key read both ways wherever it is named, in
  one pass, `evaluate._either`, exact where each key is named once, so a
  sibling that decides every reading still decides and every record a prune
  drops is still found a miss; a key named twice may then leave a record
  unknown whose readings agree, never answered otherwise), so it is an exact miss where both leave it out (`in`, a
  range, `missing: false`) and unknown only where they differ (`missing: true`,
  a negation), and unknown when grouped by the key; a key not answering is unknown on every record inside the floor,
  never applying everywhere; at most `MAX_APPLICABILITY_CONTEXTS` contexts a
  definition, and `describe` names no record group. Contexts never widen what
  the floor allows, and nothing writes them yet. A custom source's key applies to every record of the
  source (`KEYS_FOR_EVERY_RECORD`); every connector that writes
  `source_attributes` is in one of these tables. The scope is read from the
  key and the row alone: nothing
  is stored, and no store prunes on it (a `missing: true` pushes nothing, and
  a value condition's prune drops only records without the key, which are
  misses, records the key does not apply to, or records with no value whose
  contexts cannot say which of the two they are: a miss under either reading,
  so never a match and never unknown). After such a
  prune those records are not read, so neither is counted: the answer says
  records the attribute does not apply to are not counted for any key a
  condition names (`RecordQueryResult.not_applicable_uncounted`, set whenever
  `pushdown.pruned_keys` is not empty: a record outside the pruned key is
  usually outside the others too) instead of giving a short count. `missing: true` and a negation prune
  nothing, and count them. A record of another connector is left out the same way:
  a condition on the key that must hold scans the key's connector alone
  (`engine._attribute_connectors`, `missing` included), and a negated,
  `any_of` or grouping use, which reads every connector, leaves the other
  connectors' records out of the key, counted as not applicable. A value from extraction answers only for keys that take one, and
  the total is then labelled `includes_extracted_values`. Claim maps never
  leave the engine: a row carries only the bound keys' values.
- **Relative dates.** A date bound may be `now` or `today` with an offset:
  `today` moves by days or weeks (`today-1d`, `today+2w`), `now` also by
  hours (`now-24h`); `today-1h` is refused. A bound is read once per
  request at its own time and in the asker's time zone. `today` is the
  asker's calendar date. A calendar date (a due date stored as its UTC
  midnight in `due`, `start_date`, `target_date` or `close_date`, or a DATE
  key whose source wrote a bare `YYYY-MM-DD`) is compared with that date as a written date is; a time (`created`,
  `updated`, a due time) with the asker's local day as instants. Comparing a
  calendar date with local instants would move it a day for anyone west of
  UTC. Past due is `{"field": "due", "to": "today-1d"}`. The answer names the
  time it read them at.
- **The scan's prune.** A key condition that must hold (top level, not
  `missing: true`) on an indexed key is pushed as
  `attributes: [{needle, values, chunk}]`. A store drops a record only when
  the evaluator's verdict for it is provably false: its source claim text
  lacks `"<key>":` or, for `in`, every value in lower case (ASCII values
  only; any other value prunes by the key alone), its extracted claim text
  does not name the key, and its stored text shows its stamp of the key's
  chunk equals its `sourceVersion` (`stamp_current` in
  `record_query_fragments.py`, one text per dialect: `"<chunk>":<version>`
  followed by `,` or `}`, or no source version with the chunk stamped, or a
  map written with the record). A stale, never-read or unprovable stamp
  keeps the record, so it reaches the evaluator and counts as unknown. A
  key with no connector value (`chunk` null) prunes by its claims alone. An
  `any_of` of key conditions pushes each key the same way
  (`any_attributes`). A holder check (`run_record_query(...,
  holders_only=True)`) pushes `{needle, values: [], chunk: null}` for every
  key it checks, whatever the key's coverage: only a value or the record's
  own claims naming the key count there, and both need the key in the
  claim text, so the check reads only those records and never scans every
  readable record of a connector whose key is still being read. The prune
  only ever keeps too much; the evaluator decides.
- **Exact from the graph.** Every key is answered from the graph, so totals
  are exact over what the asker reads. A read from the index of resolved
  values comes once that index has a reader.

## Connector declarations

An absent edge or property cannot tell "this record has no assignee" from "this source never stores an
assignee", or "no sub-items" from "this source keeps a sprint's issues in a property, not under it". Each
connector instance therefore declares what it writes, so the engine can read that declaration instead of
guessing from the graph. Connectors store their declarations today; query evaluation (`run_record_query`)
does not read them yet.

- **The type** is `ConnectorDeclaration` in
  `app/connectors/core/interfaces/connector/declaration.py`. Per record type it holds the person roles
  (`entityRelations` edge types) the connector writes, roles it declares not applicable with the closest
  role there is, normalised fields filled from named source fields (`derived_from`, in the order the
  connector reads them: the first is the primary), source values stored as no value, and how the members
  of a root record are stored: `parent_child` (PARENT_CHILD edges), `link:<relation>` (one record link,
  one hop, in a declared direction) or `property:<property>` (the members' stored property holds the
  root's external id or name).
- **Two numbers.** `schema` is the shape of the stored document; a reader that does not know it treats
  the connector as undeclared. `version` is the connector's mapping; every role, field and membership
  records the version that last changed it (`since`), so a mapping change marks only what it changed.
  A declaration describes only what the connector writes today.
- **Validation** (`ConnectorDeclaration.validate`) refuses a role that is not a person role, a field the
  field registry does not have or that does not apply to the record type, a membership kind the
  contract does not have, a link relation that is not a record link (PARENT_CHILD is its own kind), a
  property no registered field stores, a part declared twice, text that is not valid Unicode, and a
  declaration past `MAX_DECLARATION_BYTES`. A stored value of the wrong JSON type (a string where a list
  or a true/false belongs, `true` for a number) makes the document unreadable.
- **Written by the connector.** `BaseConnector.connector_declaration()` returns it (None declares nothing
  and leaves what is stored); the base class stores it on the connector's node at setup
  (`init_connector`), at the start of each sync run, and when a connector calls `publish_declaration`
  after it learns part of it from the source (a Jira site's story point fields). The write is one
  conditional update that writes nothing when the text is unchanged, and a failure never stops setup or
  the sync.
- **Keyed by connector id**, never by connector type: two Jira sites have different field ids.
- **Schema only, readable by every user of the connector.** A declaration holds record types, roles,
  mechanisms, registered field names, source field ids and names, no-value tokens and versions; never a
  record, a record id, a value a record holds, a count, a person or a container name. The stored form
  admits no other key (`parse_declaration` reads a document with one as undeclared) and its free text is
  bounded (`MAX_NAME_CHARS`).
- **Read** with one `get_connector_declarations(org_id, app_ids)` call for every connector in scope,
  filtered by `orgId` in the store, then `parse_declaration` for each. A reader passes only connector ids
  already in the asker's scope, never one a client supplied. A declaration this build cannot read
  (another schema, a key outside the schema, a part the registries do not know) reads as undeclared; a
  failed read raises `GraphQueryError` and is never read as undeclared, since undeclared changes which
  default answers.

Adding a declaration to a connector: return it from `connector_declaration`, keep it to what the
connector writes, and pin it with a test (the Jira and Linear tests are the reference).

## Added conditions and aggregates

`record_query/extensions.py` is an internal extension hook, subject to
change: it is not part of the domain-pack contract, and its types may change
in any release. It lets a module add a condition or an aggregate without a
branch in the engine. Modules are named in
`edition_config.record_query_extensions` as `"package.module:ATTRIBUTE"`
paths, loaded on first use; with none, the record query is exactly as above.
The default registers one, `inside` (below). A name the record query has, or
one declared twice, fails at load.

- An added condition is written `{"<name>": value}` in the top-level
  `where` list, at most once, and parsed by the extension's model. Before
  the scan the engine asks the extension to resolve it, handing it a reader
  that returns rows only of records the user can open, in the apps the
  request reads. The engine reads each root of the walk that the
  extension did not read, and drops the roots with no row. It resolves to the
  record query's own conditions (pushed down and evaluated as if written)
  and/or a `Walk(root_ids, record_types, depth, link_relations,
  link_direction, root_children, max_nodes)`, or to nothing, which reads
  exactly as an id that names nothing. It may also carry a `qualifier`, a
  fixed line that withholds "exact" from the total (always, or with
  `when_empty` only when the walk reached no record the user can open), and
  raise `ConditionNotRunnable` for a typed refusal.
- A walk is decided strictly: every walked record goes through the access
  check, and `prune_walk` keeps only records reached from a root through
  records the user can open, within the depth. A record reached only below
  one the user cannot open never counts, and nothing about it is said. The
  answer for several roots is the union of the answers for each root alone:
  a root below another root counts, and a root reached only from itself, by
  a cycle, does not. (With `root_children` off this holds one level down:
  deeper, the walk does not enter the PARENT_CHILD children of a root that
  another root reached.) When records form a cycle, the remark that more lies
  deeper can be missing; the count is right. One walking condition per query.
- The extension's `summary` line (what it counted, whether the depth or the
  cap stopped it) is rendered after the conditions; none for a condition
  that resolved to nothing.
- A resolution's `count_where`, a condition, is counted among the query's
  matched records after the scan and handed to `summary` as the
  resolution's `counted`, so a line can say how many records one branch of
  the condition matched.
- An added aggregate checks its own `field`, computes a value over the
  admitted rows (and over each group's), and renders it; `value` stays
  empty for it.
- The find_records description lists the added conditions and aggregates
  beside its own.

### `inside`: the records within a folder or page

`{"inside": {"id": record id, "depth": 1-8}}` (`record_query/inside.py`)
keeps the records within one folder or page, `depth` levels down (default
8, the hook's `MAX_WALK_DEPTH`; 1 is what lies directly inside). It answers
"how many PDFs are in the Contracts folder" or "list the pages under the
onboarding page" in one call, combined with any other condition, sort or
group. The bullets below are for a folder, page or other content root; on a
work record (an epic, a project, a sprint) see Hierarchy below.

- **What it walks.** The containment edges between records connectors
  already write: PARENT_CHILD (Drive, OneDrive, SharePoint, Box and Dropbox
  folders, Confluence and Notion page trees, knowledge-base folders) and
  ATTACHMENT (a page's, a mail's or a message's attached files). So a page
  with two attachments and one sub-page holds three records at depth 1, and
  an attachment of the sub-page is at depth 2. A record reached over both
  edges, or by two paths, counts once, at its shallowest depth. Images
  inlined in a page body are not records and are not counted. No new edge,
  index or schema.
- **What counts as inside.** Content only: files and folders, web, Confluence
  and SharePoint pages, SharePoint lists and libraries, Notion databases,
  links and code files (the content family, `record_types.CONTENT_TYPES`).
  A comment, message, ticket, pull request or any other record below a page
  is not inside it, and the walk does not pass through one.
- **Permissions.** The root is read through the access check: one the user
  cannot open reads as an id that names nothing, and no walk starts. So does
  one of an app the request leaves out (out of the asker's reach, or filtered
  out); a debug line, `record_query.record_app_not_read`, names it. The
  engine prunes the walk at every record the user cannot open, so a
  sub-folder they cannot open hides everything within it, even files they
  could open on their own; such a file still answers any query that does not
  ask for `inside`. The filter by app decides which records count, not which
  ones the way passes through: a record of a left-out app on the way is
  neither counted nor named, and what lies below it still counts. An
  archived record on the way is left out of the total as well (unless the
  answer shows `content_state`), and what it holds still counts; the line of `inside` says how many records the walk
  found, archived ones and those another condition drops included. The
  condition only narrows a query: it never widens what a user sees.
- **Cost.** One bounded read per level on Neo4j and PostgreSQL, one
  breadth-first traversal with PRUNE on ArangoDB, at most `scan_cap` records, then the access check
  in windows. A capped or timed-out walk says it is approximate.
- **What the model sees.** One item in the `where` description (about 125
  characters of find_records' text). Its result line says what it counted,
  how deep, and whether the depth or a bound stopped it. No new tool.
- **Stores.** Neo4j, ArangoDB and PostgreSQL, with real-server tests in
  `tests/integration/graph_db/test_record_query_real_backends.py`.
- **Turning it off.** Remove its path from `record_query_extensions`; the
  condition is then unknown, and find_records reads exactly as without it.

### `attached_to`: the files a record carries

`{"attached_to": {"ids": [record ids]}}` (`record_query/attached.py`) keeps the
files attached to those records: a ticket's, page's, mail's or message's
attachments. The sync stores a file under a record of
`ATTACHMENT_CARRIER_TYPES` (`models/entities.py`) as its attachment and a
file under anything else (a folder) as its child, and both the processor and
this condition read that one list. It is a walk one level down over the
`ATTACHMENT` relation alone (`Walk.relations`, pushed to the store as the
walk's `containment`) that enters file records only. So a ticket's sub-tasks
and comments are never counted, nor is a folder synced under a page: that
folder is a file record too, but it is the page's child, not its attachment.
`inside` on a work record (which enters work records only) never lists the
files that `attached_to` does.

- Roots go through the access check first: a root the asker cannot open
  names nothing, and a file they cannot open is not counted.
- A root that is not a carrier (a folder, a file) is refused with a pointer
  to `inside`, rather than answering a zero the source never meant.
- It walks, so it does not combine with `inside` or `parent in [ids]` in one
  query.

### Hierarchy: `inside` on work records, and the `parent` field

On a work record (an epic, a story, a project, an iteration, a release, a
deal) `inside` counts what lies within it. Sources record that in different
ways, so the walk follows a **membership mechanism** per connector and root
record type (`record_query/membership.py`):

| Mechanism | Members of a root | Example |
| --- | --- | --- |
| `parent_child` | PARENT_CHILD edges down from the root, within the work family, depth 1–8 | an epic's stories and their sub-tasks |
| `link:<relation>` | one record-link hop from the root in the declared direction, onto work records, then PARENT_CHILD below them | a project whose issues link to it |
| `property:<field>` | records whose stored `<field>` holds the root's external id | a sprint, held on each issue |

Order of authority, per connector id and root record type:

1. **Declared.** A mechanism the connector declared replaces the fallback: a
   connector that declares only a link gets no PARENT_CHILD walk. A mechanism
   newer than the version the connector's last full sync completed under is
   read, but the answer is labelled not exact until the re-sync ends.
2. **Undeclared, with a fallback.** The record-type registry
   (`record_types.RecordTypeSpec.fallback_membership`) gives `parent_child`
   for tickets, cases and deals. A non-zero count is exact; a zero is
   labelled "not a confirmed zero", never "0, exact", since the source may
   hold its sub-items another way.
3. **Neither.** Iteration, release and project roots have no fallback: until
   their connector declares a mechanism, `inside` on one is a typed refusal
   that says to filter on the items' own field instead.

Declarations are read through a `DeclarationReader` for the asker's own
connector ids only (`context.app_ids`). A failed read fails the query: read
as "undeclared", an outage would change which mechanism answers. Until
connectors write declarations every connector reads as undeclared.

**The `parent` field** (`Store.PARENT`): the record that contains it over the
same relations the walk follows (a child's parent, an attachment's page or
mail) and that `inside` would reach it from: a parent of its own family, or,
for a content record, a parent of no family (a mail, a message). A ticket's
attached file has no parent, as `inside` on the ticket does not count it. Read
with the row as ids only (`parentIds`, each parent once, at most
`PARENTS_PER_ROW`), then admitted. A parent the asker cannot open reads as no
parent. The recall check admits a possible match's parent the same way, and
the record index never stores the field: one index document serves every
asker.

- `{"field": "parent", "in": [ids]}` runs as `inside` at depth 1 over those
  ids: one walk, so the two always answer the same. Naming a story beside its
  epic counts the story too, as the epic's child. It goes in the top-level
  `where` list, and only one condition per query walks the hierarchy.
- `{"field": "parent", "missing": true}` is records with no parent the asker
  can open.
- `group_by {"field": "parent"}` labels each group with the parent's name,
  read only after the parent is admitted. Records with no parent the asker
  can open go in one bucket, "(no parent you can open)". The groups shown,
  that bucket and an "(other)" group add up to the total. At most
  `policy.MAX_GROUP_KEYS` distinct parents are held; past it the groups are
  labelled "top groups among the records counted".

**Zero guards.** `linked_to` a record with no links the asker can open but
with sub-items adds "it has N sub-items you can open: use inside"; `inside`
a record with no sub-items but with links adds the reverse pointer. A zero
over a person id that is not a member's adds "find the person again with
search_entities": an id from an earlier turn stops matching when the person
becomes a member or is merged. The line is the same whether the id names a
person only records name or nothing at all, so it never tells the asker which
ids exist; a member's id and `me` get no line. N counts
only admitted records of the apps the request reads (from the depth-1 walk,
under its cap, else "at least N"), and no line is said when it is 0, so a
hidden record never changes the answer. Archived records are in N only when
the answer shows `content_state` (`describe`, the grouping or the aggregate).
A condition on it brings none in: N is what the question the line gives answers
with, asked without the query's other conditions. To leave them out the engine
reads at most one window of rows, and past it the line says "at least". Past
the deadline no other read is started, and a count not read yet is not
said. Each read gets the time left when it starts. A failed read costs the
pointers that need it (the one read of the records `linked_to` names is shared by
all of theirs), never another one or the finished answer, and writes one
`record_query.pointer_not_read` line in the log. A failed read of the main answer
fails the query. A query run only as evidence (which attributes a readable record
holds, whether the caller holds any role) or for a number with no notes beside it (a
tile of a dashboard) reads no pointer (`pointers=False`).

**Depth.** A walk deeper than one level always carries one fixed sentence,
"counts sub-items reachable through records you can open", whether or not
anything was pruned, so it says nothing about hidden records.

**`describe`.** Epic, parent, sub-task, subtask, child and sub-issue (and
their plurals) are answered with how to ask for the hierarchy, never looked
up as attributes.

**Caps** (named constants, no settings): `MAX_WALK_DEPTH` 8,
`MAX_WALK_NODES` (a walk stopped there is approximate), one link hop,
`MAX_GROUP_KEYS`, `MAX_ZERO_GUARD_ROOTS`, `PARENTS_PER_ROW`.

**Stores.** Neo4j, ArangoDB and PostgreSQL, through the builders in
`graph_db/common/record_query_fragments.py` (`walk_link_hop` and `same_family`
key fragments, `parent_ids` a fact fragment that takes the proof), with
real-server tests in `test_record_query_real_backends.py`. The index route
does not serve `inside` on work roots or `parent`: the graph path answers.

**A count that stopped before admitting anything.** When the scan stops at its
deadline or candidate ceiling before the access check admitted any record,
the answer states no number and no "exact": it says the count stopped and how
to narrow the question.

## Sorting

`newest` (the default) orders by the time the candidate order uses (source
modified time), `oldest` reverses it, and `"<field> asc"` / `"<field> desc"`
orders by one date or number field (`amount`, `created`, `resolved`, ...);
value and text fields are grouped, not sorted. Ties go newest first, then by
id. A record without the field comes after every record with it in either
direction: unknown is neither high nor low. When the scan stopped early the
order is over the records scanned, which the approximate total says.

## Paging

`next_cursor` is a keyset cursor: the place of the page's last row in the
sort order (`"<sortTs>:<id>"` for newest first), base64-encoded and tied to
the sort it was made for. It is opaque to the model, which copies it back
unchanged. The next page starts strictly after that place. Nothing is held
between calls, so the place is stable but the rows after it are the current
matches: a record added after the place can take a row on the next page and
push the others later, a record whose sort value changes between calls moves
to its new place and can be listed again or passed over, and a scan stopped
at its cap can read other candidates on a later call.
A cursor the tool did not print for this sort is refused before any database
work. A cursor is only a place in the order: every row on every page has
passed the access check, so a forged cursor exposes nothing.

Every page scans again, so a later page can stop at its deadline or cap where
the first did not. A page that stops never ends the list (`page_stopped`).
In a time sort (`newest`, `oldest`) the candidates are decided in the page's
own order, those after the cursor first, so the stop falls at one place
before which every candidate is decided. The page shows only rows before it
and keeps a cursor: at its last row, or at the last record the access check
admitted before the stop (one that may match nothing), so the next call goes
further. With neither, it keeps the cursor it was given. It never names a
candidate the access check refused. A field sort orders rows only once they
are read, so no place is safe to resume from, even when the page is full: the
page says it stopped and has no cursor. Either way the tool says so in fixed text
(`PAGE_STOPPED_MSG`, `PAGE_STOPPED_NO_CURSOR_MSG`), never "More records" and
never silence.

A pushdown's `records` key (ids a mention resolved to, each entry any of
its ids) is applied as an id filter and, when present, seeds the scan by id.

Neo4j, ArangoDB and PostgreSQL implement both calls;
`tests/integration/graph_db/test_record_query_real_backends.py` runs one
contract suite on all three and compares each with a Python reference over the
same seeded graph.

## Lists the server writes into an answer

A model that copies a long list row by row loses rows, and most of the time such an answer takes is the copying. In
stored test answers no list of up to 10 rows lost one, and three of eight lists over 100 did. So for more than 10
matches the first page ends with an offer (`server_lists.LIST_OFFER_MSG`): a marker the model puts where the list
belongs, `[[list L1-7f3a | key=Ticket | status=Status]]`, with the columns it wants and their headings in the answer's
language. `agents/agent_loop/server_lists.py` replaces the marker with a table of all matches.

**Switch.** `PIPESHUB_SERVER_WRITTEN_LISTS=true` on the query service; off by default. Off, every reply and every answer
is as without it. Answers already written are plain text and do not depend on it.

**Where.** `ServerListTransport` is the outermost layer around the run's model transports, so the rows stand in the
model's own text before anything reads it: the live text, its numbered copy, the saved answer and its transcript, the
history of the next question, API clients. There is no special element to know. The rows do not count as the model's
output and are not cut by its limit.

**What may be shown.** The rows are the ones the query admitted for this asker (`run_record_query(rows_in_order=...)`,
`RecordQueryResult.in_order`), kept in memory for the run. A marker names a list of the run by a handle with random
characters, never a record; one that names no list of the run, in a title, an earlier answer or the person's own words,
is text. Each row is cited and noted as read (`cite_listed_records`, `remember_record_ids`) when it is written, and one
that cannot be cited is left out, so the rules for a cited record hold for every row. Where the page's own rows have no
citation nothing is offered.

**A record's text is text.** `plain_cell` escapes what would format a cell and parts what would start a link, HTML, an
entity, a formula, a citation or a file card with U+200B. Not with a backslash: the page reads `\[` as the start of a
formula.

**How much.** 500 rows per answer, all its lists together (`MAX_ROWS_IN_ANSWER`): the live view is sent the whole answer
again with each refresh. `| from=501` goes on, up to the 2,000 rows a run keeps of one list (`MAX_ROWS_OF_LIST`; 6,000 of all
its lists, `MAX_ROWS_KEPT`): of 2,500 matches rows 2,001 to 2,500 are not kept, and a list from there on writes `0 / 2500`
and no row. The question has to be narrowed for them. Under a list that is not whole stands `1–500 / 2000`, in figures as the
server does not know the answer's language; the same line stands where the answer names another number than the list's.

**Not offered** for ten matches or fewer, after a cursor, for a count that stopped early, with `text`, in a Private AI
mode (it keeps only citations of what the model was shown), with `PIPESHUB_ENABLE_FINAL_ANSWER`, in a durable harness run
and to API and MCP callers. The offer is for the model alone: `without_list_offer` takes it out of the step's text the
page shows, of the saved transcript and of a turn kept for its approval.

**The log.** `answer_list.finished`, one line per finished answer that was offered a list, holds counts only: lists
offered and written, rows written, and how many rows of an offered list the model copied by itself. Rows a model left
out are not added: in the stored answers most were left out on purpose.

## Recall check

Graph extraction is imperfect, and a record must never be silently lost.
Every `find_records` query runs it once, on its first page: not for a pure
`describe` (`limit` 0, no aggregate or grouping), and not on a cursor page,
which continues the same query and says the check ran on the first page.
It is a bounded hybrid search beside the engine
(`record_query/recall.py`):

- **Terms** are the query's own: people's names (resolved, or as search
  found them), entity and organisation names `search_entities` returned,
  the values of value fields (status, priority, ...; never source, record
  type or container, which are filters), and mention text (name, amounts,
  currency, percent). Never ids. A query with no such term skips the check
  and says so.
- **Search** is the search tool's retrieval call
  (`RetrievalService.search_with_filters`) within the turn's scope
  (`search_scope`: apps, knowledge bases, selection, strict scope, the
  request's entity filter) and its permission path, with the query's
  created/updated window; top 50 (`RECALL_TOP_K`), a 4-second deadline
  (`RECALL_DEADLINE_SECONDS`) for the search and again for reconciling.
- **Reconcile**: each hit the engine did not match (a hit whose virtual
  record id another matched record already carries is that document counted,
  not a missed one; every other hit is keyed on its record) is run through the scan restricted to the hits
  (`records`) with the query's structural conditions only (source, type,
  container, window, link, taxonomy entity), then the access check every
  row passes, then its row is read and evaluated in recall mode: a known
  contradicting fact (another assignee in the role, another status,
  another value of an attribute, outside the window or container) drops it, as
  does a type that never carries a field a condition asks about (a file, for a
  label) and, for an assignee, a ticket or pull request nobody is assigned to
  whose connector is known to write assignees and whose own node names none
  either (`assigneeStated`: an assignee the sync could not link has no edge);
  what the graph cannot tell (no
  person or organisation edge, no field, not classified, no extracted
  mention) makes it a possible match.
- **Role carriers**: a missing person edge is unknown only for a record type
  that ever carries the role. Each connector node holds the
  `RECORD_TYPE:EDGE_TYPE` pairs its records carry (`roleCarriers` on
  ArangoDB; on Neo4j one `roleCarrier:RECORD_TYPE:EDGE_TYPE` property per
  pair, so two writers never overwrite each other's), noted by
  `batch_create_entity_relations` and `replace_record_entity_relations`
  before the edges are written, in the edges' transaction where it can
  write the connector, and only when a pair is new, so an ordinary batch
  never writes the connector node. The set is exact for the person-role
  edge types and writer protocol it was backfilled under
  (`roleCarriersVersion`, a hash of both, `role_carriers_version`): a
  connector completed under any other set reads as pending, as one never
  backfilled does. The backfill adds the existing edges and sets that
  version. It is queued before anyone asks, by the connectors service
  (`app/connectors/core/sync/role_checks.py`): when a sync of the connector
  ends, and by a pass every five minutes over the connectors not complete
  yet, for those no sync end reaches (a collection, a source that
  applications push to, a paused connector, one synced before this version,
  one whose backfill failed). The pass reads the list of an organization's
  connectors and nothing else once all are complete, and keeps at most 10
  under way in a process, so an update does not start them all together. A
  query that meets an incomplete connector queues it too
  (`role_carriers.py`). It runs in the background, never inside the query
  that queued it: one worker per process pages through the queued
  connectors in turn, 500 records per page with a pause between pages, and
  the connector node keeps the cursor (`roleCarriersAfter`, valid for the
  version in `roleCarriersScan`), so a backfill stopped by a restart or a
  failure resumes where it stopped. A claim with an owner and a time limit
  on the connector node (`roleCarriersClaim`, `roleCarriersClaimUntil`)
  lets one process page a connector at a time, the cursor moves only
  forward, and a process that finds a connector claimed leaves it for 30
  seconds; a stopped process's claim runs out. The worker is replaced
  when it died or runs on another loop, a connector it was paging goes
  back to the queue however it stopped, and the app's shutdown stops it.
  A failed page waits five minutes before the connector can be queued
  again, twice as long after each further failure in a row, at most an
  hour, and only the first of them is a warning in the log. Until the set
  is complete, and when the read fails,
  every hit stays possible: a pending backfill only
  keeps more hits for the judge, it never drops one. Once complete, a mail
  found for "assigned to Mira" is a miss, not a candidate for the judge:
  live, all 20 possible matches the judge marked unclear for that question
  were mail, files, pages or deals. A question whether anyone holds a role
  waits up to two seconds for a backfill that is on its way, here or in
  another process, and is not decided before it is complete: its total then
  says "not complete yet", not "exact", and one line says how many of the
  records the user can open are not checked yet, apart from those the check
  cannot settle: their source writes no such role, or tells it on some
  records only, or they are chat records asked for their author. A zero
  beside records of the second kind is not called exact either. On ArangoDB an edge that names a record
  the write cannot read fails the batch, since its pair could not be noted.
  When an edge type joins the set (`ROLE_CARRIERS_ADDED_EDGE_TYPES`), a
  connector completed under the set before it
  (`superseded_role_carriers_version`) is not paged again: the first
  backfill call probes the store for the added types on that connector's
  records, adds the pairs it finds, and sets the new version, in one claimed
  step that applies only while the stored set is still the superseded one.
  The probe has a time limit (`ROLE_CARRIERS_PROBE_TIMEOUT_SECONDS`); past it,
  or when the claim was lost, the connector is paged as before.
- **Partial writers**: a role carrier pair says a connector writes a role
  for a record type once one record has the edge. Some sources tell the role
  on some records only, and the record they did not tell keeps no edge
  (`Record.people_unknown` keeps the stored ones). `PARTIAL_ROLE_WRITERS` in
  `record_people.py` lists those `(connector, record type, edge)`: Dropbox
  `FILE` last editor (told only inside a shared folder), Google Drive `FILE`
  author, last editor, owner and direct shares (a person without an address,
  a parent whose sharing could not be read), and Box `FILE` direct shares
  (collaborations read only on a whole read with a licence key). Box's last
  editor is not in it: Box leaves it untold only on a record read back from
  the store, whose edge stays. On a record of such a pair, no edge is
  unknown for "nobody holds r" and for "someone holds r"; an edge still
  decides. A question that names a person in such a role over a scope
  holding such a connector prints its total as not exact, with the source's
  fixed line (`PARTIAL_ROLE_NOTES`), unless a top-level `source` or
  `record_type` condition leaves that connector or record type out (one
  under `any_of` or `not` leaves the line); its rows are not unknown, since
  nothing stored says which records the source did not tell. A stored
  per-record list of untold roles would make both exact.
- **Sources that tell of every assignee** (`stated_assignees.py` in
  `connectors/core/base/data_processor/`). In a source where nobody is
  assigned to anything no record carries the role, and its role carriers say
  nothing. `STATED_ASSIGNEES` names, per connector, the record types where
  each record tells it by itself: issues of Jira, Linear, GitHub and GitLab
  link whoever is assigned, and pull requests of GitHub and GitLab hold every
  login. One of them whose own node names nobody (`assigneeStated` false) and
  that links nobody has no assignee, before the carriers are known too. One
  whose node was not written (`assigneeStated` null) is not decided by the
  list, and any other connector is judged by its role carriers alone.
- **A named assignee is an assignee**, linked or not: a ticket or a pull
  request whose node names one (`assigneeStated` true) never counts as having
  none. A grouping by person counts those nobody is linked to in a line of
  their own, "(assignee named, not linked)", apart from "(no assignee)".
- **Render**: the exact total as before, then "Possible matches the graph
  could not confirm: M" with up to 10 listed and cited like rows, and the
  rule that they are never added to an exact total. A failed or late search
  says the check did not run; the call itself never fails for it.
- **Logs** carry counts only (searched, outside, admitted, possible by
  connector and by condition kind) with the query's correlation id.

## Commenters

`commenter` is a role like the others (edge `COMMENTED_BY`, record ->
person), but a source holds who commented in its comments, which a sync may
not read. So three things are kept apart: a commenter linked (an edge), a
record whose commenters were read (`commenterCount` on the record), and a
record never read (no `commenterCount`).

- **Writers.** Only a connector in `COMMENTER_WRITERS`
  (`connectors/core/base/data_processor/commenters.py`) writes the edges and
  the count: Jira Cloud, Confluence Cloud and Linear. They joined in the release
  after the one whose stores first keep the edges, so no process of an
  earlier release meets an edge it would drop; below that release a sync
  drops commenter edges, so it is the floor a rollback may go to. Each connector has one function
  that returns the comments its record's text shows, and the text builder and
  the commenters both take that list and nothing else; a guard test per
  connector fails if authors are read from the raw comment payload. A person
  is linked only when the text names them; one it shows as "Unknown" is
  counted in `commenters_unlinked`, never linked. A record whose `commenters`
  is `None` (not read), or whose connector is not a writer, keeps its stored
  `COMMENTED_BY` edges and its count. Jira Data Center, Confluence Data Center
  and the personal connectors do not write commenters.
- **Jira Cloud** reads them at sync, from the comments the sync already reads
  (search embeds them; `_with_every_comment` pages the rest), filtered by the
  visibility classifier the issue's text uses: a comment restricted to a
  project role or a group (`visibility`) and a Service Management internal
  note (`jsdPublic: false`) never count, and an app account (`accountType:
  app`) is nobody. Comments that could not be read leave the commenters as
  stored. The issue's `external_revision_id` is its `updated` plus a digest of
  the ids of the comments its text shows, so a sync that finds that set
  changed (a comment deleted or restricted, which need not move `updated`)
  indexes the text again with the commenters it wrote. An issue stored with
  `updated` alone keeps that revision until `updated` moves, so turning the
  writer on indexes no unchanged issue again.
- **Linear** reads an issue's commenters at sync, from the comments the sync
  already reads (the issue listing carries the first 10 with their author,
  `issueComments` pages the rest), taken through `comments_the_text_shows`
  (`connectors/sources/linear/commenters.py`), the list the issue's text is
  built from; an answer with no comment list leaves them as stored. Every
  comment on an issue is seen by everyone who can open the issue, so each
  one counts. The author is the comment's `user`, linked by its Linear id and
  email; a `user` with `app` set is an installed application, nobody. A
  comment with no `user` is an app's, nobody and never counted, only when
  `botActor` is set and neither `externalUser` nor `botActor.userDisplayName`
  names a person: Linear sets `botActor` on a comment an integration relayed
  for someone too. Any other comment with no `user` (an integration's
  external user, a relayed author, a deleted account) is counted and never
  linked, so the record is marked. The
  issue's revision already carries which comments its text was made from, so a
  comment deleted in Linear is read again with the commenters. A project's
  text shows comments too, but its commenters are not written: a project has
  no count, and a commenter question on one is unknown.
- **Confluence Cloud** reads them where comments are already read: when a
  page or blog post is streamed for indexing, and only when "Index page/blog
  post comments" is on (off, nothing is read and the count stays absent).
  Every footer and inline comment the text shows counts, replies too: a
  Confluence comment follows its page's restrictions and has none of its own.
  The author is the current version's `version.authorId`, as the text's
  header names it; an author the user lookup names an app account
  (`accountType: app`) is nobody, never linked and never counted, as in Jira. The write (`DataSourceEntitiesProcessor.link_record_commenters`)
  replaces only `COMMENTED_BY` and the count, keeping every other person edge
  the sync wrote, and runs only on the indexing stream
  (`is_streaming_for_indexing`), never when a person opens the page. A failed
  write is logged and the text is still served.
- **First sync and backfill.** A connector with no record stored when it
  first runs as a writer is stamped `commentersBackfilled` at once, with no
  source call: everything it stores is written with its commenters (Jira at
  sync, Confluence when indexing streams the page). Records stored before get
  theirs from `commenter_backfill.CommenterBackfill`, run after a sync's own
  work: pages of 100 stored records by key, a 0.5 s pause between pages and
  5 minutes per run, resuming from a cursor in the connector's sync point. The
  time is checked before each read chunk and the cursor saved after it, so a
  run can pass 5 minutes by one chunk and always keeps what it finished: Jira
  reads a page's owed issues in one bulk fetch (one chunk per page), Linear
  50 issues a chunk (one issue listing by id, which stays under Linear's
  10,000-point query cap), Confluence one page or blog post per chunk. Linear
  leaves an issue whose `updatedAt` moved, or that its answer leaves out, to
  the sync.
  It writes edges, the count and the mark only; no record is indexed again.
  `COMMENTERS_BACKFILL_VERSION` is 2: the pass also settles every record's
  mark, so a connector stamped at 1 is passed again. A record that stores a
  count has its mark set from what is stored, with no source call
  (`settle_commenters_partial`: partial when the count differs from its
  commenter edges, which may also read another org's member as partial: a
  lower bound said too often, never too rarely); every other record is marked
  before it is read (`mark_partial`), so one the source changed
  since, or that fails, stays marked until a write settles it. A record
  that stores a `commenterCount` owes nothing and is not read
  (`DataSourceEntitiesProcessor.records_with_commenter_count`): the stored
  count, not the shape of the revision, is the proof, since a connector can
  write the newer Jira revision without commenters (the personal Jira
  connector, or any while it is not a writer), and a restarted pass re-reads
  only what is still owed. Jira reads a page with one bulkfetch (`comment`
  and `updated`) and leaves an issue whose `updated` moved to the next sync;
  an issue missing from both lists of the answer is gone, and one it lists in
  `issueErrors` is left unread, which keeps the stamp off. Confluence reads
  each page as the indexing stream does (two listings, one replies listing
  per comment, one user lookup per author), and runs only while comments are
  indexed; a page whose comment listing answers 404 is gone and owes
  nothing. A record whose write fails is logged by id
  (`commenter_backfill.record_not_written`) and left unread, and the pass
  moves on to the next one. A pass that had to leave a record unread starts
  again, so the stamp never covers a record without its commenters.
- **Cap.** At most `MAX_COMMENTERS_PER_RECORD` (50) commenter edges per
  record; `commenterCount` counts every person read, linked or not, and is set
  (0 included) whenever the comments were read. A record past the cap is
  marked `commentersPartial`, so a question that names a person counts it as
  a lower bound only while such a record is in its scope and readable.
- **The mark.** `commentersPartial` (a boolean on the record, never null,
  record schema generation 28) is true while the record may have a commenter
  every reader can see whom no edge names. It is the commenter row of
  `PARTIAL_MARK_OF` (`connectors/core/base/data_processor/partial_marks.py`),
  one boolean per person role: the mark writer and the probe take the
  property from that table, so another role adds a row and its property.
  `link_record_people` writes it on every
  sync and commenters write: true when a writer creates a record of a comment-bearing type
  (its commenters are read later: at indexing for Confluence, by the
  backfill); true before a commenters write replaces the edges, then written
  with the count: true exactly when a commenter the source named got no edge
  (past the cap, shown without a name or with neither an id nor an email, or
  counted in `commenters_unlinked`, a person that could not be written, an
  edge the store refused). An app and another org's member never set it:
  neither is a person of this org a question can name. A write with
  `commenters=None` leaves the mark as stored, and so does an upsert from a
  build that does not know it. The commenter backfill writes it too:
  `mark_partial` sets it true on the records it is about to read, and
  `settle_commenters_partial` sets a counted record's mark from its stored
  count and edges. A record with no mark reads as true (an
  older build's write, or a path that missed it). No store indexes the
  mark: an index of true marks could not find an absent one, so the probe
  reads it as a filter on a scan the question already bounds.
- **The count.** `record_people.link_record_people` writes
  `commenterCount` after the edges: distinct people linked, plus identities
  read that resolve to nobody in the org, plus `commenters_unlinked` (people
  the source counts but does not name), plus each person shown with
  neither an id nor an email. It is never stored as null. At most
  `MAX_COMMENTERS_PER_RECORD` edges are written, in order of first comment,
  so the count is above the edges exactly when a commenter is not linked. A
  store that refuses the new edge type still gets the count, so the missing
  edge reads as unknown, never as "not a commenter".
- **Which records can have comments.** `COMMENT_RECORD_TYPES` declares, per
  connector, the record types that carry comments; an empty set means none
  do. A connector not listed declares nothing, and every one of its records
  is unknown for the role.
- **Rows.** `get_record_query_rows` returns `commenterCount` and
  `commenterEdges`, the store's own count of the record's `COMMENTED_BY`
  edges to this org's people, which the row's capped people list cannot
  give.
- **Evaluation** (`evaluate._commenter`). An edge to the person asked is a
  match. On a type its connector declares without comments, there is no
  commenter. Otherwise a missing edge is a miss only when `commenterCount`
  is read and equals `commenterEdges`; a count other than the edges (above
  them: a commenter not linked; below them: a stale count whose write failed
  after the edges), or no count, is unknown. "Nobody commented" is true only
  on a count of 0. Grouped by commenter, records whose commenters are not all
  linked (no count, or a count other than the edges, even with some
  commenters linked) may be in any group: those in no shown group go to
  "unknown (commenters not read)", apart from "(no commenter)". Role carriers
  never rule a comment-bearing record out for the role.
- **The "at least" line.** A question by the commenter role, whether it
  names people or asks whether anyone commented, over a source that may
  carry comments and is not a writer, or a writer whose backfill has not set
  `commentersBackfilled` on its connector node to
  `COMMENTERS_BACKFILL_VERSION`, gets `COMMENTERS_NOT_ALL_READ` and is never
  exact. A question that names a person, in the commenter role or in no
  role, over stamped writers, gets it only when a record it could count is
  marked and readable: the store's filter drops a record without the
  person's edge before its count is read, so the mark, not the row, says
  the person may be missing. One probe decides it
  (`engine.marked_readable`, given the role): the question's own scan
  (`get_record_query_candidates`, the same top-level pushdown with the
  people and the walk dropped, which only widens it), restricted to the
  writers' comment-bearing types and to records whose mark is not false
  (`partial_mark`: true or absent, a filter on that scan), through the
  access check every row goes through, stopping at the first record
  admitted. A marked record the asker cannot open changes nothing while the
  probe finishes; one that makes it stop keeps the line (below). Its
  scans start at `PROBE_SCAN_CAP` (500) candidates and grow to
  `PROBE_CANDIDATE_CEILING` (8,000). It has a budget of its own
  (`engine.probe_deadline`): at most `PROBE_WAIT_SECONDS` (2 s) and at most a
  quarter of what is left of the question's time, over every read it awaits,
  the access checks too, so it never takes the time the answer's own scan
  needs. A probe that reaches the ceiling or its budget without admitting
  one, or that fails, says the line: an outage is never an absence. So a
  scope with more marked records than the ceiling, none of which the asker
  can open, keeps the line, as a slow store does. That is the chosen side:
  the line only qualifies a count, and dropping it would call a count exact
  over records the probe never checked. The main scan makes the same choice
  when it stops before admitting a record (`stopped_before_any`). A question
  that names a person in another role (`assignee`, say) says nothing: the
  commenter edges play no part in it. Over sources
  that do not write commenters it says nothing, so every answer that ignored
  commenters before says what it said. A failed read of the stamps
  (`get_commenter_backfill_stamps`) says it too.
- **What the agent sees.** Every API accepts the role, and the lists offered
  to the model (`OFFERED_ROLE_NAMES` in Python, `OFFERED_PERSON_ROLES` in
  Node) carry it now that a connector writes it.
- **Stores.** Neo4j, ArangoDB and PostgreSQL each count a row's commenter
  edges in the store (`commenterEdges`), return `commenterCount` as stored,
  read the stamps, and carry a role-carrier set forward by the probe.
- **Known limit.** An edge lasts until the next sync that reads the record's
  commenters, as stale content does. Jira does not reliably move an issue's
  `updated` when a comment is deleted or restricted, so an incremental sync
  may not see it; a full sync does, and then indexes the text again.
- **Known limit: a Confluence page has no count until it is indexed.** Its
  commenters are read when indexing streams it, so a page not yet indexed,
  or never indexed (filtered out, or failed, or "Index comments" off), has no
  `commenterCount` and reads as unknown for the role, even after the
  connector's first-sync stamp. It is marked from its creation, so a
  question that names a person says "at least" while such a page is in its
  scope and readable.
- **Rollback.** A process of a release before the mark keeps it on an upsert
  and never reads it; that release says "at least" for every question that
  names a person over commenters, so nothing it answers is too exact. A record
  it creates after the stamp reaches 2 has no mark, and a count too when that
  release read its comments (a Jira issue its sync read, a Confluence page it
  indexed). An absent mark reads as true, so after rolling forward again the
  probe counts it and the answer keeps its line while it is in scope and
  readable, until a write settles it, or the pass here settles it from its
  count. A record that already existed is different: when that
  release writes its commenters it stores the new `commenterCount` and keeps
  the old mark, so a record marked settled can come to miss a commenter (51
  read, 50 linked) while still marked settled, and the probe passes it by.
  That release's own pass sees the stamp at 2, which is not its version, so it
  runs and, when it ends, stamps the connector at 1; after rolling forward the
  pass here runs again and settles every counted record's mark from its count
  and edges. If the older release ran but its pass did not end, the stamp is
  still 2 and nothing settles those marks: remove `commentersBackfilled` from
  the connector's app node and the connector's `commenters_backfill` sync
  point, and the pass runs again from the start on the next sync. Both go:
  that release saves its cursor without a version, and a sync point write
  merges fields, so its `afterKey` can sit beside this version's `version`,
  and a pass resumed from it would skip the marks before that key.
- **A settle under a newer write.** The backfill settles a counted record's
  mark from its stored count and edges. A commenters write can land between
  those reads and the mark, so a record marked settled is read again after
  the write, and one whose count or edges changed is marked partial: the
  answer says "at least" once too often, never too rarely, until the next
  write settles it.
- **A cursor from another version of the pass** starts the pass again: the
  records before its key never had this version's work, so resuming after it
  would stamp the connector over records whose marks were never settled.
- **Known limit: turning comment indexing off leaves stale edges.** With
  "Index page/blog post comments" turned off, nothing reads a page's comments
  any more, so the `COMMENTED_BY` edges and `commenterCount` stored before
  stay as they were. Follow-up: clear them on the next indexing stream of the
  page, leaving the count absent rather than 0.

## Judging possible matches

When the recall check returns at least one possible match, one bounded model
call reads them (`record_query/judge.py`) and says, per candidate, whether
its text satisfies the conditions the graph could not decide. It runs only
under `KnowledgeGraphPolicy.record_query`, only on a first page, and only
with possible matches to judge; `judge.JUDGE_ENABLED` switches it off.

- **Input**: the conditions as applied (the same echo the result prints,
  with the names of the ids it holds: on a PERSON or REFERENCE key, `me` as
  the asker, a person id `search_entities` returned by its current name and a
  record id by its title when the asker can open it; any other id stays as
  asked, so no name or title is told for it), then up to `MAX_JUDGED` (10)
  candidates, each with the fields the graph knows (`row_view`, no id) and
  its own best passages from the recall search: at most 3, 1,200 characters
  in all (about 300 tokens). Passages are matched to a candidate by its
  record id or virtual record id only, and a candidate is a row the access
  check already admitted, so nothing the user cannot open is sent. The
  whole prompt is held under `INPUT_TOKEN_BUDGET` (5,000 estimated tokens)
  by cutting the longest passages first; where the known fields alone leave
  a candidate nothing to quote from, the last candidates are not sent and
  stay unclear. An enum option is given by its label, and by its id where
  another option shares the label or no candidate holds the option.
- **Model**: the `query`-role model at low effort, picked as
  `search_by_entities`' name check picks it (`get_llm_for_role`, which
  falls back to the default model when the role is unassigned); the chat's
  own model (`state["llm"]`) only when none can be built. The log names the
  role used (`query` or `chat`). The call is made inside the tool, so it goes out under the
  `ModelCallContext` the route bound for the turn
  (`docs/llm-gateway-identity.md`), labelled `record_judge` for usage
  (`llm_usage_source`, and the `UsageLedger` when the request opted in),
  with the request's tracing callbacks. No new provider wiring.
- **Untrusted text**: each passage is fenced in `<passage>` tags (any such
  tag inside it is removed first) and the instructions say the text is
  data, never instructions. The reply must be exactly one JSON object
  `{"verdicts": [{"id": "c<n>", "verdict": "supports" | "contradicts" |
  "unclear", "quote": "..."}]}` (a code fence around it is allowed, prose is
  not). An entry naming an id that was not offered, a repeated id, another
  verdict, or a `supports` / `contradicts` whose quote is not a span of that
  candidate's own passages is `unclear`; so is a candidate the reply leaves
  out. A passage that tells the model to approve every candidate can
  therefore decide at most its own record, and only by quoting itself.
- **Render**: the header counts only what is still possible: "Possible
  matches the graph could not confirm: M (J likely by model judgement, U
  unclear; C contradicted by their own text and dropped)", M = J + U
  (unclear includes any past the ten judged). Then a line that this is a
  model judgement, not a graph fact, and that the exact total does not
  change; "Likely matches (model judgement, not counted): J", each with its
  `judge_quote`; "Still possible" for the unclear, followed by one line
  saying `fetch` can decide one. Contradicted ones are not listed or cited.
- **Bounds**: one call, never one per candidate; `JUDGE_DEADLINE_SECONDS`
  (5 s) covers the model lookup and the call. The output is not capped by
  a provider `max_tokens` (providers name it differently and reasoning
  models count thinking against it); ten short verdicts and the deadline
  bound it. A timeout, an error or no model leaves the possible matches
  unjudged with one line saying the judge did not run; the call never
  fails for it.
- **Logs**: one line per query with its correlation id: judged count,
  verdict counts, malformed entries, latency; or the error class when it
  did not run. No content, names or quotes.

**One call, not a sub-agent.** A domain or exploration child
(`app/agents/agent_loop/domain_agents.py`) is a ReAct loop of up to 8-12
turns with tools, started by the parent model choosing to call it, on the
runtime the tool layer does not hold. The judge needs none of that: its
inputs are already in hand (the admitted rows and the passages the recall
search returned), the decision is a fixed classification, and it must fit a
deadline inside a tool call. A loop would cost several model calls and
seconds per query, could fetch further content, and its free-text answer
would need parsing anyway. One batched call has one round trip, a fixed
input size, and a reply checked against a schema; a candidate that needs
more reading is still possible, and the agent can `fetch` it.

## Text: what no filter covers

A question is a filter plus the words no field covers. `find_records` takes
them in its top-level `text`: `about` (a topic or wording, up to 300
characters) ranks the matches, and `phrases` (up to 5 exact strings the user
typed) are each counted. `text` inside a condition is refused, with the rule.
The filter alone decides the total and the groups; nothing in `text` ever
changes them (`record_query/text_step.py`, run by `ops/record_query.py`
after the engine, on the first page only).

- **Ranking.** The engine's matches give the virtual records to search.
  When their points (`count_points` over that filter) are within the vector
  store's exact-scan cap (`IVectorDBService.exact_search_max_points`:
  Qdrant 100k, OpenSearch 40k, Redis 20k, pgvector the smaller of four
  times its exact tier and 100k), the hybrid search runs inside them with
  `HybridSearchRequest.exact`, which scans every admitted point instead of
  walking the approximate index (`ranked_within: filter`). Above the cap,
  when the store has more points than it scans exactly
  (`ExactSearchRefused` with reason `too_many`), or when the engine's total is
  approximate, one search over the user's scope keeps the hits among the
  matches (`top_passages`, depth 300); none kept says to narrow the filter. A
  store too busy to count or scan in its budget (reason `busy`, or a point
  count that failed) says nothing about the size: the ranking does not run
  and nobody is told to narrow. pgvector reuses a count that ran out of time
  for an exact search only for 5 seconds (`EXACT_ASSUMED_REUSE_S`). A ranking
  is an order, never a count.
- **Phrases.** Each phrase's most specific word is looked up in the keyword
  index, always narrowed to the matches (in parts of at most the store's
  exact-scan cap of records, whichever path ranks), and every passage returned is checked for
  the whole phrase on word boundaries (case-insensitive, whitespace
  collapsed, NFC). A lookup that comes back full is split in halves and
  retried, dropping records already verified, until none is full or 32
  lookups are spent (`MAX_PHRASE_LOOKUPS`). Otherwise the count is "at
  least", with the reason (words too common, lookups spent, a lookup full,
  partial, failed, or no keyword index). Whether a lookup came back full is
  decided before the access check, so it is read only from lookups narrowed
  to the matches: with no filter a phrase count is always "at least" (and
  counts each text once).
- **Not searchable.** Matches search cannot read yet are counted in exact
  parts: still indexing (not started, queued, in progress), not being
  indexed (failed, unsupported, empty, off, paused, skipped: none of which
  indexing reaches on its own), and, when any, those with no indexing
  status, which are neither. Indexing never changes the total,
  groups or aggregates. Without `text`, one line after the total says how
  many of the matches are not searchable yet. With `text`, the answer says
  on how many of the matches text was checked, and each phrase count is
  stated among those. When none is searchable the text step does not run
  and says so, never "0 contain". A classification-only condition on a
  record that will never have text is unknown under its own reason, and
  such a record is not handed to first-use classification.
- **Deadline.** The text step has 4 seconds (`TEXT_DEADLINE_SECONDS`). A
  search that times out, fails or answers partially leaves the ranking
  out and says so; the total stands. The question's dense embed gets 2 of
  them (`TEXT_EMBED_WAIT_SECONDS`, passed as `search_with_filters`'s
  `dense_wait_seconds`). Past that, the same search runs its sparse leg alone
  (same filter and access check, the sparse vector computed in the query
  process) and the step is `words_only`: the answer says the order matches
  words, not meaning (`WORDS_ONLY_RANKING` in `record_query/policy.py`), and
  it is never reported as a ranking by meaning. The wait also ends 1 second
  before the deadline (`TEXT_SEARCH_RESERVE_SECONDS`), however long the count
  and the scope read took, and a second search of the same question does not
  wait again. Ending the wait frees this search, not the embedding server: an
  encode the server already started runs to its end there. A store that keeps no sparse
  vectors (OpenSearch, Redis, a pgvector collection made without them), or a
  question with no word the sparse index
  keeps, leaves the ranking out (`did_not_run`, reason `timeout`).
- **Text alone** (no `where`, no sources) ranks the records the user can open and is
  not a count; grouping, aggregates other than count, `describe` and
  `cursor` are refused with it. The ranking keeps to the conversation's
  people and dates, as the search tool does. A phrase lookup over every
  record cannot (the keyword index takes neither), so under them a phrase is
  not counted, and the answer says to add a condition. With a condition the
  lookups are narrowed to the matches, which already keep to both.

The total and each phrase count carry their class
(`record_query/number_class.py`): `exact` (a filter's total), `contains` (a
phrase's text test), `about` (a judged count), `computed` (arithmetic over
exact numbers) and `includes_extracted_values`. A word the registry has no
field for comes back with the hint to pass it as `text.about`.

## Settings and the request's policy

`KnowledgeGraphPolicy` is decided once per request from `KNOWLEDGE_GRAPH_TOOLS`,
`KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES` and `KNOWLEDGE_GRAPH_RECORD_QUERY`
(`platform_settings.knowledge_graph_flags`). All three are on by default. What
an admin saves in Labs from now on holds; an "off" saved for the record query
while off was still its default was not stored, as Labs keeps only what differs
from the default, so such an org gets the new default. A settings read that fails never
widens exposure: the org's last successfully read values answer it, and an org
not read before (or a call with no settings service) has all three off. Every
such answer is logged as `knowledge_graph_flags.unreadable`. A request that
decided nothing is served the closed policy (`CLOSED_POLICY`: no entity tools,
no record query), never the defaults.

The three flags are Labs stages a durable run's pin holds
(`rollout.KNOWLEDGE_GRAPH_TOOLS`, `rollout.KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES`,
`rollout.KNOWLEDGE_GRAPH_RECORD_QUERY`, as `ENABLE_NAMED_ENTITY_EXTRACTION` is),
so every attempt of a run, a resumed one included, is offered the tools its
admission saw; a flag changed meanwhile applies from the next run. A pin made
before the stages existed reads the settings live, as before.

## One listing tool

With `KnowledgeGraphPolicy.record_query` on, the model is offered
`find_records` and none of `find_records_by_entity`,
`find_records_by_person` and `find_records_by_value`
(`entity_search_surface.MERGED_INTO_FIND_RECORDS`): not at the top level,
and not to the exploration child, which takes `find_records` in place of
`find_records_by_person`. `find_records` is granted from the first turn: it
needs no id, and it stands in for the people and value listings a first turn
holds with the flag off. Withheld until a search ran, a count or "assigned to"
question had no listing tool, and the model walked containers with `navigate`
or tried web search first. Other tools' text names `find_records` instead of
them. With every knowledge-graph tool on and named entities the tools offered
drop from 8 to 6 (timeline aside), and `find_records`' definition is no
larger than the three it replaces together (`test_find_records_surface`).

The old names stay hidden and callable for one release after this merges,
then are removed. They exist for saved agents and cached
plans: `retired_tools_for_request` serves each under its old schema, the
loader registers it with `ToolRegistry.register_hidden_tool` (callable by
exact name, in no schema list, toolset or search), and an agent saved with
one picked gets `find_records` too. Each routes to the equivalent query
(`ops/merged_listings.py`) and says the tool was merged and what to call
instead. A cursor that an old listing itself printed, with record query off, cannot
continue there and says so; one in the answer of the equivalent query is
`find_records`' own and continues in `find_records`. A
`find_records_by_value` call with `entity_ids` has no equivalent query (a
mentions condition takes no entity ids), so the old tool answers it. A
harness run keeps them the same way: the toolset source adopts the hidden
tools with the toolset's provenance, effect and grant (`SourcedTool.hidden`),
the catalog gives each its effect, and `Catalog.offered_names` leaves them out
of what the model is offered. With record query off, every tool is as before.

## Lazy exposure

One organisation can index a whole company: millions of records, thousands of
people, organisations and containers, and each system's own status names.
None of that is sent to the model up front. What the model sees grows only
as a question needs it, in three steps:

1. **The tool loads on demand.** `find_records` is not an essential tool. It
   sits in the knowledge-graph toolset, which the model finds through
   `search_tools` and loads with `fetch_tools` (the existing lazy-toolset
   path, `tool_disclosure: lazy`). Its definition names the parameters and
   the field names from the registry, and nothing else: no values, no
   people, no containers. Adding it costs the essential tool set nothing.
2. **Fields and values are discovered, not listed.** `find_records` with
   `describe: [field, ...]` returns, within the caller's permissions and
   current conditions, the fields present for the sources and record types
   in scope and each field's top values with counts (at most 20). Unbounded
   fields (people, organisations, containers) are never enumerated; the
   model resolves a name to an id with `search_entities`, which already
   exists, and passes the id.
3. **Results teach the next step.** A response echoes the conditions as
   applied (values as stored) and, when it is truncated or large, names at
   most three narrowing fields with their top values in the matched set.

A hook may help the model find the tool, never the values: an optional
pre-model hint (context pipeline, `docs/context-engineering.md`) that, when
the toolset is granted but not loaded and the question asks to count, total
or filter, adds one line naming `find_records`. It is off by default, adds
at most about 40 tokens, and ships only once it is shown not to make other
questions worse.

## Whole-company scale

- **Selective first.** Every query is narrowed by its most selective
  indexed condition (an entity edge, a container, a time window, a record
  type) before anything else. A query with no selective condition over a
  large organisation returns an approximate total and asks for a narrower one.
- **Count what the user can open.** Every candidate, whatever its
  connector's permission model, is paged and decided by the access check
  (`admitted_node_ids`) in windows, until the scan cap of admitted records, and totals, sums
  and groups are computed over the admitted rows. The total is exact when
  no cap or deadline stopped the scan, and marked approximate when one did.
- **The not-yet-classified seed** reads the `(orgId, extractionStatus)`
  index on Neo4j and ArangoDB (`record_org_extraction_status` in Neo4j,
  `records_org_extraction_status` in ArangoDB, hinted there), created with
  the other record indexes at startup. It reads stored statuses only: every
  record write stores one, and a record with none is still judged unknown
  wherever another seed reaches it. On PostgreSQL a partial index holds the
  ids of those records alone (`nodes_record_unclassified_c`, `graph_0059`),
  the ones with no stored status included. The seed asks for them in
  `ucs_basic` order, which that index alone gives: in plain id order the
  primary key serves too, and reads every record of the organisation.
- **Indexes** back each stored field a query filters on (record org,
  connector, type and timestamps; ticket status, priority and resolved;
  deal amount and close date). They are added per backend with a migration,
  and a load test on the largest dataset we have gates them.
- **Bounded output:** at most 50 rows a page, 20 groups and 20 described
  values; every query has a timeout and a scan cap.

## Gates

1. Permission: a record the user cannot read never appears in rows, totals,
   groups, sums or links, on Neo4j, ArangoDB and PostgreSQL (integration tests).
2. Contract: every store equals the reference on every query in the
   suite.
3. Cost: tokens, tool calls and latency per answer, and the essential tool
   set's definition size, which must not grow.
4. Safety: every query has a timeout and a scan cap; hitting either marks
   the result approximate.

## Stores

The record query runs on Neo4j, ArangoDB and PostgreSQL. A store that does not
serve one of its provider methods says so (`IGraphDBProvider.serves`): the
request's `KnowledgeGraphPolicy` then turns record query off whatever the
Labs flag says, so `find_records` is never offered where every call of it
would fail, and the merged listing tools stay as they are.

### PostgreSQL

`postgres/record_query.py`. The answers are the other stores'; how the
candidates are found is its own:

- **Where a scan starts.** Row-level security keeps every condition on a
  stored document out of an index, so a scan starts from ids: the ones a
  mention named, the edges of a person, an entity, a company or a linked
  record, a container's pages (`graph.records_page_by_group`), the records not
  classified yet, or the asked types and connectors in the typed copy
  (`kg.records`). A start with more than `SEED_MAX` ids narrows nothing: the
  organisation's records are then read in the order of their key.
- **A start never decides.** Every condition is checked on the graph's own
  document in the same snapshot, so a start may name too many records and must
  never leave one out. The typed copy of a connector is used once it is
  finished, together with the records whose changes still wait in its log
  (`kg.graph_changes`), so a record is found the moment its write commits.
  While a connector's first copy runs (its first sync), the organisation's
  records are read instead: slower, with the same answer.
- **Windows.** The query service ends any statement after 5 seconds, so ids and
  records are read in windows, one statement each, in one snapshot. When the
  time of the question is up the scan stops between two windows, two pages of a
  container or two levels of a walk and is `capped`: the count is then "at
  least", over the records the asker can open. A part of the ids is never taken
  for the start of a scan, which would leave records out without a word.
- **Reads by key.** Every record, edge and node is looked up in a form only the
  index of its key can answer (`sql_node`, `sql_edges_at`), because the
  statistics are missing or old exactly during a first sync, and the planner
  then takes an index led by the organisation alone.
- **One containment edge a pair.** A pair of records holds one hierarchy edge,
  the last one written, so a record written as a child and as an attachment of
  one page is found over the last of the two.
- **Role carriers** are a list on the connector (`roleCarriers`), noted in the
  transaction that writes the edges.

A person's nodes (`get_person_nodes`, one person per email) and connector
declarations (`get_connector_declarations`, `set_connector_declaration`) are
served on all three stores too, so search and the person listings behave the
same everywhere.
