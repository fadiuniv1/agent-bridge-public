# QA log

This file is appended by the hourly autonomous QA sub-agent. Each entry is short and
contains counts/patterns only — never secrets, real IP addresses, user prompts or full
model answers.

Format:

```
## YYYY-MM-DD HH:MM — focus: app|server|both
- Reviewed commits: <short hashes or "none since last run">
- Log patterns: <counts + suspected cause, or "none">
- Fixes: <what changed, or "none">
- Verification: <app 43/43 + APK; server 98/98 + smoke 11/11>
- Pushed: <app hash / server hash, or "none">
- Deferred: <item — one-line reason>
```

The QA agent reads the last three entries before each run so fresh sub-agents do not
repeat the same audit.
