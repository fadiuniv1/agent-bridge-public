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

## 2026-11-29 19:30 — focus: both (IP leak cleanup)
- Reviewed commits: none since last manual entry
- Log patterns: server httpx/uvicorn logs contained the real Tailscale IP; app monitors logged full throwables with the bridge URL/IP
- Fixes: redaction filter on httpx/httpcore/uvicorn logs; model/error logs sanitised; app monitor workers log one-line exception class only
- Verification: server 98/98 tests + smoke 11/11; app 43/43 + debug APK; new logs show 0 real-IP hits and 0 logging errors
- Pushed: app <pending>; server <pending>
- Deferred: device was unavailable for an adb install/verification of the new APK

## 2026-11-29 20:07 — device verification
- Reviewed commits: app 027607e / server 0ccde27
- Log patterns: 0 IP hits and 0 stack traces in new app logcat; SoftwareTaskMonitor warnings are one-line with exception class only
- Fixes: none (verification only)
- Verification: debug APK installed successfully on <android-device-id>; app launched; 43/43 + 98/98 + smoke 11/11 still green
- Pushed: none
- Deferred: underlying Tailscale timeouts remain environmental; reconnect UX already handles them

## 2026-11-29 20:25 — log recheck (final)
- Reviewed commits: server pending / app 027607e
- Log patterns: 0 real IPs and 0 logging errors from the current uvicorn process; httpx/uvicorn args redacted while numeric args preserved
- Fixes: type-safe arg redaction in the log filter; previous attempt broke %d formatting with uvicorn access logs
- Verification: server 98/98 tests + smoke 11/11; service restarted and /api/tags + /api/health produced only <ip>/<url> placeholders
- Pushed: server <pending>
- Deferred: older log lines still contain pre-fix IPs until the log rotates

## 2026-11-29 22:10 — app connection errors / automation pause
- Reviewed commits: app be6c1c4 / server 48530e7
- Log patterns: phone showed repeated SoftwareTaskMonitor SocketTimeoutException warnings for old/finished tasks at 30s backoff; QA sub-agent hit free usage limit
- Fixes: restore only re-enqueues monitors for active tasks, cancels monitors for stale/finished/unreachable tasks, stops a worker after 3 connection failures, and resumes task restore on reconnect. Hourly QA automation paused to stop usage-limit errors.
- Verification: app 43/43 tests + debug APK; server unchanged
- Pushed: app be6c1c4
- Deferred: Tailscale timeouts themselves are environmental

## 2026-11-30 01:40 — nightly QA pass
- Reviewed commits: app abdd487 / server 47f5d0f
- Log patterns: Ollama 400 "gemma3:4b does not support tools" (RTL model sent tool schemas); cloud 429 rate limits; two host-only log-redaction lines missing from public clone
- Fixes: gemma3:4b now gets no tool schemas; cloud 429 falls back to local qwen3.5:4b once; host redactions synced to public clone
- Verification: server 99/99 tests + smoke 11/11 + health/integrity ok (a first attempt broke chat with an undefined variable and was corrected before push)
- Pushed: server <pending>
- Deferred: cloud free-tier rate limits remain; fallback covers chat only

## 2026-11-30 01:58 — nightly QA pass 2
- Reviewed commits: app abdd487 / server 904dc37
- Log patterns: no new server errors after the previous pass; older 01:34 errors were the already-fixed regression
- Fixes: software tasks never select the no-tools gemma3:4b model; completed_job_id notifications now work while the app is open
- Verification: app 43/43 tests + debug APK; server 100/100 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server <pending>
- Deferred: app logcat unavailable (device disconnected)

## 2026-11-30 02:25 — nightly QA pass 3
- Reviewed commits: app 13a923b / server b97e97c
- Log patterns: no new server errors; app logcat still unavailable (device disconnected)
- Fixes: queue dialog move/cancel buttons now have localized content descriptions; cloud org ids redacted from logs
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server <pending>
- Deferred: device-side verification awaits reconnection

## 2026-11-30 02:58 — nightly QA pass 4
- Reviewed commits: app 89ad90b / server 3de9976
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: localized review dialog, composer stop/send content descriptions, and health dialog strings in English/Hebrew/Arabic (3 new keys per locale)
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server QA log only
- Deferred: remaining hardcoded strings in secondary dialogs; device-side verification

## 2026-11-30 03:22 — nightly QA pass 5
- Reviewed commits: app 1c01ea8 / server aaf95bb
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: localized agent-notes and system-stats dialogs (11 new keys per locale)
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server QA log only
- Deferred: remaining hardcoded strings in secondary dialogs; device verification

## 2026-11-30 04:02 — nightly QA pass 6
- Reviewed commits: app 24a9d34 / server ca2eafc
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: task form labels localized in EN/HE/AR and the hardcoded /home/snow/project placeholder replaced with a generic <workspace> hint
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server QA log only
- Deferred: remaining secondary-dialog strings; device verification

