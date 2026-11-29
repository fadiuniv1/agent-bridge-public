# Tool-result history compaction A/B (2026-11-29)

Isolated bridge on `127.0.0.1:8082`, 3 samples per case, all jobs on `qwen3.5:4b`.
`off` = full tool descriptions; `on` = compact descriptions (same names/params/required).
Cumulative tokens come from the server's per-job token log.

| Case | Mode | Prompt (last) | Output (last) | Wall s | Cumulative prompt | Cumulative output | Failed tools |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| chat | off | 571 | 33 | 23.8 | 571 | 33 | 0.00 |
| chat | on | 571 | 40 | 9.1 | 571 | 40 | 0.00 |
| file_write | off | 1158 | 32 | 50.3 | 3295 | 118 | 0.00 |
| file_write | on | 1158 | 32 | 50.0 | 3295 | 118 | 0.00 |
| website | off | 1375 | 40 | 89.9 | 4729 | 245 | 0.00 |
| website | on | 1371 | 46 | 99.3 | 4400 | 250 | 0.00 |
| full_mode | off | 2693 | 201 | 248.5 | 5329 | 436 | 0.00 |
| full_mode | on | 2693 | 183 | 94.6 | 5329 | 387 | 0.00 |

## Deltas (on vs off)

- chat: cumulative prompt +0.0%, output +20.2%, wall -61.8%; failed tools 0.00 -> 0.00
- file_write: cumulative prompt +0.0%, output +0.3%, wall -0.6%; failed tools 0.00 -> 0.00
- website: cumulative prompt -7.0%, output +2.3%, wall +10.4%; failed tools 0.00 -> 0.00
- full_mode: cumulative prompt +0.0%, output -11.2%, wall -61.9%; failed tools 0.00 -> 0.00
