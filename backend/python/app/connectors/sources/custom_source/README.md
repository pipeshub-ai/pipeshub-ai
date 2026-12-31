# Custom sources: send your own content to PipesHub

Most connectors read a system. A custom source works the other way round: **your program sends** its items to PipesHub, together with the people who may read each one. PipesHub indexes them, and those people can find and open them in search and chat.

Use it for a system PipesHub has no connector for, such as an in-house CRM, wiki or ticket tool.

- Databases: Neo4j and PostgreSQL. ArangoDB is not supported yet.
- File storage: S3, Azure Blob Storage or the local disk. Texts are kept there too.
- Running and watching a source: [docs/custom-source-operations.md](../../../../../../docs/custom-source-operations.md).
- Every field and answer: `backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml`, paths under `/connectors/{connectorId}/ingest`.
- A complete client in Python: [`client.py`](../../../../tests/e2e/custom_source/client.py), with batches, retries and uploads.

## 1. Create a source

1. An administrator turns on **Custom sources** in the workspace settings under **Labs** (`ENABLE_CUSTOM_SOURCES`, off by default). Until it is on, creating a source is answered with `Connector type 'Custom Source' not found in registry`.
2. The administrator finds the **Custom sources** card on the **Connectors** page of the workspace settings, chooses **Set up** and gives the source a name.
3. On the page of the source, **Create credential** shows the **client ID** and **client secret**. The secret is shown once. If you lose it, choose **Renew**: the old one stops working at once.

A credential works for one source only.

## 2. Sign in

```bash
export PIPESHUB=http://localhost:3000      # your PipesHub address
export SOURCE=...                          # the id in "Address to send content to" on the source's page
export CLIENT_ID=... CLIENT_SECRET=...

TOKEN=$(curl -s "$PIPESHUB/api/v1/oauth2/token" \
  -d grant_type=client_credentials -d scope=connector:ingest \
  --data-urlencode "client_id=$CLIENT_ID" --data-urlencode "client_secret=$CLIENT_SECRET" | jq -r .access_token)

INGEST="$PIPESHUB/api/v1/connectors/$SOURCE/ingest"
curl -s "$INGEST" -H "Authorization: Bearer $TOKEN"
```

A token lasts one hour. After a `401`, get a new one. The last call answers the state of the source, its limits, and under `capabilities` what this installation offers.

## 3. Send a folder and an item

Send a container (a folder, space or project) before what is in it.

```bash
curl -s "$INGEST/containers" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "containers": [{
    "id": "folder-1", "kind": "folder", "version": 1, "name": "Contracts", "parent": null,
    "access": { "version": 1, "inheritFrom": "none", "grants": [{ "type": "user", "email": "maya@example.com" }] }
  }]
}'

curl -s "$INGEST/items" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "items": [{
    "id": "doc-1", "kind": "note", "version": 1, "title": "Supplier contract", "container": "folder-1", "parent": null,
    "url": "https://crm.example.com/entries/doc-1",
    "content": { "mimeType": "text/markdown", "text": "# Terms\nThe contract runs until March." },
    "type": "page",
    "people": [{ "role": "author", "email": "leo@example.com" }],
    "fields": { "status": "Signed", "dueAt": "2027-03-31T00:00:00Z" },
    "access": { "version": 1, "inheritFrom": "container", "combine": "any", "grants": [{ "type": "user", "email": "leo@example.com" }] }
  }]
}'
```

Maya reads the folder, so she reads the item. Leo reads the item only.

`200` means that PipesHub read the request, **not** that every entry was saved. Look at each entry of `results`: it says `applied`, `unchanged` or `applying` (accepted, and finished in the background), or it has an `error`. Indexing starts afterwards. After a failure of the server or its message broker, or under heavy load, a new text can stay `NOT_STARTED` in `POST /status` for up to about an hour. Sending the same text again does not speed it up.

After an item is indexed it can take up to about half a minute until search shows it; opening it works at once. Access that is given shows in search within a few seconds. Access that is taken away ends at once.

Sending the same content again does not index it again. If an item failed to index, someone who can read it opens it in PipesHub and selects **Retry indexing**.

## 4. The rules to know

**Ids** are yours. Use the stable id of your own system. The same id is the same item for good.

**Versions** decide what is newer, not the order of arrival.
- Send a higher `version` for every change: a counter, or the time of the change in milliseconds. A time more than five minutes ahead is refused.
- `access.version` counts separately, so text and access can change independently.
- Sending the same thing again is safe: the answer is `unchanged`. Something older than what is stored is refused, and so is a different content or access under the same version.

