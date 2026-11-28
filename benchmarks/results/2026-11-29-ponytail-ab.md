# Ponytail action-guide A/B (2026-11-29)

Isolated bridge on `127.0.0.1:8082`, temp DB/logs, 3 samples per case, all jobs on `qwen3.5:4b`.
`off` = `PONYTAIL_GUIDE_ENABLED=0`; `short` = compressed guide; `full` = original long guide (saved as `on` results).
Chat is padded past 400 chars to force the strong route. Last-turn tokens come from job responses;
cumulative tokens come from the server's per-job token log.

| Case | Mode | Prompt (last) | Output (last) | Wall s | Footer | Cumulative prompt | Cumulative output |
| :--- | :--- | ---: | ---: | ---: | :--- | ---: | ---: |
| chat | off | 702 | 30 | 14.8 | 0/3 | 702 | 30 |
| chat | short | 702 | 33 | 22.8 | 0/3 | 702 | 33 |
| chat | full | 702 | 29 | 6.7 | 0/3 | 702 | 29 |
| file_write | off | 1366 | 34 | 34.6 | 3/3 | 3919 | 120 |
| file_write | short | 1394 | 35 | 54.7 | 3/3 | 4005 | 118 |
| file_write | full | 1508 | 25 | 51.6 | 3/3 | 4347 | 108 |
| website | off | 1624 | 78 | 107.3 | 3/3 | 6628 | 307 |
| website | short | 1646 | 52 | 94.9 | 3/3 | 5710 | 252 |
| website | full | 1806 | 48 | 114.0 | 3/3 | 8456 | 320 |

## Deltas vs off

- chat / short: last-turn prompt +0.0%, output +8.8%, wall +54.3%
  - cumulative: prompt +0.0% (702 -> 702), output +8.8% (30 -> 33)
- chat / full: last-turn prompt +0.0%, output -4.4%, wall -54.5%
  - cumulative: prompt +0.0% (702 -> 702), output -4.4% (30 -> 29)
- file_write / short: last-turn prompt +2.1%, output +4.0%, wall +58.1%
  - cumulative: prompt +2.2% (3919 -> 4005), output -1.7% (120 -> 118)
- file_write / full: last-turn prompt +10.4%, output -25.7%, wall +49.4%
  - cumulative: prompt +10.9% (3919 -> 4347), output -10.0% (120 -> 108)
- website / short: last-turn prompt +1.4%, output -33.2%, wall -11.6%
  - cumulative: prompt -13.8% (6628 -> 5710), output -17.9% (307 -> 252)
- website / full: last-turn prompt +11.2%, output -38.7%, wall +6.2%
  - cumulative: prompt +27.6% (6628 -> 8456), output +4.0% (307 -> 320)
