# Dashboards (`app/modules/dashboards`) — agent guide

This folder reads the definition of a dashboard and answers its tiles for one person, now: numbers, tables, bars and lines over the records that person can open. Read it before you change what a tile may say, how long an answer takes, what a definition can hold, or the record query's result (`app/modules/retrieval/record_query/`), which these rules read. Dashboards are not served yet: `availability.DASHBOARDS_AVAILABLE` is off. Where it is on, an organisation still needs its own flag, `ENABLE_DASHBOARDS`; without both (`dashboards_on`) the routes answer as an unknown address.

What the record query itself does is in [docs/record-query.md](../../../../../docs/record-query.md). Store tests are in the [graph guide](../../services/graph_db/AGENTS.md), test rules in the [tests guide](../../../tests/AGENTS.md).

## How it fits

```mermaid
flowchart LR
  Route["api/routes/dashboard_tiles.py"] --> Ev["evaluator.py"]
  Route --> V["viewer.py<br/>who looks, read once"]
  Ev --> L["limits.py<br/>shared leases"]
  Ev --> P["plan.py<br/>tiles to runs"] --> S["source.py<br/>RecordsSource"] --> Q["run_record_query"]
  Ev --> D["describe.py<br/>names of keys"]
  Q --> R["result.py<br/>what may be claimed"] --> Ev
```

A request carries the definition. It says what to count and nothing about who counts: that is the token's person, or a run's.

## Files

| File | What it does |
| --- | --- |
| `contract.py`, `generated/` | Reads a definition (`contracts/dashboards/`): `check_draft` and `check_stored` refuse, `read_stored` leaves unknown tiles out |
| `plan.py` | `plan_runs`: the fewest runs that answer the tiles; `to_record_query`: one run as the record query takes it |
| `words.py` | The sentence of a tile, written from the definition, as parts with their kind |
| `viewer.py` | `Viewer`: person, access, policy, connected app's limit, sample data, clock, zone |
| `source.py` | `TileSource`, and `RecordsSource` over `run_record_query`; the row of a table |
| `result.py` | `tile_result`: how a run ended and who looks, to a status, a reason and a value or none |
| `describe.py` | The names of the keys a definition holds, as one viewer may see them |
| `evaluator.py` | `answer`, `answer_description`: puts an answer together and decides when it is sent |
| `limits.py` | Every number of time and count, and the leases that hold them over all processes |
| `report.py` | `make_report`: the answer of one moment kept as an artifact, with the ids of all it was made from |
| `opened.py` | `open_report`: a stored report as one person is shown it now, with the names they may see |

## Rules

**`result.py` decides, and it is one pure function over every combination.** The first row that fits decides:

| When | Status, reason | Value |
| --- | --- | --- |
| switched off, a key was taken out of the query (`needs_repair`), people not allowed, the store cannot answer, a limit to folders, a whole source and a container in one condition, an unknown part | unsupported | none |
| what the person may open could not be read | failed, `unavailable` | none |
| the query names another person, or no container or parent it names is shown to the viewer, and nothing was found, whatever the run did | partial, `nothing_visible`; `unfinished` where the list of what they may open was itself cut | none |
| the run gave no result | failed, `too_slow`, `unavailable`, `too_broad` | none |
| zero, and candidates were left | partial, `unfinished` | none |
| zero, and records could not be judged, a source does not tell everybody who holds the role, or the zero is not settled | partial, `undecided` | none |
| zero of "mine", and the person holds no role anywhere; or that is not known | partial, `no_account_matched`; `unfinished` | none |
| zero | ok | 0 for a count or a sum, else none ("no values") |
| found some, not all decided or judged, or a source does not tell everybody who holds the role: a line | partial, `unfinished` | none, a lower bound |
| the same: a count, bars, rows | partial, `at_least` | what was found |
| the same: a sum, average, smallest, largest | partial, `unfinished` or `undecided` | none, a lower bound |
| a line that met more months than can be held, so the latest may be missing | partial, `unfinished` | none, a lower bound; not even that while the source is read again |
| all decided, the source being read again | partial, `source_unsettled`; `undecided` when no match holds the number | yes; none |
| all decided | ok | yes; none where no match holds the number |

