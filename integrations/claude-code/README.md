# PipesHub sessions for Claude Code

Makes your past Claude Code sessions searchable in PipesHub, and lets Claude look them up through PipesHub's MCP server.

## Set up

You need Python 3.9 or newer as `python3`, a PipesHub whose admin turned on `ENABLE_CODING_SESSIONS`, and a personal access token with the `kb:upload` scope (add the search scopes if Claude should search too).

```text
/plugin marketplace add pipeshub-ai/pipeshub-ai
/plugin install pipeshub-sessions@pipeshub
```

Claude Code asks for the PipesHub address, the token (kept in its credential store) and the projects to include. Nothing is uploaded until you name projects: a comma-separated list of folders, or `*` for all.

- `/pipeshub-sessions:import` uploads the sessions already on this computer. Claude Code deletes them after 30 days by default.
- `/pipeshub-sessions:status` shows what is waiting; add `pause` or `resume`.

**Use an `https` address.** Plain `http` is only for a PipesHub on your own computer. Uploads to any other `http` address are refused, but the MCP connection Claude searches through does not check this: it would send your token unencrypted, where others on the network can read it. If you entered such an address, change it to `https` and revoke the token in PipesHub under **Developer settings → Personal access tokens**: until then, anyone who read it can use it. Then create a new token with the same scopes and enter it in the plugin.

## What is sent

Your prompts, Claude's answers, edits, commands and tool calls with their output, subagents, plans, and the final text of pages and documents Claude wrote.

Not sent: Claude's thinking, images, system prompts, and what Claude's Read, Grep and Glob tools returned. The output of a shell command that prints or searches a file (`cat`, `head`, `tail`, `sed -n`, `grep` and similar) is left out too, along with anything else that command printed. This goes by the command's text, so **file contents can still be sent** when something else prints them: a script, `git diff`, `docker exec`, `ssh`, or an MCP tool.

Known credential formats are removed before anything leaves your computer and again on the server. That cannot catch every secret. Sessions go to a collection only you can open, until you share it: then the people you share it with see later sessions too. Each session has its own folder there. Delete the folder to remove the session for good; later uploads of it are ignored. A single deleted file comes back with the next upload, and deleting the whole collection does not stop new uploads. Taking a project out of the list also drops its sessions that are still waiting.