**Access**
- `grants` lists people by e-mail address. Nobody else can find or open the item in PipesHub, not even an administrator of the organization.
- `inheritFrom` is `none`, `container` or, for sub-folders and sub-items, `parent`. A sub-folder with `none` has readers of its own.
- `combine` is needed when something is inherited. `any`: the inherited readers or those in `grants`. `all`: only people who are in both. `all` works only where `capabilities.combineAll` is true.
- An address without an account waits (warning `email_pending`). Its access starts after the person has joined and PipesHub has checked the account.
- An address that was used before, or whose account was removed or suspended, waits for an administrator, who confirms it under **People on hold**. Entries sent before that are not handed over. When `resendNeeded` in an answer is above 0, `GET /problems` lists them as `resend_needed`: send those again with their whole access.
- Organization-wide access is refused where `capabilities` does not offer it.

**Groups** (`POST /groups`, where `capabilities.groups` is true)
- A group is sent with its whole member list, and a grant names it: `{"type": "group", "id": "sales"}`.
- **Do not delete a group that may come back. Send it with no members**: that takes everybody out, and sending the members again undoes it.
- A deleted group's id is used up (`group_id_retired`). Send the group under a new id, and send the access that named it again with the new id. An entry that still names the old id gets the warning `group_not_defined`.
- **A group that is deleted and made again at your source needs a new id here, even when PipesHub was never told of the deletion**: delete the old one and use a new id. Sent under the old id it is an ordinary member update, and the new members read everything granted to the old group.
- A group or an item holds at most 1,000. A change call that would go past it applies nothing (`too_many_grants`): send its removals on their own. For more readers use groups, several if needed.
- `restoreOf` never works for a group.
- A folder list past 1,000 cannot be replaced by a shorter one or deleted (`not_supported_yet`). Take people off with `/access/changes` until it is under 1,000, then send it again.
- Start sending groups only when every PipesHub server runs a version that offers them.

**Left out is not `null`.** Every entry to `/items` needs `id`, `version` and `title`, every folder entry `id`, `version` and `name`, and every group entry `id`, `version`, `name` and `members` (the whole list), also when only one thing changes. Any other field you leave out keeps what is stored. `null` empties it, for the fields that allow it. When you move an item or folder, send its `access` too.

**An entry with an `error` was not saved, or not all of it.** `content` or `access` next to the error says `applied` for a part that was saved. If you take somebody's access away and the entry is refused, that person can still read the item. Keep the entry and send it again.

## 5. Change, take access away, delete

| To do this | Call | Body |
| --- | --- | --- |
| Change an item or folder | `POST /items`, `POST /containers` | the entry with a higher `version` |
| Replace the readers of an item | `POST /items/access` | `{"items": [{"id": "doc-1", "access": {"version": 2, "inheritFrom": "none", "grants": []}}]}` |
| Add or remove a few readers | `POST /access/changes` | `{"changes": [{"entity": "item", "id": "doc-1", "baseVersion": 2, "version": 3, "remove": [{"type": "user", "email": "leo@example.com"}]}]}` |
| Delete an item | `POST /delete` | `{"deletes": [{"entity": "item", "id": "doc-1", "version": 4}]}` |
| Delete a folder with what is in it | `POST /delete` | `{"deletes": [{"entity": "container", "id": "folder-1", "version": 5, "cascade": true}]}` |
| Ask how entries are doing | `POST /status` | `{"items": ["doc-1"]}` |
| List what needs attention | `GET /problems` | page by page with `?cursor=` |

`baseVersion` is the access version your change starts from. To bring back something deleted, send it in full, with `restoreOf` set to the version it was deleted with (`deleteVersion` in the answer of `/status`). Its access may repeat the stored `accessVersion` with the same readers; other readers need a higher one.

A restore may carry an older content version, such as one from a backup: its content is taken, and the stored number does not go down. The next change of the content needs a version above the stored one, which is `version` in the answer of `/status`.

## 6. Files and long texts

Text up to 1 MB goes into the item. Longer texts and files are uploaded first, where `capabilities.uploads` is true:

1. `POST /uploads` with the name, size and SHA-256 of the file:
   `{"uploads": [{"entity": "item", "id": "doc-2", "fileName": "contract.pdf", "size": 48213, "sha256": "<64 hex digits>"}]}`
2. If the answer is `waiting`, send the bytes to its `url`, with its `method` and exactly its `headers`. The link works for 15 minutes. Do not send your PipesHub token to it.
   If the answer is `ready` or `unchanged`, PipesHub already has this file: take the `contentRef` from the answer and go to step 4.
3. `POST /uploads/complete` with `{"uploads": ["<uploadId>"]}`. The answer holds a `contentRef`, which works for a day.
4. Send the item with `"content": {"contentRef": "<contentRef>"}`.

