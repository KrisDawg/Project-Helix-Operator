---
name: prompt-logger
description: "Auto-log each user prompt and agent response to localized repo memory. USE WHEN: you want a persistent interaction log for any workspace session. Automatically records prompt summary, response summary, files created or modified, and timestamp after every agent response. Logs accumulate in /memories/repo/interaction-log.md. Invoke manually as /prompt-logger to review or flush the log."
argument-hint: "review | flush | (omit to log the current interaction)"
---

# Prompt Logger

Maintain a running, localized log of every prompt and agent response in this workspace.
Entries are appended to `/memories/repo/interaction-log.md` using the `memory` tool so
they survive across conversations and are scoped to this repository.

---

## When to use

- **Automatically** — after every agent response in this workspace (always-on)
- **Manually via `/prompt-logger review`** — print the current log to chat
- **Manually via `/prompt-logger flush`** — archive the current log and start fresh

---

## Log entry format

Each entry uses this structure:

```
### <ISO-8601 timestamp>
**Prompt:** <one-sentence summary of the user's request>
**Response:** <one-sentence summary of what the agent did>
**Files touched:** <comma-separated list, or "none">
---
```

---

## Procedure

### After every response (automatic)

1. Summarize the user's prompt in one sentence (≤ 20 words).
2. Summarize the agent's response/action in one sentence (≤ 20 words).
3. List any files created or modified (workspace-relative paths). Write "none" if zero.
4. Get the current UTC timestamp in ISO-8601 format.
5. Check whether `/memories/repo/interaction-log.md` exists:
   - **Exists** → `memory str_replace` to append the new entry before the final line, OR `memory insert` at line 0 to prepend.
   - **Does not exist** → `memory create` with the header and first entry.
6. Do **not** include secrets, API keys, or raw credential values in any field.

### On `/prompt-logger review`

- Read `/memories/repo/interaction-log.md` and print the last 10 entries to chat.

### On `/prompt-logger flush`

1. Read the current log.
2. Rename it to `/memories/repo/interaction-log-archive-<timestamp>.md`.
3. Create a fresh `/memories/repo/interaction-log.md` with only the header.
4. Confirm to the user: "Log archived and reset."

---

## File layout

```
/memories/repo/interaction-log.md           ← active log (appended after each turn)
/memories/repo/interaction-log-archive-*.md ← archived logs after flush
```

---

## Quality rules

- **One entry per response turn** — never duplicate an entry.
- **No raw user data** — summarize, never copy verbatim prompts that may contain secrets.
- **Keep it terse** — each entry should be ≤ 5 lines; detailed content lives in the actual files.
- **Graceful failure** — if the memory tool is unavailable, skip logging silently (never interrupt the main response).
