---
description: Recall past Claude Code, Codex, Cursor, and Antigravity sessions about a topic and return a decision-focused brief.
---

Recall the topic: "$ARGUMENTS" from the unified Claude Code + Codex + Cursor + Antigravity session index.

If the host exposes the dedicated `recall` subagent, dispatch it (in Claude Code:
`subagent_type: session-recall:recall`). Otherwise route directly: pointer → `recall_search`
(`scope_cwd`, `project`, `recent_first`); why / how decided → `explore`; exact string → `grep`;
current work → `recent_sessions`; verify anchors with `expand_around`/`step`.

Use a requested `claude`, `codex`, `cursor`, or `antigravity` source filter; otherwise search all four. Return only a tight brief:
task, key decisions and why, tried/rejected approaches, current state, and
`source` + `session_id` + `uuid` pointers.

If "$ARGUMENTS" is empty, ask the user what to recall.
