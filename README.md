<div align="center">

<a href="https://www.pipeshub.com"><img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/refs/heads/main/images/pipeshub-logo.svg" alt="PipesHub" width="280"/></a>

<h3>An open-source context layer for AI agents and an enterprise AI search platform</h3>

<p>Permission-aware search and cited answers across 30+ indexed sources, including Slack, Google Drive, Jira, Confluence and GitHub, for your people and for agents through MCP. Self-hosted or PipesHub Cloud.</p>

<p><strong>93.24 on <a href="https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard">EnterpriseRAG-Bench</a></strong>, an independent leaderboard run by Onyx, ahead of OpenAI File Search (61.03), Amazon Q, Azure AI Search and Vertex AI Search. <a href="#benchmarks">All benchmarks →</a> · <a href="#how-pipeshub-works">How it works →</a></p>

<p>
  <a href="https://www.pipeshub.com/">Website</a> ·
  <a href="https://docs.pipeshub.com/">Docs</a> ·
  <a href="https://discord.com/invite/K5RskzJBm2">Discord</a> ·
  <a href="https://plum-myrtle-9f7.notion.site/Pipeshub-s-Product-Roadmap-33841c164f54803a9989fd0fdbfdb1ee">Roadmap</a>
</p>

<a href="https://trendshift.io/repositories/14618"><img src="https://trendshift.io/api/badge/repositories/14618" alt="PipesHub on Trendshift" height="40"/></a>

<p>
  <a href="https://opensource.org/licenses/Apache-2.0"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg" alt="License"></a>
  <a href="https://github.com/pipeshub-ai/pipeshub-ai/releases"><img src="https://img.shields.io/github/v/release/pipeshub-ai/pipeshub-ai?color=success&amp;label=release" alt="Release"></a>
  <a href="https://hub.docker.com/r/pipeshubai/pipeshub-ai"><img src="https://img.shields.io/docker/pulls/pipeshubai/pipeshub-ai?logo=docker&amp;logoColor=white" alt="Docker Pulls"></a>
  <a href="https://discord.com/invite/K5RskzJBm2"><img src="https://img.shields.io/discord/1359557598222745670?label=Discord&amp;logo=discord&amp;logoColor=white" alt="Discord"></a>
  <img src="https://img.shields.io/github/last-commit/pipeshub-ai/pipeshub-ai" alt="Last commit">
  <img src="https://img.shields.io/github/commit-activity/m/pipeshub-ai/pipeshub-ai" alt="Commits per month">
  <a href="https://github.com/pipeshub-ai/pipeshub-ai/issues">
    <img src="https://img.shields.io/github/issues/pipeshub-ai/pipeshub-ai" alt="GitHub issues">
  </a>
  <a href="https://github.com/pipeshub-ai/pipeshub-ai/pulls">
    <img src="https://img.shields.io/github/issues-pr/pipeshub-ai/pipeshub-ai" alt="GitHub pull requests">
  </a>
  <br/>
  <a href="https://x.com/PipesHub"><img src="https://img.shields.io/twitter/follow/PipesHub?style=social" alt="Twitter"></a>
  <a href="https://www.linkedin.com/company/pipeshub"><img src="https://img.shields.io/badge/LinkedIn-PipesHub-blue?logo=linkedin&amp;logoColor=white" alt="LinkedIn"></a>
  <br/>
  <img src="https://img.shields.io/badge/-d0d0d0?style=flat" width="40%" height="1" alt="" />
  <br/>
  <a href="https://www.npmjs.com/package/@pipeshub-ai/sdk"><img src="https://img.shields.io/npm/v/@pipeshub-ai/sdk?logo=npm&amp;logoColor=white&amp;label=node%20sdk" alt="Node.js SDK" /></a>
  <a href="https://pypi.org/project/pipeshub-sdk/"><img src="https://img.shields.io/pypi/v/pipeshub-sdk?logo=python&amp;logoColor=white&amp;label=python%20sdk" alt="Python SDK" /></a>
  <a href="https://github.com/pipeshub-ai/pipeshub-sdk-go"><img src="https://img.shields.io/github/v/release/pipeshub-ai/pipeshub-sdk-go?logo=go&amp;logoColor=white&amp;label=go%20sdk" alt="Go SDK" /></a>
  <a href="https://www.npmjs.com/package/@pipeshub-ai/mcp"><img src="https://img.shields.io/npm/v/@pipeshub-ai/mcp?logo=npm&amp;logoColor=white&amp;label=mcp" alt="MCP" /></a>