`tests/unit/modules/dashboards/test_tile_result.py` holds this table. Change both, or neither.

**Nothing found under a key says one thing, at one time.** A query that names a person, a container or a parent by its key comes alone in its request. When it finds nothing the viewer can open, the answer holds no more than its reason and its sentence, and is sent `KEYED_SECONDS` after the request began, whatever the run did. An answer that found something is sent when it is ready, but at that time too when the query also names a place the viewer is not shown. Put nothing beside `nothing_visible` that says how the run went (a count, the apps read, an error), and do nothing after the last sleep in `_Page.made`.

**A key that is hidden and one that does not exist take one path.** A container or parent the viewer is not shown is taken out of the question before the record query is asked (`plan.without_places`), alone or beside others, so naming it finds nothing more. What the tile then says is about the rest and says it plainly: slow is slow, none is 0. Only without any rest is there nothing to run, and nothing the person can open. `describe.py` makes the same reads for both and gives no name for both. Do not add a branch that knows which it was, not in a log line either. Whether a container is shown is for the access check to say (`admitted_node_ids`): `EntityAccessContext.record_group_ids` leaves out the containers of an app that opens as a whole.

**A query that lost a key never runs.** A copy, and an owner who takes out what they cannot open, leave `removed: true` where the keys were (`contract.lost_a_key`). Without them the query would count something else, and under `not` more than before, so each tile of it is `needs_repair` for whoever asks. `describe` still says its sentence, with "something that was taken out" in it.

**A place in the limits is kept until the answer was sent.** `Answer.sent` gives it back, as the response's background task, so that a request beside it is treated alike whatever the run did. Taking it is a part of the answer's time (`evaluator._taken`), and a claim that fails or is given up gives back all it took, also what the store took without answering (`Limits._hold` notes a claim before it asks).

**A collection is an app, not a container.** So is any other source as a whole. An id of one that the viewer can open (`EntityAccessContext.app_ids`, `app_names`) counts what lies in it: `source.py` hands it to the record query as its limit to apps (`plan.named_apps`). An app they cannot open goes the way of every id that names nothing. A condition that names an app and a container, both shown to this viewer, is two questions: the tile says `collection_and_folder`, and a draft is refused (`misplaced`). Both depend on who looks, so the contract cannot say it.

**An outage is not a zero, and not "nothing you can open" for the viewer's own access.** `Viewer.context` is None, `RunOutcome("failed")` or `NamesUnread`: none of them reads as absence. With `NamesUnread` nothing is run, since which places take part is not known. Where another person is named, an outage of that one run does read as nothing, on purpose.

**A person who is shown and has no name to show is not the same as one who is not shown.** Some sources send an address as the name, and of somebody outside the organisation it is shown nowhere, nor of a member while emails are hidden (`person_identity.name_of`). Their name is then empty, never None: the sentence says "a person" for both, but None would have a copy take them out and the owner's page ask for a repair. Two such people stay two bars: live by the notes of `labels_for`, in a report by their place.

**A search for people that failed is said, but only by what fails for everybody.** `describe` is what a copy goes by, and "no name" would take somebody out whom the person can see. So it raises `NamesUnread` when the accounts of a key could not be read, or when the same look for the viewer's own account, made beside it, fails. The records a person stands on are read only for somebody who exists: a failure of that look alone is tried once more and then reads as not shown, or an outage would tell a hidden person from none. A late answer still reads as not shown.

**A `Viewer` is made by `of_request` or `of_run`, once for each answer, and never kept.** Neither takes anything from a body. A setting that cannot be read (sample data, a limit) stops the answer, it is not skipped: a number shows nobody what is in it.

**A read that fails raises.** Before you call a function that reads for somebody else too, look at what it gives when the store is down. Several give an empty list, which is right for a search and a wrong number here; ask them for the error (`raise_on_error=True`), or add that form, as `excluded_demo_connector_ids` has it. `test_outage.py` fails every read of the store in turn, but only as this suite's store fails: teach it the lenient form of a new read.

