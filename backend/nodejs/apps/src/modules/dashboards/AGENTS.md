# Dashboards — agent guide

This module serves the dashboards people save (`/api/v1/dashboards`): keeping them, opening them, and asking the query service what their tiles show. Read this before you add a route here, change what a dashboard answers, or call the query service's tile routes.

Rules shared by every Node module are in [../AGENTS.md](../AGENTS.md). The store is `libs/repositories/dashboard/` ([README](../../libs/repositories/README.md)). The contract of a definition is [contracts/dashboards](../../../../../../contracts/dashboards). What happens to dashboards when a person leaves is in [user_management/AGENTS.md](../user_management/AGENTS.md).

## How it fits

```mermaid
flowchart LR
  App["app.ts<br/>whenDashboardsAreOn"] --> R["routes/<br/>sign-in, app session, person, scopes"]
  R --> C["controller/"]
  C --> Repo[("getDashboardRepository()")]
  C --> T["services/tile-service.ts"]
  T -->|"the person's own token"| Q["Query service<br/>/api/v1/dashboard-tiles"]
  C --> S["services/report-service.ts"]
  A["../artifacts<br/>GET /:artifactId/report"] --> S
  S -->|"the person's own token"| Q2["Query service<br/>/api/v1/dashboard-reports"]
```

## Files

| File                                       | What it does                                                                      |
| ------------------------------------------ | --------------------------------------------------------------------------------- |
| `availability.ts`, `feature.ts`            | The constant of the build, the organisation's flag, and the mount that needs both |
| `routes/dashboards.routes.ts`              | Every route with its checks                                                       |
| `middlewares/require-person.middleware.ts` | `requirePerson`: a live member of the token's organisation, read at each request  |
| `middlewares/attach-dashboard.middleware.ts` | "Edit in chat": the dashboard a turn of the assistant's chat is about, read for its owner |
| `controller/dashboards.controller.ts`      | The handlers, the answers, the audit lines                                        |
| `services/copying.ts`                      | A copy, made while the right to open what it was made of is held                  |
| `services/sharing.ts`                      | Shares with live members only, held until the share is written                    |
| `consent.ts`, `services/audience.ts`       | What a change shows readers, and the question to the owner with the new words      |
| `reader-form.ts`                           | A dashboard as somebody it is shared with is given it                             |
| `services/key-sight.ts`                    | Whether somebody can see what a definition names, and the definition without what they cannot |
| `principals.ts`                            | What a dashboard can be shared with that stands for one person                    |
| `services/tile-service.ts`                 | The only client of the query service's tile routes                                |
| `services/report-service.ts`               | The only client of the query service's report routes: make one, open one           |
| `services/proposal-origin.ts`              | Whether an answer had suggested a saved dashboard to the same person, for the audit line alone |
| `refusals.ts`                              | What a refusal tells the client and keeps out of the log                          |
| `contract/reader.ts`                       | Reads a definition: `checkStored` before it is stored, `readStored` after         |

## Rules

**A dashboard holds what to count, never what was counted.**
No result is stored, cached or logged. Every answer, a refusal too, carries `Cache-Control: no-store`, and each question goes to the query service again. A body the app cannot read is refused before the router, so `noStoreForRefusedBodies` stands behind the app's body parsers. Pinned by `results.test.ts` ("keeps no answer itself", "no answer may be kept") and `app.test.ts`.

**A report is a file, and is opened as one.**
`POST /:dashboardId/snapshots` makes it, as a write of a person in the app. Whoever may open the dashboard may make one, somebody it is shared with too: it is counted as them and is theirs, and a refusal reaches a reader as its code alone. It is opened at `GET /artifacts/:artifactId/report`, outside the switch: a report that was made stays readable while dashboards are off. The stored file holds ids of people; the names in that answer are the reader's own to see, so it is no more kept or logged than the answer of a tile. Making one is never sent twice: a second try could make a second report. Pinned by `reports.test.ts`.

**Everything is counted as the person who asks.**
`TileService` passes the request's own token on and nothing else says who is asking. For a session of the app, `AIServiceCommand` sends the run's copy of it: the same person, organisation and lifetime, signed by Node. That copy is the only token of Node's that the tile routes get. Never call them with a service's token or one made for somebody else, and never take a definition, a person or an organisation from the body of `/results`.

**Only a person in the app writes.**
A route that changes something stored takes `requireAppSession` straight after `authenticate`. `POST /preview` and `POST /:dashboardId/results` are reads that are posted; a new posted route is a write unless it joins `READS` in `openapi-parity.test.ts`. Pinned by `dashboard-routes.contract.ts` for every kind of token and state of the account, on both stores.

