# Level 2 A/B: task text and excerpt window (model `qwen3-4b-instruct-2507`)

Corpus `caller-load-1`, 1 run(s) per condition; means over runs. Model output and timings vary between runs.

| Condition | Fact retention | Recall | Drift-flag rate | Level 2 rate | Mean time (s) | p95 time (s) | Tokens in/out | Fallbacks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Level 0 (baseline) | 0.822917 | 0.958333 | - | - | - | - | - | - |
| Level 1 (baseline) | 0.78125 | 0.916667 | - | - | - | - | - | - |
| task-on-512 | 0.844 | 0.979 | 0.029 | 0.889 | 6.5 | 10.8 | 1590.4/224.6 | {'level2_insufficient': 1, 'level2_invalid_output': 1} |
| task-on-512-reference | 0.844 | 0.979 | 0.029 | 0.889 | 5.5 | 9.8 | 1590.4/221.7 | {'level2_insufficient': 1, 'level2_invalid_output': 1} |

## Where the axes should matter (fact retention / recall)

| Condition | Ambiguous queries (t01-t04) | Long bodies (t16-t18) | Others |
| --- | --- | --- | --- |
| task-on-512 | 0.917 / 0.917 | 0.278 / 1.0 | 1.0 / 1.0 |
| task-on-512-reference | 0.917 / 0.917 | 0.278 / 1.0 | 1.0 / 1.0 |
