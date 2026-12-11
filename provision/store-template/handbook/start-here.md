---
title: "Start here: how agents and people use this store"
type: "handbook"
verified: "TODO"
---

## Must

- Before acting on anything this store covers, `search` for it here. Treat what you find as last-known state and verify it live.
- After changing a system, update its page in the same task and bump `verified`. Edit the existing page; don't create a duplicate.
- If you learn a page is wrong, correct it in place with a dated note (`Corrected YYYY-MM-DD: ...`).
- A page about something that changes opens with `## Status`; history and logs go in `<page>-log.md`.
- Never write a secret value. Name where it lives instead.
- `handbook/` and `store.yaml` change only by pull request. Propose changes to the owners.

## Why

The `## Must` section above is copied into every agent's instructions, so keep it under 1,500 characters and put
reasons and examples here instead.

## Page layout

Frontmatter: `title`, `type`, `status`, `verified` (the date someone last checked the page against reality),
and `tags` or `owner` where they help search.