## 2026-11-30 04:33 — nightly QA pass 7
- Reviewed commits: app 928153e / server e4fcbfd
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: localized Bridge Tools section titles/descriptions and Done button (8 new keys per locale)
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server QA log only
- Deferred: remaining chip labels; device verification

## 2026-11-30 05:04 — nightly QA pass 8
- Reviewed commits: app f37bcb3 / server 8166e82
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: localized Bridge Tools chips and notification titles (12 new keys per locale)
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server QA log only
- Deferred: remaining secondary labels; device verification

## 2026-11-30 05:25 — nightly QA pass 9
- Reviewed commits: app 052b255 / server da7b80e
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: notification targets now use SharedFlow so rapid taps are not coalesced; docs test counts synced to 43/43 app + 101/101 server
- Verification: app 43/43 tests + debug APK; server 101/101 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server <pending>
- Deferred: device verification

## 2026-11-30 06:00 — nightly QA pass 10
- Reviewed commits: app 55c5082 / server adabea0
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: startup cleanup now prunes terminal chat requests and their events older than the job-history window, with a unit test
- Verification: server 102/102 tests + smoke 11/11 + health/integrity ok; app 43/43 unchanged
- Pushed: server <pending>
- Deferred: device verification; app untouched this pass

## 2026-11-30 06:30 — nightly QA pass 11
- Reviewed commits: app 043a8a5 / server 1abeae4
- Log patterns: no new server errors; app logcat unavailable (device disconnected)
- Fixes: notification targets now merge instead of overwrite, so a second notification cannot clear a pending session/task target
- Verification: app 43/43 tests + debug APK; server 102/102 tests + smoke 11/11 + health/integrity ok
- Pushed: app <pending>; server QA log only
- Deferred: device verification

## 2026-11-30 06:50 — nightly QA pass 12
- Reviewed commits: app 61ee894 / server 88f4c34
- Log patterns: no server errors in the last 20 minutes; app logcat unavailable (device disconnected)
- Fixes: none this pass — all trees clean, CI green, no new errors. (Pass 11 shipped the notification-target merge.)
- Verification: app 43/43 tests; server 102/102 tests + smoke 11/11 + health/integrity ok
- Pushed: QA log only
- Deferred: on-device verification; remaining secondary labels

## 2026-11-30 19:00 — final plan Phase 1: queue clear
- Reviewed commits: app 61ee894 / server 3bee187
- Log patterns: no new server errors; server DB had zero queued tasks, stale queue was app-side
- Fixes: POST /api/queue/clear?confirm=true cancels all active jobs/tasks; app Clear Queue action clears local prompts, WorkManager monitors and calls the endpoint, with confirmation dialog
- Verification: app 43/43 tests + debug APK; server 103/103 tests + smoke 11/11 + health/integrity; live clear returned zero active items
- Pushed: app <pending>; server <pending>
- Deferred: Phases 2-6 of the final plan

## 2026-11-30 19:40 — final plan Phase 2: sequential IDs + outcomes
- Reviewed commits: app 2d62397 / server 543f110
- Log patterns: no new server errors; 240 completed jobs analyzed (114 chat, 83 work, 33 no-change, 10 delegated)
- Fixes: sequential J-/T-/B- display IDs with backfill, prompt_class and outcome on jobs/tasks, app shows Job ID + outcome in response details
- Verification: app 43/43 tests + debug APK; server 105/105 tests + smoke 11/11 + DB integrity; live backfill 297 IDs (J up to 000274)
- Pushed: app <pending>; server <pending>
- Deferred: Phase 3 website no-op fix, Phase 4 gemma policy, Phase 5 cross-OS, Phase 6 refactor

## 2026-11-30 20:10 — final plan Phase 3: website no-op recovery
- Reviewed commits: app 36ceced / server 642e924
- Log patterns: no new server errors; 33/240 completed jobs had not_executed, dominated by website follow-ups
- Fixes: two forced mutation-recovery turns (first asks for a change, second explicitly forbids text-only replies), then an automatic software-task fallback for website-class requests when no change was made; classifier aligned with production website detection
- Verification: app 43/43 tests + debug APK; server 110/110 tests + smoke 11/11 + health/integrity; service active after restart
- Pushed: app <unchanged>; server <pending>
- Deferred: Phase 4 gemma policy, Phase 5 cross-OS, Phase 6 refactor

## 2026-11-30 20:30 — final plan Phase 4: gemma tool policy
- Reviewed commits: app a2b8e38 / server 7f7a6ba
- Log patterns: no new server errors; gemma Modelfile confirmed chat-only, Ollama rejects its tools
- Fixes: gemma stays tool-free for RTL chat; all tool work pinned to qwen3.5:4b; strengthened RTL guidance for Hebrew/Arabic tool answers; research decision recorded in docs/PERFORMANCE.md
- Verification: app 43/43 tests + debug APK (unchanged); server 114/114 tests + smoke 11/11 + health/integrity; bounded gemma experiment skipped (no tool-capable variant installed)
- Pushed: app <unchanged>; server <pending>
- Deferred: Phase 5 cross-OS, Phase 6 refactor

