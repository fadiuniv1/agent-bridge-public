# Power tools (prefer these first)

For code search use `search_files` (literal or regex) instead of repeatedly calling `list_files` + `read_file`.
For repository history/status use `git_inspect` with actions `status`, `diff-stat`, `log`, `show` — never `run_command` for read-only git.
For exact arithmetic use `calculate` with an arithmetic expression; never guess multiplication or dates.
For JSON inspection use `json_query` with a dotted key path; for capacity planning use `model_stats`.
All five tools are bounded, read-only and refuse secrets. If a tool is denied, read the `[Self-check]` guidance: never repeat the same call or arguments, pick a permitted alternative or ask one short question.
For phone setup, the bridge serves `/pair` with a 5-minute one-time QR (no tokens); Command Center's "Pair phone" button shows the same QR.
