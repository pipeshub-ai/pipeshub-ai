# Data explorer

The data explorer is an org admin's read-only view of the raw data PipesHub stores for their organization: the graph's collections, nodes and edges, drawn as an interactive graph (like a graph database browser), with a table and raw JSON view of the same data. It is meant for debugging, incident work and support, by people and by AI agents. It is off unless the server turns it on.

## Turning it on

| Setting | Where | Default |
| --- | --- | --- |
| `DATA_EXPLORER_ENABLED` | Compose `.env`, `backend/env.template`, Helm `dataExplorer.enabled` | off |
| `DATA_EXPLORER_SESSION_MAX_MINUTES` | same; Helm `dataExplorer.sessionMaxMinutes` | 120 (at most 480) |

With the switch off, neither the Node API nor the query service mounts the routes (every path answers 404), the effective feature flags say `dataExplorer: false`, and `/data-explorer` says the explorer is off. With it on, an org admin opens `/data-explorer` by its address: no menu, sidebar or settings page links to it, so it stays out of sight of people who were not told about it (the API checks the admin either way).

## Who may read what

Every request passes all of these:

1. **Server switch** (above).
2. **Caller.** An org admin (`userAdminCheck` in Node, `require_admin_caller` in Python). Service tokens are refused. An OAuth app or personal access token also needs the `data_explorer:read` scope, which is admin-only (`AdminOnlyScopes`) and in no default scope set. A token limited to some connections is refused (403): the explorer shows the whole org, which no limit can bound.
3. **Explorer session.** Before any read the admin starts a session (`POST /api/v1/data-explorer/session`) with a reason (`debugging`, `incident`, `support` or `development`) and a length. The answer is a token signed with a key derived from the server's JWT secret under its own label, bound to the org, the user and the expiry. Every read sends it as `X-Data-Explorer-Session`; a missing, expired, edited or someone else's token is refused with **412** (not 401: the login itself is fine, and a 401 would make the browser renew it). Nothing is stored server-side, and a session cannot be extended. The browser keeps the token in memory only, so a reload asks for a new session.
4. **One org.** On PostgreSQL every read runs in the caller's org under row-level security. On Neo4j and ArangoDB every read filters on `orgId`; a neighbour without an `orgId` (for example a record's type node) is shown only through an anchor that is in the org, and an edge to another org's node is left out.
5. **Read only and bounded.** There is no query language: a read is a collection, at most one top-level field compared as text (`eq`, `prefix`, `contains`), and a cursor. Field and collection names are checked against a plain pattern and passed as data. Limits: 500 nodes per search page, 200 neighbours per expand page, counts stop at 100,000, a read times out after 15 seconds (answered **422**, "narrow it with a filter"), and Node allows 240 reads a minute per user.
6. **Redaction.** Before anything leaves the query service: a field whose name looks like a secret (`password`, `token`, `apiKey`, `clientSecret`, `credentials`, `privateKey`, `cookie`, `signature`, `encrypted…`, `auth`, …) is replaced by `[redacted]` with everything under it; so is any string that looks like a JWT, a PEM key or a long encoded blob, wherever it is. Embeddings are summarised (`vector[1536] (first 8 values, …)`), text over 4,000 characters and lists over 200 items are cut. See `app/modules/data_explorer/redaction.py`. A search may not filter on a field whose name looks like a secret (**400**): the answer would mask it, but repeated `prefix` searches would spell the value out one character at a time.
7. **Audit.** One `data_explorer.session.start` line per session (org, user, session id, reason, minutes) and one `data_explorer.read` line per read (org, user, session id, operation, collection, outcome, duration, counts). No value and no search text is logged.
8. **Failures.** A store that does not answer is **503**, never an empty graph. Every answer carries `Cache-Control: private, no-store`.

While the data explorer is switched on, an organization's admins see the attributes a custom source stored, with their names and values, and can filter on them there, as they can on every stored row; no other page, search or assistant of PipesHub shows them yet.

## API

Node relays `/api/v1/data-explorer/*` to the query service with the caller's own token. All routes are in `pipeshub-openapi.yaml` (tag *Data Explorer*).

| Route | Answer |
| --- | --- |
| `GET /status` | switch on, reasons, session lengths, limits |
| `POST /session` | `{token, expiresAt, sessionId}` |
| `POST /graph/schema` | node and edge collections with counts |
| `POST /graph/search` | a page of nodes of one collection, optionally filtered |
| `POST /graph/node` | one node and its edge counts per edge collection and direction |
| `POST /graph/expand` | a page of one node's edges of one edge collection, with the far nodes |

Pages are `{nodes: [{id, collection, key, label, props, missing}], edges: [{id, collection, from, to, props}], nextCursor}`; a node id is `collection/key`, and `missing` marks an edge pointing at a node that does not exist.

The store side is four `IGraphDBProvider` methods, implemented on Neo4j, ArangoDB and PostgreSQL: `explorer_collection_counts`, `explorer_find_nodes`, `explorer_edge_counts`, `explorer_neighbours` (`services/graph_db/{neo4j,arango,postgres}/explorer.py`). Each raises the store's error on failure.

## The page

- **Collections** on the left with counts; a click loads a sample. **Query bar**: collection, field, comparison, value; recent searches are kept for the tab only (`sessionStorage`), because a value can be an email or a name.
- **Graph** in the middle, drawn with sigma.js (WebGL 2) over a graphology model, with the interactions of Neo4j Browser. Double-click (or Enter) expands a node: new neighbours spring out of it onto a ring (d3-force) while the rest stay put. A node with more than 40 edges of one collection gets a group node ("+20,000 follows ←") that loads them a page at a time. Zoom (wheel, Ctrl + wheel, Ctrl +/−/0, the buttons) scales nodes, captions and edges together. Dragging a node pulls its neighbours part of the way and leaves it where it was dropped. Click a node or an edge for its properties; right-click opens a menu (expand one edge collection, focus, hide). The search's field is picked from a list: the collection's declared fields (from `app/schema/node_schema_registry.py`, sent with the schema, secrets left out), then fields seen on loaded nodes, or any field typed by hand. **Find in view** (Ctrl + F or /) highlights the drawn nodes and edges whose caption, id, collection or properties contain the text, fades the rest, and steps through them with Enter; it reads nothing from the server. Past 3,000 nodes, edges and labels hide while the view moves; one view holds at most 50,000 nodes. Without WebGL 2 the page says so and offers the table.
- **Table** (virtualised) and **Raw** (the last answer as JSON) views of the same data.
- **Inspector** on the right: the node's properties (redacted values marked), its edges per collection to expand, and its groups still to load.
- The address holds the selected node (`/data-explorer?node=users/abc`), so a link opens it after the session starts.

## Not in it

- Raw SQL, Cypher or AQL. For ad-hoc SQL on PostgreSQL, connect a SQL client straight to PostgreSQL (not through PgBouncer, whose transaction pooling drops session settings) as the read-only `pipeshub_ro` login, which is bound by row-level security, and set the org first: `SELECT set_config('app.org_id', '<org id>', false)`.
- Writes of any kind.
- Vectors, key-value settings, the message queue and jobs: planned as further read-only tabs.