**A cold store is slow once, not for good.** An answer has 3 or 8 seconds, and Neo4j without a plan can need longer for one statement. What an answer waits for must be a read that the store plans behind a caller who gave up; see the [graph guide](../../services/graph_db/AGENTS.md).

**One clock reading an answer.** `Viewer.now_ms` is the only one; every relative date and every tile reads it.

**One odd record costs its own value.** `source._Rows` leaves out numbers and dates that no source should have sent (not a number, infinite, beyond any calendar) before the record query sees them.

**The engine is called as it is.** No limit of the record query is repaired here, and no record is counted from rows. A count made from rows would have to go through `split_archived`.

**All runs of a page start in `_Page._run_all`.** Work that tiles can share belongs there. Each waits for `limits.a_turn`, one of the few a worker has for everybody's dashboards, inside the time of its own answer: without one, or with one that comes too late to count anything, its tile is `too_slow`. Whatever else asks the record query for a dashboard takes a turn too. People stand in the line for them, not runs: one person holds three at most (`RUNS_OF_A_PERSON`), and whoever got one goes to the end. Chat has a gate of its own (`api/middlewares/turn_gate.py`).

**What an answer begins ends with it.** Work goes through `_Page._begin` or `_in_time`, so that an answer nobody waits for any more gives its turns and its connections back.

**The limits are the server's, not the page's.** `followUp` and `askedByPerson` come from a body that anyone may write, so `Limits.more_time` and `Limits.again` count them. Past their number the request is answered as one without them, never refused.

**`plan.py` and `words.py` change together.** What is asked and the sentence that says it are one promise (`test_plan_and_words.py`).

**What silences a query names all that limits the count.** `evaluator._what` holds the person, the apps, the scopes, the zone, the day there, the first day of the week and the question. Leave one out, and a limited run silences the person's own page, or yesterday's answer today's. An outage, or a run that had no turn, begins no silence. Only a query that names another person is ever silenced.

**A tool that answers a model from here hands it no text of a record.** It reads `tiles[]` by name, so a new reason needs words there too. A source it wraps notes every matched id for the answer's label.

**A report says nothing that no source of it stands for.** Who may open one is for the artifact registry to decide (`artifact_registry/source_access.py`), by the list `report.py` gives it; there is no second decision here. So whatever a report shows is about a record on that list: a matched one, or a record or container its sentence names. Before you keep one more part of an answer (`report._KEPT`), ask which record it speaks of: the counts of records that lack a field, are archived or could not be judged, and the apps that were read, speak of records nobody checks for the reader. A tile that is empty, incomplete or failed makes the whole report its maker's alone, with the reason; so does one whose run did not name every record it counted (`RecordsRead.says_of`, asked once every run has ended: the sources of the other tiles are not its own), and one that asks whether records have a parent without naming it, since that parent is no source. `test_report_sources.py` takes every record that is no source out of the world and makes the report again: it must be the same.

**A name of a place gets into a report by `report._Told.name` alone,** which makes the thing a source as it gives the name. Whatever the name is: "something without a name" still says that there is such a thing.

**A report holds no name and no email of a person, the maker's included:** only their id, by `report._Told.person`. Whoever opens it is shown the names they may see then, by the rule of the live tile (`describe.with_people`), so an erase, a new name or `HIDE_EMAIL` needs no sweep of stored reports; an id that names nobody they are shown reads "a person". What a member typed, and what a record holds, stays as it is. An id is kept only where every counted record holds the person (`describe.names_person`), and each bar says by its tile's `group_by` that its keys are people. Of somebody with several nodes it is the member's own (`describe.ids_to_keep`): the erase of a member takes that node and leaves the outsider they once were. `people` lists every id of a report once. When two outsiders are merged into one node (`people_merge_job.py`, off today), the id of the one that went reads "a person"; that list is what a repair would go by.

**A stored report is read by `report.read_report` alone,** which refuses a `schemaVersion` it does not know. A report is never written again, so a new shape is a new version, and the file of the old one in `tests/unit/modules/dashboards/stored_reports/` stays as it is, with what it is opened as beside it (`.opened.json`), which the page's own test draws.

**A report speaks to more people than its maker.** So its sentences say whom it was counted for: `tile_words` takes the maker as its asker, a word of the kind `maker`, never "you". A new sentence that means whoever looks goes through `words._about`. What the maker typed (titles, texts, filter values) is kept as typed.