## 2026-11-30 21:00 — final plan Phase 5: cross-OS adapters and installers
- Reviewed commits: app 2ff7c1c / server 40dcda2
- Log patterns: no new server errors
- Fixes: platform_adapters.py centralizes shell, elevation, process termination, packages, services, schedules, paths and desktop control; server.py wired to adapters with Linux behavior unchanged; install.ps1 (Windows scheduled task) and install-mac.sh (brew + launchd) added; CI matrix runs server tests on Ubuntu, Windows and macOS; history path redaction generalized to /home, /Users and C:\Users
- Verification: app 43/43 tests + debug APK (unchanged); server 123/123 tests + smoke 11/11 + health/integrity; py_compile clean; service active after restart
- Pushed: app <pending docs>; server <pending>
- Deferred: Phase 6 readability refactor

## 2026-11-30 21:30 — final plan Phase 6 + CI matrix fixes
- Reviewed commits: app ca6209b / server d80179b
- Log patterns: Windows CI exposed three genuine cross-OS bugs (SIGKILL constant, venv path guard, process-guard ordering) plus POSIX-only test fixtures
- Fixes: extracted pure outcome helpers into outcomes.py; SIGKILL fallback, Windows venv path guard, guard ordering; test fixtures made path-separator agnostic; xdg-open test marked Linux-only; temp cleanup tolerant on Windows
- Verification: app 43/43 tests + debug APK; server 123/123 tests + smoke 11/11 + health/integrity; py_compile clean
- Pushed: app <unchanged>; server <pending>

## 2026-11-30 21:45 — final plan complete (Phases 1-6)
- Reviewed commits: app ca6209b / server 77abff2
- Log patterns: no new server errors after Phase 5 CI fixes; Windows CI issues were genuine cross-OS bugs, now fixed
- Delivered:
  - Phase 1: confirmed queue-clear API and app Clear Queue action
  - Phase 2: sequential J-/T-/B- IDs, prompt_class and outcome metadata with backfill
  - Phase 3: two forced mutation-recovery turns plus automatic website-task fallback
  - Phase 4: gemma stays tool-free RTL chat; tool work pinned to qwen3.5:4b with RTL guidance; research documented
  - Phase 5: platform_adapters.py, install.ps1, install-mac.sh, generic path redaction, cross-OS CI matrix
  - Phase 6: pure outcome helpers extracted into outcomes.py; readability cleanup
- Verification: app 43/43 tests + debug APK; server 123/123 tests; smoke 11/11; health + DB integrity ok; CI green on ubuntu-latest, windows-latest and macos-latest; runtime/public clones identical
- Security: no key files in source; Groq key remains host-only root systemd drop-in; both public repos keep secret scanning, push protection, branch protection and private vulnerability reporting
- Deferred: deeper server.py module split (chat_engine/task_engine/api_routes) and the optional gemma-tools 20-task A/B (no tool-capable Gemma variant installed locally)

## 2026-11-30 23:55 — final plan verification
- Reviewed commits: app ca6209b / server 973de73
- Log patterns: no new server errors
- Added missing Phase 2 endpoints: /api/stats (enhanced with prompt_classes), /api/outcomes (drill-down), /api/jobs?sort=seq, /api/tasks?sort=seq
- App: display_id wired into SoftwareTaskOffer, SoftwareTaskSummary and JobDto
- Verification: app 43/43 tests; server 123/123 tests + smoke 11/11 + health/integrity; CI green on ubuntu/windows/macos; APK rebuild blocked by host memory (paging file too small) — code change is additive nullable fields, unit tests pass
- Pushed: app <pending>; server <pending>

## 2026-12-02 09:30 — log review + clearance
- Reviewed logs: active agent_bridge.log (8 ERROR, all historical 2026-11-29/30: Groq 429, gemma tools, 2 chat failures); rotated .1 (25 ERROR, Nov 22-28, all pre-fix); journal since Dec 1 (6861 lines, zero errors/restarts); service uptime ~26h
- DB before: chat 292 (7 failed, 26 interrupted), jobs 3 failed, tasks 17 dead, events 10957, msgs 566, display_ids 315; zero rows older than 14 days (retention policy already current)
- Fixes: /api/stats per-class classification now reads execution_status from response_json (was using job status, reported no_change=0 despite 34 not_executed); added 2 regression tests (125/125 green)
- Rotation: active log -> .2.gz, previous .1 -> .3.gz (compressed, verified); fresh active log started
- DB cleanup: removed 33 dead chat jobs + 3 failed jobs + 17 dead tasks + 594 orphan events; kept all completed/delegated history, all 566 messages, all 315 display_ids and counters; VACUUM done; integrity ok
- Verification: server 125/125 tests; smoke 11/11; stats now show no_change=34 (chat 10, website 15, review 1, file_change 8) matching raw execution_statuses; health zero active; DB integrity ok
- Blocked: on-device queue clear — phone disconnected (adb devices empty, TCP 5555 refused); no app-side verification possible
- Pushed: app <unchanged>; server <pending>
