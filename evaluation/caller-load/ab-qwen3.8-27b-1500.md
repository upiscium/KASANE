# Level 2 A/B: task text and excerpt window (model `qwen3.8-27b`)

Corpus `caller-load-1`, 1 run(s) per condition; means over runs. Model output and timings vary between runs.

| Condition | Fact retention | Recall | Drift-flag rate | Level 2 rate | Mean time (s) | p95 time (s) | Tokens in/out | Fallbacks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Level 0 (baseline) | 0.822917 | 0.958333 | - | - | - | - | - | - |
| Level 1 (baseline) | 0.78125 | 0.916667 | - | - | - | - | - | - |
| task-off-1500 | 0.917 | 0.958 | 0.045 | 0.889 | 16.7 | 28.6 | 2116.1/320.7 | {'level2_insufficient': 1, 'level2_no_valid_claims': 1} |
| task-on-1500 | 0.917 | 0.958 | 0.045 | 0.889 | 16.1 | 24.0 | 2119.1/293.8 | {'level2_insufficient': 1, 'level2_no_valid_claims': 1} |

## Where the axes should matter (fact retention / recall)

| Condition | Ambiguous queries (t01-t04) | Long bodies (t16-t18) | Others |
| --- | --- | --- | --- |
| task-off-1500 | 1.0 / 0.833 | 0.556 / 1.0 | 1.0 / 1.0 |
| task-on-1500 | 1.0 / 0.833 | 0.556 / 1.0 | 1.0 / 1.0 |