**A report is written whole or not at all.** `_stored` writes in a task of its own, so that a closed page can't stop it between the file and the graph, and takes back what nobody waits for any more; `VersionManager.create` takes back what it wrote when a write fails. What can't be taken back must be where an erase finds it.

**A report always keeps the ids of all its sources**, also past the number up to which it may be shared, and one with more than `MOST_SOURCES` is not made: the deletion of a record finds what was made from it by these ids alone. They are written with the artifact, not after it.

**A report is opened in one order: the read check, then the file, then the names** (`opened.open_report`, behind `api/routes/dashboard_reports.py`). Only what kind of artifact it is was looked at before the registry gave it, and any other kind reads as not there. A report holds ids of people and no names; they are looked up for the person who opens it, by the rule of a live tile and never for the maker, so two readers can be shown different names. An id that finds no name and one of somebody they can't see read the same; a look-up that failed, or that did not happen because names or record queries are switched off, is said as that (`namesUnread`), never as "a person". A format this build does not know is refused, not shown in part. Only somebody it was given to is told that it is closed; for everybody else it was never there. Whether dashboards are on is not asked here.

**What a deletion can't reach is taken by the daily clean-up** (`services/janitor/tasks/dashboard_reports.py`): a report with a source that is gone, though nobody told of its deletion, and what a broken-off making left: a file in `REPORTS_FOLDER` that no record names, or a report nobody was given. A graph can hold less than there is, after an older copy was put back or a move left a record out, and what goes is gone for good. So a thing goes only when two runs at least a day apart found it gone for the same reason; when it was first seen is in the task's state. A run that finds more than two and more than a tenth of an organisation's reports gone takes none and logs the error `janitor.dashboard_reports_too_many_gone`. Two are no large share, so while the graph holds none of the organisation's reports, their records, containers, apps, people, permissions on records or records that are no artifact, a run takes nothing and logs `janitor.dashboard_reports_graph_lacks`. Where a kind is truly gone a stray file stays for good: kept too long is right, removed wrongly is not. Only what nobody can open goes: a report whose maker was removed stays while anybody else is given it. A look-up that failed removes nothing, and a source in the trash or closed to somebody is not gone. It works on Neo4j and PostgreSQL; on any other graph store it reads and removes nothing, and says so once (`janitor.dashboard_reports_not_on_this_store`). It is a dry run until `dataRetention.tasks.dashboardReports.dryRun` is false: until then such a report keeps its content, and nobody can open it. What was seen in a dry run does not count for the first run that takes.

**Logs hold codes and counts.** Never a title, a value, a query's name, a refusal's path or a key: `test_logs.py` looks for them at DEBUG. Nor how long a query with a key took or how much it read, in a field or by the moment a line is written: `_Page._tell` writes the lines of an answer after its wait, the record query leaves its closing line out (`closing_line`), the stores their slow statements (`slow_queries_untold`) and the request its duration (`leave_out_duration`). At DEBUG the record query still says both: the query service is not run at DEBUG where dashboards are on.

## Decisions

