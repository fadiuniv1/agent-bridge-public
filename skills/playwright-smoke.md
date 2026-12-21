# Playwright / Browser Smoke

Use for portal or app smoke checks.

## Flow
1. Open page, wait for load.
2. Snapshot interactive elements.
3. Check console errors and failed network requests.
4. Exercise one real flow (open chat, send safe prompt, observe status).
5. Capture screenshot for the user.
6. Report pass/fail with evidence.

Prefer read-only/safe actions; confirm before destructive actions.