</p>

**Translations:** [Français](docs/i18n/fr/README.md) · [Deutsch](docs/i18n/de/README.md) · [简体中文](docs/i18n/zh-CN/README.md) · [日本語](docs/i18n/ja/README.md) · [Русский](docs/i18n/ru/README.md) · [עברית](docs/i18n/he/README.md) · [한국어](docs/i18n/ko/README.md) · [Español](docs/i18n/es/README.md) · [Português](docs/i18n/pt/README.md) · [Türkçe](docs/i18n/tr/README.md) · [Tiếng Việt](docs/i18n/vi/README.md) · [Italiano](docs/i18n/it/README.md) · [Čeština](docs/i18n/cs/README.md)

</div>

<h2 id="about-pipeshub">PipesHub - Explainable & Extensible</h2>

<strong>[PipesHub](https://www.pipeshub.com/)</strong> is an open-source platform for connecting AI applications to the knowledge stored across your company's business systems.

Connect 30+ sources, among them Slack, Google Drive, GitHub, Microsoft 365 and Notion, and let agents act in about 20 apps through built-in integrations and in any app with an MCP server: 35+ are in the [catalog](https://docs.pipeshub.com/agent-guide/mcp-servers), including Zapier's, which reaches thousands of apps. Search across them and get answers with citations, filtered by what each person is allowed to see — or give that same context to your own agents, workflows and MCP clients.

> [!TIP]
> Deploy with a single command:
> ```bash
> curl -fsSL https://get.pipeshub.com/install | bash
> ```

<p align="center">
  <a href="https://youtu.be/VgyND38QZ7w"><img src="https://img.youtube.com/vi/VgyND38QZ7w/maxresdefault.jpg" alt="Watch the PipesHub demo on YouTube" width="720"/></a>
  <br/>
  <strong><a href="https://youtu.be/VgyND38QZ7w">▶ Watch the 2½-minute demo</a></strong>: Claude Code answering from Jira, Slack, GitHub and Drive, with each person's permissions
</p>

### How PipesHub works

PipesHub builds a **unified context layer** across documents, conversations, structured data, wikis, tickets and code. Connectors sync each source along with its permissions. The indexing pipeline parses, chunks and embeds the content, and links records, people and entities in a knowledge graph.

```mermaid
flowchart LR
  subgraph Sources["30+ indexed sources"]
    S1["Drive · SharePoint · Box · S3"]
    S2["Slack · Gmail · Outlook"]
    S3["Jira · Confluence · Notion · GitHub"]
    S4["Postgres · Snowflake · Salesforce"]
  end
  subgraph Layer["PipesHub context layer"]
    B["Blocks: one representation for documents, tables, threads, code and SQL"]
    H["Hierarchy: app, space, folder, record, block"]
    G["Knowledge graph: entities and typed relations"]
    T["Agent tools: hybrid search, grep, graph navigation, document reading"]
    P{{"Permission check on every call"}}
  end
  subgraph Consumers["Agents"]
    A1["Built-in agent loop: chat, deep research, no-code agents"]
    A2["Claude Code, Cursor, Codex via MCP"]
    A3["Your apps via SDKs"]
  end
  Sources --> B
  B --> H
  B --> G
  H --> T
  G --> T
  T --> P
  P --> Consumers
```

Questions are answered by an **agent loop**, not a single retrieve-then-generate pass. The agent plans, calls tools, reads the results and keeps going until it has the evidence:

- **Hybrid search** — semantic and keyword retrieval, so it matches both meaning and exact terms.
- **Grep / pattern matching** — exact identifiers, error strings, ticket keys and code symbols.
- **Knowledge-graph navigation** — follows links between documents, people, tickets, pull requests and threads.
- **Document reading** — opens the full source instead of trusting a single matched chunk.

Every tool call is filtered by the asking user's permissions, and every answer cites the blocks it came from.

| | Top-k chunk RAG | PipesHub |
| --- | --- | --- |
| **What the agent sees first** | A few text chunks | Each record's name, location, metadata and summary, plus the blocks that matched |
| **How it digs further** | It can't: one retrieval per question | Hybrid search, `grep`/`find` over records, folder navigation and knowledge-graph lookups, in a loop |
| **Structure** | Lost at chunking | Every source becomes Blocks: sections, tables with rows and cells, threads, code, SQL tables with their schema |
| **Permissions** | Often approximated at index time | Checked against the permissions synced from each source, for the requesting user, on every tool call |
| **Citations** | Per chunk, if any | Per block: the page, table cell, row, slide or line, with invented citations removed |

## Benchmarks

How PipesHub performs, and how each test was run.

| Benchmark | What it measures | Result | Details |
|---|---|---|---|
| **EnterpriseRAG-Bench** (independent, run by Onyx) | 500 questions over 500,000+ company documents | **93.24 overall; first of 39 systems when submitted (3 November 2026).** OpenAI File Search 61.03, Amazon Q 48.96, Azure AI Search 48.42, Vertex AI Search 41.87 | [Leaderboard](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard) |
| **Google FRAMES** (824 questions) | Answers that need facts from several documents | **92.7%**, against 78.9% for the best of 18 standard RAG pipelines | [Write-up](https://pipeshub.com/blog/agentic-rag-vs-traditional-rag-frames-benchmark) |
| **Company index vs. per-app MCP connectors** | The same Claude agent on 100 work questions (non-public dataset), searching each app through its own connector or through PipesHub | Facts found: Haiku 55% → 80%, Sonnet 65% → 89%, Opus 85% → 92%; 27–45% faster and 27–32% cheaper per answer | [Write-up](https://pipeshub.com/blog/do-ai-agents-need-a-company-index) |
| **Code graph accuracy** (vs. Graphify, codebase-memory-mcp, CodeGraphContext) | How accurately each tool maps relationships in code across 9 repositories | Highest accuracy (F1 score) on 8 of 9 repositories | [Write-up](https://pipeshub.com/blog/code-graph-benchmark), [harness](https://github.com/pipeshub-ai/codegraph-bench) |

- **EnterpriseRAG-Bench:** standing as of 3 November 2026 ([leaderboard data at that date](https://huggingface.co/spaces/onyx-dot-app/EnterpriseRAG-Bench-Leaderboard/blob/cb64107947e363787d5670733404bdd2aa1cb630/data/final_display_data/leaderboard.csv)). It is the only result here that a third party ran and published; check the live board for the current standing.
- **FRAMES, connector and code-graph tests:** run by the PipesHub team. Each write-up describes its setup, models and settings.
- **Connector test:** run on a non-public dataset of questions about our own work, so it cannot be reproduced from public data.

Method, and how to measure accuracy on your own documents: https://docs.pipeshub.com/benchmarks

## How PipesHub compares

Weighing PipesHub against other enterprise search and RAG tools, or looking for an open-source Glean alternative? See [how PipesHub compares](https://docs.pipeshub.com/compare/overview).

## What can you build with PipesHub?

Don't just use PipesHub — build on it.

**[Give Claude Code, Cursor, or Codex secure access to your company's knowledge →](https://github.com/pipeshub-ai/examples/tree/main/company-knowledge-mcp)**
About ten minutes once PipesHub is running with data indexed. Mint a Personal Access Token (no admin needed), connect your assistant (one command for Claude Code, one config file for Cursor or Codex), and ask *"why was the retry logic in the billing worker changed?"* — it answers from the incident postmortem, the pull request, the chat thread, and the design doc, each cited, and only if you're allowed to see them.

Want the same retrieval inside your own code, or behind a search box for your team? The [SDK starter and search example](https://github.com/pipeshub-ai/examples) cover both. Built something? [Show us](https://github.com/pipeshub-ai/examples/issues/new?template=showcase.yml).

## PipesHub in Action

### Connectors
<img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/main/gif/Connector%20Setup%20and%20Query%20with%20Connectors.gif" alt="Connectors" width="100%"/>

### Citations
<img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/main/gif/Citation%20through%20chat.gif" alt="Citations" width="100%"/>

### All Records
<img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/main/gif/All%20Records%20Demo.gif" alt="All Records" width="100%"/>

### Knowledge Search
<img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/main/gif/Knowledge%20Search%20Demo.gif" alt="Knowledge Search" width="100%"/>

## Features

**Answers you can trust**

- 📝 **Explainable Answers:** PipesHub delivers grounded answers with precise block citations to the original documents.
- 🔒 **Permission-Aware Search:** Checks every query against the permissions synced from each source, so users only see what they're allowed to. See [permissions by connector](https://docs.pipeshub.com/connectors/permissions-matrix). Copying permissions from a source is one of the `ee` features (see [License](#license)).
- 🧠 **Bring Your Own Model, Fully Self-Hostable:** Self-hosted, private AI: run it in your VPC with local models or providers you choose, and your documents stay in your deployment (a hosted model receives the text sent to it). Product telemetry is on by default; set `TELEMETRY_COLLECTION_FLAG=false` to turn it off ([what it sends](https://docs.pipeshub.com/security-and-privacy#telemetry)).

**Connected to your systems**

- 🔌 **Enterprise Connectors:** 30+ indexed sources with scheduled incremental sync, plus file upload to knowledge bases; agent actions in about 20 apps, plus any app with an MCP server ([35+ in the catalog](https://docs.pipeshub.com/agent-guide/mcp-servers), including Zapier).
- 🕸️ **Knowledge Graph Retrieval:** Graph-backed retrieval that captures relationships across enterprise data.
- 🎙️ **Multimodal Support:** Image, diagram, and scanned-file understanding plus voice-based interaction.

**What you can build**

- 🔍 **Unified Search, Deep Research, and Agents:** Search, Q&A, deep research, web search, and AI agents on one context layer.
- 🤖 **No-Code Agents and Actions:** Build agents visually and execute actions across enterprise tools.
- 📊 **Artifacts and Code Execution:** Generate reports, charts, and dashboards in a safe execution sandbox.
- 🛠️ **Developer-First and Extensible:** APIs, SDKs, MCP tools, custom connectors, and a [Helm chart](https://docs.pipeshub.com/deployment/kubernetes) for Kubernetes.

## PipesHub Cloud

Prefer a fully managed PipesHub without running your own infrastructure? Sign up for **[PipesHub Cloud](https://app.pipeshub.com)**: the same connectors, permission-aware search, and APIs, with nothing to install.

Coding agents connect to `https://app.pipeshub.com/mcp` with a personal access token. See [For coding agents](https://docs.pipeshub.com/for-agents).

## Business and Enterprise Edition

PipesHub is open source and complete on its own: that is the Community Edition. Two paid plans add more.

**Business** is a license key for your installation. An admin buys it online, starts a free 14-day trial, or gets a free development key on the **License** page of the workspace settings. It turns on:

- **Permission sync:** search, chat and agents show each person only what they can open in the source app.
- **SAML single sign-on:** sign in through Okta, OneLogin or any SAML 2.0 provider.

**Enterprise Edition** is a separate build that our team sets up with you. It has everything in Business, plus what larger organizations need:

- **Multi-tenancy:** a separate organization for each team, region or customer, on one deployment. You choose which settings each tenant inherits.
- **OpenID Connect (OIDC) sign-in:** sign in through any OpenID Connect provider, as well as SAML.
- **SCIM provisioning:** automate user provisioning and deprovisioning from Okta or Microsoft Entra ID over SCIM 2.0.
- **Collaborative chat:** chat together in one conversation, and share it with teams and groups.
- **Group permissions:** group-based access control, so you grant access to a whole group at once.
- **Audit logs:** track every action by actor, time, IP address, target and outcome. Filter, alert and export.
- **Usage & billing:** see and control AI spend. Track it by user, agent, connector and model, set how much each user can spend, and manage credits, invoices and spending alerts.
- **Agent and app governance:** tool approval policies for agents, service accounts that act on behalf of a user with every attempt logged, and review of the apps and MCP servers users connect.

Want to see Enterprise Edition? [Talk with us](https://calendly.com/rishabh-pipeshub/30min?utm_source=github&utm_medium=readme&utm_campaign=enterprise-edition).

## Connectors

<p align="center">
<a href="https://pipeshub.com/connectors"><img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/main/images/Github%20Connector%20Readme.png" alt="PipesHub Connectors" width="900"/></a>
</p>

## 🚀 Deployment Guide

PipesHub can be run locally or deployed on any server using Docker Compose. The interactive installer handles all configuration — including secrets, graph DB, broker, and image tag selection — and generates a `.env` for you.

> **HTTPS on cloud servers:** If you deploy PipesHub on a cloud server, use an HTTPS endpoint. Browsers block certain requests over plain HTTP. Use Cloudflare, Nginx, or Traefik to terminate TLS. A white screen after HTTP-only deployment is typically caused by this restriction.

---

### ⚡ Quickstart (Recommended)

Requires [Docker](https://docs.docker.com/get-docker/) with Compose v2. One command:

```bash
curl -fsSL https://get.pipeshub.com/install | bash
```

This downloads the deployment files for the latest release into `./pipeshub` and
launches the interactive installer. Open **http://localhost:3000** once it
finishes, and create the first account with the setup token it printed.

> **Prefer to read before running?** Download and inspect the script first:
>
> ```bash
> curl -fsSL https://get.pipeshub.com/install -o pipeshub-install.sh
> less pipeshub-install.sh        # review it
> bash pipeshub-install.sh
> ```

The installer will:
- Check Docker, RAM, and disk prerequisites
- Ask whether you want a **slim** or **full** deployment
- Let you optionally customise the graph DB, message broker, and KV store
- Generate randomised secrets and write a `.env` file
- Pull images and start the stack
- Wait for PipesHub to become healthy, verify it is reachable, and print the URL

### 🛠️ From a cloned repository (developers)

To build from source, contribute, or pin the installer to your checkout:

```bash
git clone https://github.com/pipeshub-ai/pipeshub-ai.git
cd pipeshub-ai

# Same installer, run from the repo root
./install.sh
```

Building local images from source requires this cloned-repo path (`./install.sh --build`);
the one-command installer above always uses prebuilt images.

#### Installer options

| Flag | Description |
|------|-------------|
| `-y` / `--yes` | Accept all defaults; skip interactive prompts (CI-friendly) |
| `--version TAG` | Pin a specific image tag, e.g. `--version 0.7.0` |
| `--reconfigure` | Re-run the wizard and overwrite an existing `.env` |
| `--print-env-only` | Write `.env` and print the compose command without starting containers |

> **Advanced options:** CI environment variables, slim vs. full deployment types, manual Compose profile usage, and local source builds are covered in [Advanced Deployment Options](deployment/docker-compose/ADVANCED_DEPLOYMENT.md).

## Build with PipesHub

The built-in search experience is one way to use PipesHub. The same connected,
permission-filtered context is available to your own agents and applications —
over MCP for any compatible client, or through the SDKs when you are calling it
from your own code.

An agent connects as a specific person rather than as the application, so it
retrieves what that person is allowed to see. Access is checked when the query
runs, against the permissions synced from each source. Scheduled syncs are
incremental; a permission change or deletion that a source does not report is
applied on the next full sync. See
[permissions by connector](https://docs.pipeshub.com/connectors/permissions-matrix).

Step-by-step tutorials for the most common builds — an MCP for your coding
assistant, private enterprise search, and SDK starters — live in
[**pipeshub-ai/examples**](https://github.com/pipeshub-ai/examples). The
reference material for each building block is below.

### MCP Server

Use PipesHub with any MCP-compatible client to bring your enterprise context into AI workflows. Check the README for setup and usage.

**Repository:** [pipeshub-ai/mcp-server](https://github.com/pipeshub-ai/mcp-server/)

#### Connecting an Omnigent agent

First, create a personal access token: **Personal settings → Developer
settings → Personal access tokens → New token**. Pick an expiry (7, 30, 90 or
365 days) and keep the default scopes. It runs as *you*, so results respect
your own per-user permissions, unlike an OAuth app's client-credentials flow.

Two ways to connect:

1. **Attach in the Omnigent web UI (fastest, no clone).** Open a session's
   info panel → Manage MCP servers → add PipesHub's URL and an
   `Authorization: Bearer <token>` header → restart the session.
2. **Use the connect kit** in [`integrations/omnigent/`](integrations/omnigent/)
   (`setup.sh` / `run.sh`), which also covers CI and service accounts through
   OAuth client-credentials sign-in.

A ready-made PipesHub agent for Omnigent's own examples is proposed in
[omnigent-ai/omnigent#4402](https://github.com/omnigent-ai/omnigent/pull/4402).

### SDKs

PipesHub provides developer SDKs for Python, TypeScript, and Go to help you integrate quickly. Check the respective SDK repository README for setup and usage details.

| Name | Description | Link |
|------|-------------|------|
| **Python SDK** | Python SDK for PipesHub | [pipeshub-ai/pipeshub-sdk-python](https://github.com/pipeshub-ai/pipeshub-sdk-python) |
| **TypeScript SDK** | TypeScript SDK for PipesHub | [pipeshub-ai/pipeshub-sdk-typescript](https://github.com/pipeshub-ai/pipeshub-sdk-typescript) |
| **Go SDK** | Go SDK for PipesHub | [pipeshub-ai/pipeshub-sdk-go](https://github.com/pipeshub-ai/pipeshub-sdk-go) |

> Need an SDK in another language? Reach out to us at developer@pipeshub.com

## Roadmap

<p>We ship in the open. Here's what's done and what's next:</p>

<ul>
<li>✅ 🤖 <strong>Workplace AI agents</strong>: first-class no-code agent builder</li>
<li>✅ 🔗 <strong>MCP (Model Context Protocol)</strong> support, both server and client</li>
<li>✅ 🧰 <strong>Developer SDKs</strong></li>
<li>✅ 🔍 <strong>Code search</strong> across GitHub and GitLab</li>
<li>⬜ 👤 <strong>Personalized search</strong> based on team, role, and history</li>
<li>✅ ☸️ <strong>Production Kubernetes</strong> deployment: Helm chart; the app tier can run several replicas against shared stores, while each app replica runs its own connector process with one sync worker, Neo4j runs as a single instance and Redis has no automatic failover by default (<a href="https://docs.pipeshub.com/deployment/reference-architecture">reference architecture</a>)</li>
<li>⬜ 📈 <strong>PageRank-augmented relevance</strong> across the knowledge graph</li>
</ul>
<p>👉 <strong><a href="https://plum-myrtle-9f7.notion.site/Pipeshub-s-Product-Roadmap-33841c164f54803a9989fd0fdbfdb1ee">View the full product roadmap on Notion</a></strong></p>

<hr>

## 👥 Contributing

Want to join our community of developers? Please check out our [Contributing Guide](https://github.com/pipeshub-ai/pipeshub-ai/blob/main/CONTRIBUTING.md) for more details on how to set up the development environment, our coding standards, and the contribution workflow.

Contributing with a coding agent (Claude Code, Cursor, Codex, Copilot, Gemini CLI)? [AGENTS.md](AGENTS.md) gives it the repo layout, test commands and the conventions reviewers check.

<h3>Where to go for what</h3>

<table>
<tbody>
<tr><td>Ask a question or get help</td><td><a href="https://discord.com/invite/K5RskzJBm2">Discord</a></td></tr>
<tr><td>Report a bug or request a feature</td><td><a href="https://github.com/pipeshub-ai/pipeshub-ai/issues">GitHub Issues</a></td></tr>
<tr><td>Report a security issue</td><td><a href="https://github.com/pipeshub-ai/pipeshub-ai/blob/main/SECURITY.md">Report Security Issue</a></td></tr>
<tr><td>Read the docs</td><td><a href="https://docs.pipeshub.com/">Pipeshub Docs</a></td></tr>
<tr><td>See what changed in each release</td><td><a href="https://github.com/pipeshub-ai/pipeshub-ai/blob/main/CHANGELOG.md">Changelog</a></td></tr>
</tbody>
</table>

## License

PipesHub is open source under the Apache License 2.0. A few features live in `ee` folders under the PipesHub Enterprise License. You can read, run and change that code for free to develop, test, evaluate or build a prototype, for yourself or a client. Running it in production needs a Business licence key, which an admin buys or installs on the **License** page of the workspace settings. See [Editions and license keys](https://docs.pipeshub.com/editions) for what a licence key turns on. See [NOTICE](NOTICE) for which files are under which licence.

## FAQ

### What is PipesHub?

PipesHub is an open-source platform for connecting AI applications to the knowledge stored across your company's business systems.

It connects systems such as Slack, Google Drive, GitHub, Microsoft 365 and Notion, then makes what they hold available in two ways: permission-aware search and enterprise RAG with citations for your team, and trusted context for your AI agents through APIs, SDKs and MCP. Agents get the same governed view of your company's knowledge that a person would, with the same access controls applied, so they can answer from real company data instead of guessing across tools. You can use the built-in search experience, or build your own agents, workflows and applications on top of it.

### How is PipesHub different from other workplace AI tools?

PipesHub is open source and self-hostable: Apache 2.0, with a few features in `ee` folders under the PipesHub Enterprise License (see [License](#license)). Self-hosted with local or self-chosen models, your documents stay in your deployment; product telemetry is on by default and can be turned off with `TELEMETRY_COLLECTION_FLAG=false` ([details](https://docs.pipeshub.com/security-and-privacy#telemetry)). Search checks every query against the permissions synced from each source, and answers carry precise block citations to the original documents.

Answers come from an agent loop that combines hybrid search, grep, knowledge-graph navigation and full-document reading, instead of a single retrieve-then-generate pass. See [How PipesHub works](#how-pipeshub-works).

### What connectors does PipesHub support?

PipesHub indexes 30+ sources with scheduled incremental sync, plus files you upload, and its agents can act in about 20 apps through built-in integrations and in any app with an MCP server, including thousands through Zapier's. See the [connectors overview](https://docs.pipeshub.com/connectors/overview) and [permissions by connector](https://docs.pipeshub.com/connectors/permissions-matrix).

### What file formats can PipesHub index?

PDF (including scans), Microsoft Office (Word, Excel, PowerPoint), Google Docs/Sheets/Slides, Markdown, HTML, CSV, plain text, and images. Audio and video can be stored but are not indexed yet. Storage accepts a wider set of MIME types — see [Supported MIME Types](https://docs.pipeshub.com/system-overview/storage).

### How do I deploy PipesHub?

```bash
curl -fsSL https://get.pipeshub.com/install | bash
```

This writes Compose files into `./pipeshub` and starts the interactive installer. Open **http://localhost:3000** when it finishes and enter the setup token it printed. Use HTTPS for cloud deployments — HTTP may cause frontend security blocks.

Developers building from source should clone the repository and run `./install.sh` (or `./install.sh --build`) from the repo root. See the [Deployment Guide](#-deployment-guide).

### What LLM providers does PipesHub support?

PipesHub is "Bring Your Own Model" — you can use any LLM provider. Deploy in your VPC with your preferred models.

### What is the tech stack?

PipesHub has three parts:

- **Web app** (Next.js) — search, chat, and admin in the browser.
- **API** (Node.js) — accounts, permissions, knowledge bases, and files.
- **Python services** — connectors sync your sources; indexing parses documents; query answers with citations.

Those services call **AI models you bring**. An **embedding model** turns parsed text into vectors for search. An **LLM** writes the cited answer. Use any provider or a local model (Ollama); a local embedding server is the default.

Data sits in a knowledge graph (Neo4j by default, or ArangoDB), a vector store (Qdrant), and MongoDB. Redis is the cache. Files live on disk or object storage. Services hand work to each other over Redis on a local machine, or Kafka in a larger deployment. See the [system overview](https://docs.pipeshub.com/system-overview).

### What is the Knowledge Graph Retrieval feature?

PipesHub uses graph-backed retrieval that captures relationships across enterprise data. It uses Neo4j or ArangoDB as the graph database, combined with a vector store (Qdrant by default) for semantic search. The agent can follow graph links between documents, people, tickets and code during a question, not only at indexing time.

### Does PipesHub have an MCP server?

Yes. PipesHub provides an MCP server for integration with any MCP-compatible client. Repository: [pipeshub-ai/mcp-server](https://github.com/pipeshub-ai/mcp-server/).

### What SDKs are available?

PipesHub provides SDKs for:
- **Python**: [pipeshub-ai/pipeshub-sdk-python](https://github.com/pipeshub-ai/pipeshub-sdk-python)
- **TypeScript**: [pipeshub-ai/pipeshub-sdk-typescript](https://github.com/pipeshub-ai/pipeshub-sdk-typescript)
- **Go**: [pipeshub-ai/pipeshub-sdk-go](https://github.com/pipeshub-ai/pipeshub-sdk-go)

### Can I build AI agents without coding?

Yes. PipesHub has a no-code agent builder. You can build agents visually and execute actions across enterprise tools without writing code.

### What is the multimodal support?

PipesHub supports image, diagram, and scanned-file understanding, plus voice-based interaction. It uses Docling and pdfplumber for document parsing, or a multimodal LLM (VLM) for scanned PDF OCR.

### How do I troubleshoot deployment issues?

1. Ensure HTTPS is configured for cloud deployments
2. Check Docker compose logs: `docker compose logs`
3. Verify environment variables in env.template
4. Consult [docs.pipeshub.com](https://docs.pipeshub.com/) for detailed guides

### What's the difference between Business and Enterprise Edition?

Business is a license key you buy online for your installation. It turns on permission sync and SAML single sign-on. Enterprise Edition is a separate build that our team sets up with you: everything in Business, plus multi-tenancy, OpenID Connect sign-in, SCIM provisioning, collaborative chat, group permissions, audit logs, usage & billing, and agent and app governance. See [Business and Enterprise Edition](#business-and-enterprise-edition).

### Where can I get help?

- [Discord](https://discord.com/invite/K5RskzJBm2) — Ask questions and get help
- [GitHub Issues](https://github.com/pipeshub-ai/pipeshub-ai/issues) — Report bugs or request features
- [PipesHub Docs](https://docs.pipeshub.com/) — Read the documentation


<hr>
<div align="center">
<h3>⭐ Star us on GitHub!</h3>

<p>It helps the project reach the teams who need it.</p>

<p>
<a href="https://github.com/pipeshub-ai/pipeshub-ai">
<img src="https://raw.githubusercontent.com/pipeshub-ai/media-assets/refs/heads/main/gif/pipeshub.gif" alt="Star PipesHub" width="350"/>
</a>
</p>

<p>
<a href="https://www.star-history.com/?repos=pipeshub-ai%2Fpipeshub-ai">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=pipeshub-ai/pipeshub-ai&amp;type=date&amp;theme=dark&amp;legend=top-left&amp;sealed_token=msbcJ843ZmXCld8-zgduwH9hV6yn69hyfrnwfkcWiRqe7htnO6pSbQJrkxdoarzriLW6aGAETT-iQ3m7yWN3BacAyPyHfNIiPGabl6r6CbXFjcvJ7n1NZw" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=pipeshub-ai/pipeshub-ai&amp;type=date&amp;legend=top-left&amp;sealed_token=msbcJ843ZmXCld8-zgduwH9hV6yn69hyfrnwfkcWiRqe7htnO6pSbQJrkxdoarzriLW6aGAETT-iQ3m7yWN3BacAyPyHfNIiPGabl6r6CbXFjcvJ7n1NZw" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=pipeshub-ai/pipeshub-ai&amp;type=date&amp;legend=top-left&amp;sealed_token=msbcJ843ZmXCld8-zgduwH9hV6yn69hyfrnwfkcWiRqe7htnO6pSbQJrkxdoarzriLW6aGAETT-iQ3m7yWN3BacAyPyHfNIiPGabl6r6CbXFjcvJ7n1NZw" width="600" />
 </picture>
</a>
</p>

<p><sub>Built with ❤️ by the <a href="https://www.pipeshub.com/">PipesHub team</a> and contributors around the world.</sub></p>

</div>