- **A key the viewer was not shown gets one answer, and how its run ended is no part of it.** The price: a real outage of such a run reads as "nothing here that you can open".
- **An answer after a tool that counts for a model is the asker's alone.** Its text can tell what no list of records stands for: a zero, a title, a filter value. So `actions/dashboards/tools.py` marks the list of what the turn read as not whole, first thing in each call, both tools are `PERSONAL` in `privacy/tool_class.py` and unknown to `harness/labels.py`, and Node hides such an answer by its steps, whatever the lists say (`holdsDashboard`). Only a record named in the words is put on the list a deletion reads. A container is not: whatever looks for deleted records takes an id that is no record for one that is gone.
- **A turn about an open dashboard is told what it says by Node, and says which one it is by itself.** `actions/dashboards/attached.py` gives the model the definition as data, whole or not at all, and never its id or version: `dashboards__propose` adds both from the request, so a model cannot name another dashboard or a later version. A model that was not told what the dashboard says proposes a new one, for a save would replace what nobody looked at. A tile may carry an id only if that dashboard gave it. The answer is the asker's alone from the first word, tool or none.
- **A line that was not counted to its end is not drawn.** Missing records look like a fall.
- **A sum over nothing is 0, an average of nothing is no value.** The record query gives no value for either; only `result.py` writes the 0.
- **Eight runs at a time for everybody on one worker, three of one person.** Its event loop runs short long before its connections to the store do, and chat and search live on it too. Fifty people who opened a page of six tiles in the same second, over 1,000 tickets, got 20 to 54 of their 300 tiles counted in time with 8 turns, and no more with 24 or without a limit; a chat's reads beside them took up to 1.4 seconds at 8 (p95), 2.6 at 24 and 9.6 without a limit. One page alone takes the same time with and without the limit of three. Measure again with `tests/perf/dashboards/many_people.py` before you change the number.
- **Four answers at a time for one person, each with four runs.** An open page asks for the queries without keys, for two with keys and for the slow tiles again: that is four.
- **A page mark is bound to person, dashboard, tile, sort and query,** sealed with `retrieval/listing_cursor.CursorSealer`, the one helper for that.
- **A report is one version: never edited, refreshed, copied or given a signed link.** Another moment is another report. Its maker is held to what a reader is: once they can't open one of its records, it is closed to them too.
- **People are looked up when a report is opened, not stored with it.** Names in the file would outlive an erase, or every erase would have to find and write again the reports of everybody else. A person as a source would close every report that counted them.
- **A report's name holds the time and not the dashboard's title.** An artifact's name is told in lists, notices and logs, its content only to whoever may open it.
- **A share with one person who can't open everything reaches nobody,** and only the maker is told (`artifact_registry/sharing.py`). Sent to them, a report that does not open would tell them that such records exist.
- **A deleted source and a closed one get the same answers, for the maker too.** Of any other file its owner is told that its source was deleted. Here that would tell somebody who lost a record what became of it (`artifact_registry/source_access.py`).
- **While dashboards are off no report is made, and those there are stay readable.**
- **No cache.** A stored answer would need a key of everything `Viewer` holds and of `keep_latest_months`, which is in no dump of the query.
- **Rows of a table are read again under a check of their own.** The record query's rows hold a due date only where the question reads it.

## Changing this code

### Adding a kind of tile or a part of the contract

- [ ] Follow `contracts/dashboards/`: the schema, both readers, a vector.
- [ ] `plan.py`, `words.py`, `result.py`, `evaluator._tile`, and a shape in `test_tile_result.TILES`.
- [ ] The reference (`tests/unit/modules/retrieval/record_query_reference/tiles.py`) says it on its own, without `app/`.

### Adding a kind of source

- [ ] Implement `TileSource`. Its outcome says everything `RunOutcome` does, `reach_cut` included; it never raises for a store that is down.

### Adding a part to a tile's answer

- [ ] Decide whether a report keeps it (`report._KEPT`), by the rule above.

### Changing the record query's result

- [ ] Run the tests below: the generated worlds are compared on every pull request.

### Removing a reason, a status or a field of an answer

- [ ] The page and the agent's tools read them by name; a stored definition outlives a release, an answer does not.

## Tests

From `backend/python` with the venv active:

```bash
pytest tests/unit/modules/dashboards tests/unit/api/routes/test_dashboard_tiles.py
DASHBOARD_WORLDS=10000 pytest tests/unit/modules/dashboards/test_tiles_against_reference.py -n logical --dist load
pytest tests/integration/graph_db/test_dashboard_tiles_real_backends.py -m integration   # needs the graph stores
pytest tests/integration/graph_db/test_report_access_real_backends.py -m integration     # the same, and the artifact registry
pytest tests/integration/graph_db/test_report_clean_up_real_backends.py -m integration   # the daily clean-up of reports, on Neo4j and PostgreSQL
```

`tests/unit/modules/dashboards/served.py` answers a tile as the service does, over a world held in memory and on a clock that takes no time. Wait on that clock, never on the host's.

## Keeping this file true

Update this file in the same PR when you change a rule, a decision, the table, a file name or a checklist here. Cite files and symbols, not line numbers.