Accepted: PDF; Word (`.docx`, `.docm`, `.dotx`); Excel (`.xlsx`, `.xlsm`); PowerPoint (`.pptm`, `.potx`, not `.pptx`); `.csv`, `.tsv`, `.txt`, `.md`, `.html`, `.json`, `.yaml`, `.epub`, `.eml`, `.msg`, `.log` and common program files. Images (`.png`, `.jpg`, `.webp`, `.gif`, `.bmp`, `.tiff`, `.svg`) are accepted too, but their text is found only if your administrator has added an AI model that reads images. The exact list of an installation is `x-ingest-file-types` in its API description.

Every other type is refused with `type_not_allowed`. Send older Office files (`.doc`, `.xls`, `.ppt`) and `.pptx` as PDF.

An item without text takes `"content": {"none": "no_text"}`.

## 7. Attributes of your own

Declare them once with `PUT /schema`, then send values with the answered `schemaVersion`:

```json
{ "properties": [
  { "name": "region", "type": "ENUM", "displayLabel": "Region", "enumValues": [{ "value": "emea", "label": "EMEA" }] },
  { "name": "reviewed_on", "type": "DATE", "displayLabel": "Reviewed on" }
] }
```

In the item: `"attributes": {"schemaVersion": 1, "values": {"region": "emea", "reviewed_on": "2026-12-01"}}`.

Types: `STRING`, `STRING_LIST`, `ENUM`, `ENUM_LIST`, `BOOL`, `INT`, `FLOAT`, `DATE`, `DATETIME`, `DURATION`. Values are checked and stored. Search, chat and the pages of PipesHub do not show them or filter by them yet. Administrators can see them, with the other stored details of an item such as its title, in the data explorer if the person who runs the server has switched it on.

## 8. Limits and errors

A request takes up to 100 entries, 10,000 grants and 8 MB, or 1 MB for `/items/access`, `/access/changes` and `/delete`. Up to 4 requests of a source run at the same time. `GET` on the push address answers the limits in force.

| Answer | What to do |
| --- | --- |
| `408`, `429`, `500`, `502`, `503`, `504`, no answer | Wait (`Retry-After` if there is one), then send the same request again |
| `401` | Get a new token, then send again. If the new token is answered `401` too, stop and ask your administrator: custom sources may be switched off |
| `402` | Keep everything that was refused and send it again once pushes are taken, removals first |
| Other `4xx` | Mend the request. Sending it again changes nothing |
| `200`, an entry with `error.retryable: true` | Send only that entry again, after a pause |
| `200`, an entry with `error.retryable: false` | Mend that entry; `error.code` says what is wrong |
| `200`, an entry with `source_paused` | Do not drop it: after the source is resumed, send the entry as it is then |

**A paused source** (`source_paused`) takes only what takes access away: a delete, `remove` in `/access/changes`, and a whole list or group that only got shorter. It answers `200` with a result for every entry, so read each one; anything that would add or change is refused and nothing of it is saved. Uploads and the schema are refused as a whole request. What was sent before stays readable.

While it is paused, take people off with `remove` alone in `/access/changes`, with `baseVersion` set to the current access version (`error.details.currentAccessVersion`) and a `version` higher than everything you hold back. After it is resumed, send the list as it is then, without whoever was removed, with a higher version. Do not send an old list again under a new number: it can bring a removed reader back.

After PipesHub is restored from a backup, a source is closed to its readers and its credential no longer works. An administrator creates a new credential, your program sends every entry again in full and repeats its deletions, and then the person who runs the server reopens the source. When you send again after a restore, name `container` and `parent` in each item and `parent` in each folder, with `null` where there is none. Send every group and parent you name too, or stop naming it.

## For developers of this folder

| File | What it does |
| --- | --- |
| `contract.py`, `entries.py` | Request models, limits and codes, and reading a request. Must match the OpenAPI file |
| `router.py`, `upload_routes.py`, `entrance.py` | Push routes, and who gets in |
| `rules.py` | Decides what an entry changes: versions, places, access. No database |
| `writer.py`, `graph_writes.py` | Saves the decision in one transaction |
| `people.py`, `push_addresses.py`, `held.py`, `doors.py` | From an address to an account, people on hold, and what happens to access when the account of an address changes |
| `attributes.py`, `content.py`, `upload_storage.py`, `stream.py` | Attributes, texts and files |
| `credentials.py`, `admin_router.py`, `problems.py` | Credentials, and the routes for administrators |
| `removal.py`, `cleanup.py`, `restore.py` | Deleting a source, expired rows and unfinished uploads, after a restore |

Tests as a client: [`backend/python/tests/e2e/custom_source`](../../../../tests/e2e/custom_source/README.md).
