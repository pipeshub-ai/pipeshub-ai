# PipesHub + Omnigent

Connect an [Omnigent](https://omnigent.ai) agent to PipesHub's existing MCP
server so the agent can answer from your company's indexed knowledge.

This folder lives in the **PipesHub repository**. It does not change the
PipesHub backend. It is an Omnigent agent definition plus small setup helpers.

```text
Omnigent agent
  -> pipeshub_search, then pipeshub_get_record_content (default) / …
  -> PipesHub /mcp
  -> permission-checked company knowledge
  -> grounded answer with sources
```

## Prerequisites

1. **Omnigent** installed and able to run an agent
   (`uv tool install omnigent`, or see https://omnigent.ai).
2. A **running PipesHub** instance with at least one indexed document.
3. A **credential** that can call `/mcp` (details below).

Minimum Omnigent version: **0.7.0**; tested with **0.24.0** (Antigravity harness
also tested on 0.8.1).

## Quick start (this repository)

```bash
cd integrations/omnigent
./scripts/setup.sh
./scripts/run.sh -p "What is our refund policy?"
```

`setup.sh` asks for:

1. PipesHub URL (example: `http://localhost:3000`)
2. How to authenticate
3. The credential (hidden prompt; never passed as a CLI flag)

It then:

- writes a private credentials file under `.local/` (mode `600`)
- generates `agent/config.yaml` with your MCP URL
- calls MCP `initialize` + `tools/list` and confirms the PipesHub tools exist

`run.sh` loads those credentials in its own process and starts Omnigent.
You do **not** need to run `source .env`.

## Authentication choices

PipesHub contains private data, so `/mcp` requires a credential.

| Method | When to use | How |
| --- | --- | --- |
| Personal access token | Fastest / portable | In PipesHub, **Personal settings → Developer settings → Personal access tokens → New token**, keep the default scopes, then paste it into `setup.sh` or set `PIPESHUB_MCP_TOKEN` |
| Password sign-in | Quickest start with an email-and-password account: setup creates the personal access token for you | `setup.sh --auth password --email you@example.com` |
| OAuth client credentials | CI / service accounts | Set `PIPESHUB_CLIENT_ID` and `PIPESHUB_CLIENT_SECRET` |

Examples:

```bash
# Token from the environment (non-interactive)
PIPESHUB_MCP_TOKEN='...' ./scripts/setup.sh --url http://localhost:3000 --auth token --non-interactive

# Email and password: setup creates a 30-day personal access token for this agent
PIPESHUB_PASSWORD='...' ./scripts/setup.sh --url http://localhost:3000 --auth password --email you@example.com --non-interactive

# OAuth app for CI
PIPESHUB_CLIENT_ID='...' PIPESHUB_CLIENT_SECRET='...' \
  ./scripts/setup.sh --url http://localhost:3000 --auth oauth --non-interactive
```

Notes:

- Password sign-in never stores your password or your sign-in session. `/mcp`
  refuses sign-in sessions, so setup uses the session once to create a personal
  access token named "Omnigent kit on <computer> <date>", with the scopes below
  (less any your account can't give) and a 30-day expiry, and stores only that
  token. Each run of setup creates a new one; revoke old ones under **Personal
  settings → Developer settings → Personal access tokens**. It doesn't work for
  accounts that sign in with SSO or a one-time code: create a token in the UI.
- OAuth `client_credentials` results use the **OAuth app owner's** permissions,
  not each end user's identity.
- A personal access token's default scopes cover every tool this agent uses
  except `pipeshub_chat` and org agents: tick `conversation:chat` (and
  `agent:execute` for agents) when you create the token if you want those.
  Tokens last 7, 30, 90 or 365 days, and **Change access** on a token limits it
  to the sources you pick.
- OAuth `client_credentials` scopes requested for the read-only tools:
  `semantic:write connector:read kb:read user:read team:read agent:read code:read`.
  The OAuth app must hold every one of them, or the grant fails. Add
  `conversation:chat agent:execute` for chat and org agents (`OAUTH_SCOPES=...`).
- The token password sign-in creates asks for the same scopes plus
  `usergroup:read`, which `pipeshub_directory` needs on some PipesHub releases,
  and leaves out any your account can't give (`PAT_SCOPES=...` to change them).
- Omnigent does not yet sign in to MCP servers through the browser. That is
  proposed in [omnigent-ai/omnigent#4400](https://github.com/omnigent-ai/omnigent/pull/4400),
  and PipesHub already supports it: dynamic client registration is on by
  default. Until it ships, SSO users create a personal access token in the
  PipesHub UI.

## What the agent can do

This agent allowlists PipesHub's read-only MCP tools; the write tools (create
a collection, upload, add a website) are left out. Omnigent shows MCP tools to
the model with a server prefix (`<mcp-server>__<remote-tool>`). Which ones the
model actually gets depends on the token's scopes and on what a PipesHub admin
allows under **Workspace settings → MCP access**:

| Tool | Use for |
| --- | --- |
| `pipeshub__pipeshub_search` | **Default.** Find passages and their records |
| `pipeshub__pipeshub_get_record_content` | **Default, after search.** Read a whole record; also finds one from a link, issue key or ID, and reads a whole Slack thread |
| `pipeshub__pipeshub_sources` | The connectors and collections you can read |
| `pipeshub__pipeshub_directory` | Login users, teams, `whoami` |
| `pipeshub__pipeshub_download_record` | Download the original file by `recordId` |
| `pipeshub__pipeshub_indexing_status` | Whether a collection has finished indexing |
| `pipeshub__pipeshub_show_citations` | Called once before the answer with the passages it relies on; the answer then cites them as [1], [2] |
| `pipeshub__pipeshub_chat` | Optional: PipesHub's own assistant (needs `conversation:chat`) |
| `pipeshub__pipeshub_agents` | List org agents; then chat with `agentId` |
| `pipeshub__pipeshub_code_*` | Experimental: the code graph of indexed repositories (symbols, callers, what a change affects, the pull requests that changed a file). Offered only to users with an indexed repository and `code:read` |

Routing lives in [`agent/AGENTS.md`](agent/AGENTS.md) and mirrors PipesHub's
own MCP server instructions: search, then read, with chat optional. Released
Omnigent does **not** put MCP `initialize.instructions` into the model prompt
(an opt-in for that is proposed in
[omnigent-ai/omnigent#4191](https://github.com/omnigent-ai/omnigent/pull/4191)),
so the agent file is the active control plane for this integration.

## Attach PipesHub to an existing Omnigent agent

Copy [`agent/tools/mcp/pipeshub.yaml.example`](agent/tools/mcp/pipeshub.yaml.example)
to `tools/mcp/pipeshub.yaml` in your agent's folder, or copy the inline MCP
block from [`agent/config.yaml.example`](agent/config.yaml.example) into its
`config.yaml`.

Set:

```bash
export PIPESHUB_MCP_URL='https://your-pipeshub.example.com/mcp'
export PIPESHUB_MCP_TOKEN='...'
omnigent run path/to/your-agent -p "Check PipesHub for our retry policy"
```

Omnigent version notes:

- `${PIPESHUB_MCP_URL}` in `url` is filled in by `omnigent run` from 0.17.0;
  on older releases write the URL in literally.
- The `tools:` allowlist applies to files under `tools/mcp/` from 0.15.0. On
  older releases only the inline block in `config.yaml` applies it.
- For a coding agent that only needs the code tools, use
  `${PIPESHUB_MCP_URL}?tools=code`: once you have an indexed repository,
  PipesHub then offers just the code-graph tools.

## Layout

```text
integrations/omnigent/
├── README.md
├── VERSION
├── agent/
│   ├── AGENTS.md
│   ├── config.yaml.example
│   └── tools/mcp/pipeshub.yaml.example
├── scripts/
│   ├── setup.sh
│   ├── run.sh
│   ├── mcp-check.py
│   └── lib.sh
└── tests/
    ├── validate_agent.py
    └── scripts_test.sh
```

Generated locally (gitignored):

```text
.local/credentials.env
agent/config.yaml
```

## Validate / test locally

### Offline (no PipesHub required)

```bash
cd integrations/omnigent
./tests/run_all.sh
```

This runs helper tests, the MCP tool-surface contract (the read-only allowlist
in config, examples, docs and scopes, with no write tools), and agent
structural validation.

### Live MCP tool smoke (all PipesHub MCP tools)

With PipesHub running and credentials from setup:

```bash
cd integrations/omnigent
./scripts/setup.sh --url http://localhost:3000
./tests/run_all.sh --require-live
```

`live_mcp_tools.py` exercises:

| Tool | Smoke call |
| --- | --- |
| `pipeshub_sources` | list sources |
| `pipeshub_directory` | `whoami` |
| `pipeshub_search` | one query |
| `pipeshub_get_record_content` | read the first search hit’s record (skipped if no hits) |
| `pipeshub_download_record` | download the same record (skipped if no hits) |
| `pipeshub_agents` | list agents, when the token is offered the tool |
| `pipeshub_chat` | one short question, when the token is offered the tool |

Optional flags: `--skip-chat`, `--skip-download`.

### Manual Omnigent session checklist

1. `./scripts/setup.sh --url http://localhost:3000`
2. `./scripts/run.sh --harness antigravity --model gemini-2.5-flash` (or another harness)
3. Ask a knowledge question → expect `pipeshub__pipeshub_search`, then
   `pipeshub__pipeshub_get_record_content`, and an answer that cites its sources
4. Ask for a summary of one named document → expect `pipeshub__pipeshub_get_record_content`
5. Ask “whoami / list users in PipesHub” → expect `pipeshub__pipeshub_directory`
6. Confirm a fresh shell can run `./scripts/run.sh` without exporting env vars

## New to PipesHub?

Start PipesHub with the installer:

```bash
curl -fsSL https://get.pipeshub.com/install | bash
```

(From a clone of this repository, `./install.sh` does the same.) Then open the
printed local URL (usually `http://localhost:3000`), create an account,
complete onboarding, and connect a source or upload a document. To try it with
sample data, add the Demo connector; see
[Demo data](https://docs.pipeshub.com/demo-data).

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `missing required command: omnigent` | Omnigent not installed | Install Omnigent, then retry |
| `PipesHub URL must be the site origin` | URL includes `/api/v1` or `/mcp` | Use `http://localhost:3000` |
| `non-localhost ... must use https` | Plain HTTP to a remote host | Use `https://...` or localhost |
| MCP auth failed HTTP 401/403 | Expired or revoked token, or a missing scope | Re-run `setup.sh` with a new token; for OAuth apps use the scopes `setup.sh` prints |
| Required tool `pipeshub_get_record_content` not found | The token lacks `connector:read`, or an admin turned the tool off | Create a token with the default scopes; check **Workspace settings → MCP access** |
| A tool from the table is missing | Its scope wasn't granted, an admin turned it off, or (code tools) no indexed repository | Check the token's scopes and **MCP access** |
| `unknown tool name: pipeshub__pipeshub_search` | MCP tools never registered | Usually `${PIPESHUB_MCP_TOKEN}` was not expanded into inline MCP headers. `run.sh` materializes a temp agent with the token resolved — retry without `--resume` / `--continue` |
| Thin answers built from search passages | The model didn't read the records | Start a fresh session; AGENTS.md tells it to read each record it uses |
| `unexpected extra argument (GEMINI_API_KEY=...)` | Env var passed as a CLI arg | Run `GEMINI_API_KEY=... ./scripts/run.sh ...` |
| `--harness goose-native` rejects AGENT path | Global/default harness is a native TUI | Pass an SDK harness: `--harness antigravity` / `claude-sdk` / `codex` |
| Antigravity protobuf gencode/runtime mismatch | Omnigent 0.8.1 pins `protobuf<7`, but Antigravity gencode needs `>=7.35` | After `uv tool install 'omnigent[antigravity]==0.8.1'`, run: `uv pip install --python ~/.local/share/uv/tools/omnigent/bin/python 'protobuf==7.35.1'` then re-run (fresh session) |
| Banner shows wrong harness (e.g. Ollama) after passing `--harness` | Auto-resumed old conversation | `run.sh` passes `--no-session` by default; quit and re-run |
| `access token expired; run ./scripts/setup.sh` | Personal access tokens don't refresh | Run setup again (password sign-in makes a new token), or paste a new token |
| GET `/mcp` returns 405 | Expected for stateless MCP | Use POST JSON-RPC (the scripts do) |

## Omnigent-side work

These are proposed upstream and not yet merged:

1. A packaged PipesHub example agent in Omnigent:
   [omnigent-ai/omnigent#4402](https://github.com/omnigent-ai/omnigent/pull/4402).
2. Passing MCP `initialize.instructions` to the model, so PipesHub's own
   routing applies without duplicating it in `AGENTS.md`:
   [omnigent-ai/omnigent#4191](https://github.com/omnigent-ai/omnigent/pull/4191).
3. Browser sign-in (OAuth with PKCE and refresh) for MCP servers:
   [omnigent-ai/omnigent#4400](https://github.com/omnigent-ai/omnigent/pull/4400).
