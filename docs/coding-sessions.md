# Coding sessions

People upload their own Claude Code sessions, and PipesHub's search, chat and MCP server find them like any other record. Experimental, and off by default: an admin turns on **Enable Coding Sessions** in Workspace → Labs (`ENABLE_CODING_SESSIONS`), which opens the upload route.

```text
Claude Code hook -> queue -> uploader -> PUT /api/v1/coding-sessions/{sessionId} (Node) -> connectors service
  -> remove secrets, parse, render -> knowledge-base push -> indexing
```

| Part | Where |
| --- | --- |
| Plugin: hooks, queue, uploader, import | `integrations/claude-code/` |
| Gateway route | `backend/nodejs/apps/src/modules/coding_sessions/` |
| Upload route | `backend/python/app/api/routes/coding_sessions.py` |
| Parser, renderer, secret removal, storage | `backend/python/app/modules/coding_sessions/` |

## What is stored

Each session has a folder in a collection named "Claude Code sessions", which only its owner can open unless they share it:

```text
Fix login redirect · 2026-12-28/
  Fix login redirect - summary
  Part 01, Part 02 …
  <artifact title>
  Subagents/<agent>/ the same files
```

The records' external ids:

- `claude-code:<session>:summary`: what was asked, how it ended, files changed, pull requests, artifacts
- `claude-code:<session>:part-0001`…: the conversation, about ten prompts each, with diffs, commands and short output
- `claude-code:<session>:artifact:<hash>`: a published page, a plan, or a document Claude wrote
- `claude-code:<session>:agent-<id>:…`: the same for each subagent

Not sent: thinking, images, system prompts, what the Read, Grep and Glob tools returned, and the output of shell commands that print or search a file (`cat`, `head`, `tail`, `sed -n`, `grep` and similar; `shows_a_file` in the plugin). That goes by the command's text: a file printed by a script, `git diff`, `docker exec`, `ssh` or an MCP tool is still sent. Of tool output, the server stores only that of shell commands, errors, and the address of a published page. Long output is cut.

## Decisions

- **An upload is the whole session, trimmed, not the new lines.** The server keeps no position per session, and a retry, a crash or a second import is harmless, because the push leaves unchanged records alone. A session grows at its end and parts are counted from its start, so a new turn re-indexes the last part and the summary only.
- **The record version is the time of its last message, times 1,000, plus a revision.** An older upload that arrives late is refused by the push and counted as unchanged. A new title or an edited file has no message of its own, so it is stored as the next revision of the same time.
- **Where a part ends does not depend on how hard the plugin cut the texts.** It cuts them harder as a session outgrows the 10 MB body, so each text counts for at most 1,000 characters, the smallest cut. Otherwise the ends would move and leave old parts behind.
- **Secrets are removed on the laptop and again on the server.** The plugin ships copies of `secret_scan.py` and `redact.py`; a unit test fails when a copy differs. Pattern matching misses some secrets, which is why the collection starts private. Its owner can share it like any other collection; sessions uploaded after that are shared too.
- **Deleting a session's folder deletes the session**: later uploads of it, and of its subagents, store nothing. A delete in a collection is permanent and leaves no trace, so the folder ids are kept in the configuration store (`/services/codingSessions/{org}/{user}/{session}`), and a saved id without a folder means it was deleted. A single deleted file comes back with the next upload. Deleting the collection does not stop uploads; pause the plugin for that.
- **The folder's name follows the session's title** until the person renames the folder. Two sessions with one title and day get the start of the session id in the second name. A push never moves a record, so files people move stay where they put them.
- **The plugin keeps what the server refuses for good out of its queue**, in `refused/` beside it, with the size of the refused body. It sends such a session again when the body got smaller, once a day (the server does not tell when an admin raised a limit), after an import, after a plugin update, and to another server or with another token. 408, 409, 425, 429, 5xx, an expired sign-in and no network are tried again at the next start instead. A refused session's subagents are not sent, because alone they would look like the whole session. A missing scope, a token limited to some sources, or the feature being off stops the whole queue: the plugin asks again once an hour with the smallest waiting session, by file size, and the others follow once it is taken. These have no `reasonCode`, so the plugin knows them by how their message starts (`STOPS`); a unit test fails when a sentence changes. Any other 403 or 404, such as a proxy's, is tried again at the next start.
- **It has its own flag, not `ENABLE_KB_PUSH`.** It reuses the push code inside the service and does not open the push routes.

## Not built yet

Links from a session to its tickets and pull requests as graph edges (the pull request addresses are in the summary's text), filters by repository or date, a viewer for stored pages, images and PDFs, removing the repeated turns of a forked session, and keeping the raw lines for a later re-parse (run the plugin's import again while Claude Code still has the files).
