---
name: import
description: Upload the Claude Code sessions already on this computer to PipesHub, for the projects the user chose
disable-model-invocation: true
---

Run this, then tell the user how many sessions were queued. The upload starts when this reply ends and continues in the background.

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sessions.py" import --data "${CLAUDE_PLUGIN_DATA}" --projects "${user_config.projects}"
```