**A share gives the right to read the words, and nothing else.**
Each reader's numbers are counted with their own token. `readerForm` puts their answer together part by part, so a new part of the contract stays out until it is named there, and it leaves out the query service's list of names: that holds the id of what the reader may not see. `resultsForm` names the parts of an answer with numbers in the same way. Who may open a dashboard is decided by `findOpenable` with the principals of this request; without them it knows owners only. Pinned by `reader-form.test.ts`.

**A key is sent only to somebody who can see what it names, the owner too.**
A dashboard can be handed to somebody who never saw what it names, and an owner can lose access. So an answer holds the definition whole only when the query service named every key for this person in this very request (`withheldFrom`). Otherwise it is the reader's form, and `withheld` says why. An answer that did not ask (create, save, share, unshare) sends keys never: a definition without keys goes out whole, any other as `unknown`. All or nothing for one dashboard: half a definition would lose its keys at the next save. Pinned by `key-sight.test.ts`.

**What somebody cannot see is marked where it was, never dropped.**
`POST /:dashboardId/copy` and `POST /:dashboardId/take-out-unseen` put the contract's `removed: true` in place of such keys (`withoutUnseen`), and a tile of that query counts nothing until it is repaired. Without the filter it would count more. When the query service cannot say what they see, both refuse and change nothing. The names the author gave the queries stay behind too (`definitionToCopy`): no reader is told them, so the owner was never asked about them. Pinned by `copy.test.ts`.

**A chat turn is handed a dashboard by the server, never by the page.**
The body of a turn says an id (`dashboardId`) and nothing else. `attachDashboard` reads the definition and the version as the person who asks, before the turn is stored or streamed: only for its owner, in the web app, whole or not at all. One that names what they cannot see is refused (`not_all_visible`), for the model would be told it and a save would lose it. What the model suggests carries the id and the version from there, so a save over a later version is refused like any other. Every route that takes a question and is not on that list refuses the field with 400, so that no turn is answered as if it had been read; a new one gets that from the shared body schema. Pinned by `attach-dashboard.test.ts`.

**A copy is made only by somebody who may open the dashboard when it is written.**
A copy stays with them, and the query service is asked for seconds before it. So `makeCopy` holds the right to open it and the version (`holdOpenable`) in the unit of work that writes the copy. A standalone MongoDB has no such unit: there the copy is written `pending`, which nothing shows, the right is looked at again, and one write (`settle`) opens it. A crash leaves one that nobody sees and that MongoDB deletes within the hour. A new way to read or change dashboards needs `OPEN` in its filter (`mongo.ts`). Pinned by `dashboard-sharing.contract.ts` on every store.

**A reader is told the code of a refusal, never its words.**
A refusal of the query service can quote the definition, such as the name of a query. `codeAlone` leaves the status, the code and `Retry-After`; the owner gets it whole.

**Readers get no word the owner has not said yes to.**
A save that changes what they read is refused with the new words until it comes with `confirmAudience`. The store decides that inside the write, by `readableChanges`: every part counts but the few named there. Never decide it from a dashboard read before. Pinned by `consent.test.ts` and `dashboard-sharing.contract.ts`, whose races also run on both stores.

**Whoever is shared with is held until the share is written.**
A person's erase takes their id out of every dashboard; a share written after it would bring it back. So `shareWith` holds them as live members in the unit of work of the share. It looks first whether the dashboard is the asker's, so that a 404 comes before any word about the people. All of them are added or none, on a standalone MongoDB too, and only who did not read it before gets a notice.

**An administrator stops a share without seeing it.**
`/admin/shared` and `/:dashboardId/admin-unshare` give an id, an owner, a number and a time. Never add a title, a reader or a word of the dashboard there, to their audit lines or to a notice.

**What is not theirs does not exist.**
A dashboard of another person, of another organisation, a missing one and an id that is no id get the same 404. The repository takes the person with every call; do not read first and check after. Do not validate the id in the address: a 400 would tell the two apart.

**A pin tells nobody anything.**
`modules/pins` lists what a person pinned, dashboards and files, and is mounted behind the same switch. Nothing about files needs that switch: it is there because both kinds are shown as one group, so it can be lifted for files alone. Each item is asked for with the ordinary check of its own store, as the person, and what they cannot open now is left out. Closed or deleted is not to be told, so nothing stored may differ by it: **what becomes of an item never changes a pin.** Do not remove the pins of a deleted item: the room it leaves, the order and the limit would tell. Do not ask a store what is gone, and do not report a failure that only a closed item can have. The limit counts the pins the person sees; all of them have a second bound that nobody is told of, at which the oldest hidden one makes room (`room.ts`). Pinned by `tests/modules/pins/pins.test.ts`, which runs both fates side by side.

