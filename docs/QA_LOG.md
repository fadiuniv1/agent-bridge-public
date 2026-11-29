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

## 2026-11-29 16:45 — focus: app (manual log check)
- Reviewed commits: none since last automated run
- Log patterns: SoftwareTaskMonitor emitted repeated SocketTimeoutException stack traces containing the bridge IP during Tailscale dropouts (~10s retries)
- Fixes: SoftwareTaskCompletionWorker now logs one line with exception class and retry delay, no throwable/IP
- Verification: app 43/43 tests; server unchanged (98/98 + smoke 11/11)
- Pushed: app <pending>; server none
- Deferred: underlying timeouts are Tailscale/network; app reconnect UX already handles them
