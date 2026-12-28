# First-run without a browser

After Docker is up, someone still has to create the first organization, configure an LLM, and mint a personal access token so an agent can call `/mcp`.

Those APIs already exist. This script is the supported way to call them from a terminal. Do not curl them from a coding-agent chat: `POST /api/v1/personal-access-tokens` returns the secret in JSON, so the token would land in the transcript.

The script writes the token to `--token-file` (mode `0600`) and never prints it.

## Rules

1. **Write the token to a file, never to stdout.** There is no `--print-token`, and the script will not accept a token as an argument.
2. **Mark onboarding complete** with `PUT /api/v1/org/onboarding-status` `{ "status": "configured" }`. Otherwise the first dashboard visit is still the wizard. That field is a UI gate, not an authorization check.
3. **Use this script's payloads.** Do not reverse-engineer the settings UI from a browser session.
4. **Connector OAuth stays in a browser.** Slack, Drive, and Jira still need a human. This script does not connect them.

## What the script calls

| Step | Method | Path | Notes |
| --- | --- | --- | --- |
| Empty check | `GET` | `/api/v1/org/exists` | Public. `{exists:true}` means an org already exists, not that search works. The script **exits** if true. |
| First org | `POST` | `/api/v1/org` | Unauthenticated. Requires `accountType` and `setupToken`, the one-time token only whoever runs the server can read: the installer prints it and saves it as `PIPESHUB_SETUP_TOKEN` in `.env`; otherwise the app logs it at every start until the organisation exists. |
| Login | `POST` | `/api/v1/userAccount/initAuth` | `x-session-token` is a **response header**. |
| | `POST` | `/api/v1/userAccount/authenticate` | Needs that header. Body: `method` + `credentials`. Turnstile if `TURNSTILE_SECRET_KEY` is set. |
| | `POST` | `/api/v1/auth/token/switch` | Only when `authenticate` returned a token scoped to `email:verified` alone, which the organization's APIs refuse. Body `{ "orgId" }`: the `orgId` sign-in returned, else the one workspace `GET /api/v1/workspaces` lists the account as a member of. The answer's `accessToken` is used from here on. |
| LLM | `POST` | `/api/v1/configurationManager/ai-models/providers` | Session JWT + admin. Provider-shaped `configuration`. |
| PAT | `POST` | `/api/v1/personal-access-tokens` | Not `/api/v1/pat`. **Always send `scopes`.** Omitting them grants the `MCP_SCOPES` set (cut to what the caller's role may hold). A PAT may be given any scope an OAuth app registered by the same user may carry, less any stock `MCP_SCOPES` scope the instance's `MCP_SCOPES` leaves out. |
| Wizard | `PUT` | `/api/v1/org/onboarding-status` | `{ "status": "configured" }` |
| Embedding | `GET`, `POST` | `/api/v1/configurationManager/ai-models/registry`, `…/ai-models/providers` | Saves the built-in embedding model, which uploads and connectors need. A failure is reported and the run goes on. |
| Demo data | `POST` | `/api/v1/connectors/` | Only with `PIPESHUB_DEMO_DATA=1`. Creates the bundled **Demo** connector (the Acme Corp sample company) as a team connector, then `PUT …/config` and `POST …/toggle` to start its sync. Nothing external is contacted; the records index over the next minute or two. |
| Demo personas | `POST` | `/api/v1/users/` | Only with `PIPESHUB_DEMO_PERSONAS=1` (needs `PIPESHUB_DEMO_DATA=1`, a business account, and `PIPESHUB_DEMO_PASSWORD`). Creates Alice Chen and Bob Okafor as members with that starting password, before the connector sync so their group memberships attach. Sign in as each and ask the pricing question to see permission-aware answers. |

PAT scopes the script mints (valid on the stock `MCP_SCOPES` list):

```
conversation:chat
semantic:write
kb:read
kb:write
kb:upload
user:read
connector:read
connector:write
connector:sync
code:read
```

`semantic:write` is what *runs* a search. `config:read` is omitted on purpose (`llmModels` on sources comes back empty without it).

## Usage

The instance must already be up (`GET /api/v1/health/services` — that is the installer, not this script). Origin default `http://localhost:3000`.

```bash
cp bootstrap-first-run.env.example bootstrap-first-run.env
# edit the env file in an editor — do not paste secrets into a chat
# PIPESHUB_SETUP_TOKEN: copy it from the install's .env
./bootstrap-first-run.sh --env-file ./bootstrap-first-run.env \
  --token-file "$HOME/.config/pipeshub/token"
```

The script refuses a public DNS origin unless `PIPESHUB_ALLOW_NONLOCAL=1`, and that override still requires `https://`. Keep first-run on localhost: the request carries the setup token and the admin password.

## Tests

Do not run this against an instance that already has an organization (it 400s on `POST /org`). Do not print the token file.

Without Docker: `bash deployment/docker-compose/tests/bootstrap_first_run_test.sh`.

## What this script does not do

- Install or start Docker (the instance must already be running)
- Connect Slack, Drive, or Jira (those need a browser)
- Log in with a device code (that is a separate OAuth flow)