**Off means an unknown address.**
`feature.ts` is the only place that asks whether dashboards are served, for the router (`whenDashboardsAreOn`) and for a body refused before it: the constant of the build and the organisation's flag, and a flag that cannot be read is off. The router itself always holds every route, so the scans of routes see them. `app.test.ts` asks the whole app: it fails when the router is mounted without the switch. A build that keeps settings per organisation calls `setDashboardsSettingsSource`.

**What a person kept can be opened without the query service.**
`GET /:dashboardId` answers with the definition while the service is away, gives an answer without tiles, or refuses for the number of questions (`notNow`): `description` is null and `descriptionReason` says why. Every other route that counts passes the failure on, and a refusal of the person or of the question is never hidden. Pinned by `results.test.ts` ("opens a dashboard while nothing can be counted").

**The wait for an answer is not shortened, and its time is not logged where a key decides it.**
Tiles that name a person, a container or a parent are answered at a time the query service chooses, so that nobody can tell "hidden" from "none". So `TILE_WAIT_MS` and `DESCRIBE_WAIT_MS` are each longer than its longest answer to that question (20 s and 3 s), a client that leaves aborts nothing, and `leaveTimeOutOfLogs` keeps `duration_ms` off the request's lines.

**Bringing a version back is a save.**
`POST /:dashboardId/restore` reads the kept version and saves it once more as the next one, from the state the person saw, so nothing is lost and a race has one winner. It goes through `saveAs` like every next version, so its readers' new words are confirmed first. Versions are for the owner alone: a reader gets the 404 of a stranger. A version that is not kept any more is a 409 (`version_not_kept`), and one with a tile this build does not know is refused (`newer_version`): of that tile only the id is read, and a save would lose the rest. Pinned by `restore.test.ts` and `dashboard-routes.contract.ts`.

**The author's words stay out of the log.**
Titles, filter values, names of queries and the text of a search are the person's. A refusal's path can hold one, and so can the fields of a validation error, so refusals go through `refusals.ts`, and the router ends with its `quietValidation`. Pinned by `logs.test.ts`.

**A definition reaches the reader as it was sent.**
The app-wide markup filter leaves these bodies alone (`DASHBOARD_BODY_PATH` in `xss-sanitization.middleware.ts`): it would change `a < b` and drop a query named `constructor`. It does so only where the build serves dashboards, so that one without them treats their addresses as any unknown one; where only an organisation's flag is off, markup in a body gets 404 here and 400 at an unknown address, which tells nothing but that the build has them. The contract's reader checks every part instead, and the web app shows words as text only.

**Numbers and keys are checked before they reach a store.**
A limit of 0, a version of 1.5 or a key with a control character gets one answer here; below, MongoDB and PostgreSQL would each give their own. The validators and `getIdempotencyKey` hold them.

## Decisions

- **The switch is at the mount, not in the router.** Rejected: a check in each route, which answers 403 or 404 in words of its own and hides the routes from the scans.
- **`capabilities` asks the query service** to describe a tile that names nothing. Rejected: a second list in Node of what each store and token can do.
- **`dashboard:read` is a scope no token can hold yet.** It joins `OAuthScopes` and the API docs in the change that sets `DASHBOARDS_AVAILABLE`; `scopes.config.test.ts` fails until it does.

## Changing this code

### Adding a route

- [ ] `authenticate`, then `requireAppSession` for a write, then `requirePerson`, scopes and a strict schema.
- [ ] `OPERATIONS` in `tests/modules/dashboards/support/dashboards-http.ts`: the matrix, the cache, the switch and the API-file tests all run over it.
- [ ] `pipeshub-openapi.yaml`, `npm run routes:inventory`, and an audit row in [docs/logging.md](../../../../../../docs/logging.md) for a write.

### Turning dashboards on

- [ ] The constant here and in the query service, the scope and its texts, and the tests that say that nobody serves them.
- [ ] `availability.test.ts` stays green: it sends a token handed to a program through every route, and the routes stay off until none that changes something takes it. Such a token may read.

## Tests

From `backend/nodejs/apps`: `npm test` runs `tests/modules/dashboards/*.test.ts`; `npm run test:itest` runs the access matrix and the store contract on a MongoDB replica set. `npm run test:pg-stores` runs both on PostgreSQL (label `ci:db`).

## Keeping this file true

When a rule, a file or a checklist step here changes, update this file in the same pull request. Cite files and symbols, not line numbers.
