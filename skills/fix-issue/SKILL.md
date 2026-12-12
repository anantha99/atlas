---
name: fix-issue
description: Fix a reported bug or issue in a repo that has Atlas (the atlas_* MCP tools). Use when given an issue, bug report, or failing behaviour to resolve.
---

# Fix an issue with Atlas

Atlas is the map. You are the one who reads and edits files.

1. `atlas_overview` — learn the modules. Skip if you already have.
2. `atlas_search` with 2–4 words from the issue (a symptom, a config key, a
   class name). Read the team notes it returns before anything else.
3. Call `atlas_context(target)` on likely symbols or files. Obey `MUST`,
   use `PREFER` among compatible options and ask about conflicting mandatory
   rules. Treat test links and co-change as leads, not guarantees.
4. Read only those files, at those lines. Do not grep the repo first.
5. Reproduce: find or write the smallest test that shows the bug. Run it.
6. Before editing a symbol, `atlas_dependents` on it. Every caller is a place
   your change could break.
7. Fix, run the test, run the surrounding test file.
8. If the map, a note, or a skill misled you (missing coverage, wrong
   information, or stale guidance), call `atlas_flag(kind, target, detail)`
   with `kind` set to `missing`, `wrong`, or `stale` so a curator can fix it.
9. If you spot a repeated convention or a better alternative, call
   `atlas_propose(scope, prefer, avoid, rationale, evidence)` with a file
   location or PR. Continue to follow current rules until approved.
10. If you learned something the code doesn't say (a gotcha, an invariant, a
   deprecation) and you are updating repo knowledge directly, `atlas_note` it
   so the next person doesn't relearn it.

Stop and ask if `atlas_search` returns nothing relevant twice in a row —
the map may need a reindex, or the issue is in a dependency.
