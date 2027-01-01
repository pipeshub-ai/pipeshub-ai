---
name: status
description: Show, pause or resume the upload of Claude Code sessions to PipesHub
argument-hint: "[pause|resume]"
disable-model-invocation: true
---

The user's argument is: `$ARGUMENTS`

If it is `pause` or `resume`, run the command below with that word in place of `status`. Otherwise run it as written. Then tell the user what it printed, in a few sentences. Keep the reason a session was not uploaded and what to do about it.

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sessions.py" status --data "${CLAUDE_PLUGIN_DATA}"
```
