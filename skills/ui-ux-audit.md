# UI/UX Audit (Agent Bridge Portal)

Goal: find real UX issues, not cosmetic opinions.

## Checks
- Console/network: no repeating 4xx/5xx loops, no uncaught errors.
- State honesty: loading/working/idle/stale states match server truth.
- Actions: buttons have clear labels, disabled/loading states, keyboard focus visible.
- Errors: show actionable message + next step; no silent failure.
- Accessibility: labels for inputs, aria-live for status, no color-only meaning, contrast/focus visible.
- Responsive: no horizontal overflow at mobile widths.
- Data evidence: "completed" != "verified"; show verification badge only with evidence.

## Output
Report: issue, evidence (endpoint/selector/console), severity, fix.
