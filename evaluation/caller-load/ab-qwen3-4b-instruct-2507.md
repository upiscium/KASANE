# Level 2 A/B: task text and excerpt window (model `qwen3-4b-instruct-2507`)

Corpus `caller-load-1`, 1 run(s) per condition; means over runs. Model output and timings vary between runs.

| Condition | Fact retention | Recall | Drift-flag rate | Level 2 rate | Mean time (s) | p95 time (s) | Tokens in/out | Fallbacks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Level 0 (baseline) | 0.822917 | 0.958333 | - | - | - | - | - | - |
| Level 1 (baseline) | 0.78125 | 0.916667 | - | - | - | - | - | - |
| task-off-1500 | 0.875 | 0.958 | 0.152 | 0.833 | 9.0 | 13.7 | 2705.8/293.7 | {'level2_invalid_output': 1, 'level2_no_valid_claims': 2} |
| task-off-512 | 0.823 | 0.917 | 0.118 | 0.889 | 6.7 | 10.2 | 1588.3/244.1 | {'level2_insufficient': 1, 'level2_invalid_output': 1} |
| task-on-1500 | 0.875 | 0.958 | 0.175 | 0.778 | 7.3 | 11.5 | 2629.1/248.1 | {'level2_invalid_output': 2, 'level2_no_valid_claims': 2} |
| task-on-512 | 0.865 | 0.979 | 0.065 | 0.833 | 5.5 | 9.2 | 1530.6/210.9 | {'level2_insufficient': 1, 'level2_invalid_output': 2} |

## Where the axes should matter (fact retention / recall)

| Condition | Ambiguous queries (t01-t04) | Long bodies (t16-t18) | Others |
| --- | --- | --- | --- |
| task-off-1500 | 0.833 / 0.833 | 0.556 / 1.0 | 1.0 / 1.0 |
| task-off-512 | 0.833 / 0.667 | 0.278 / 1.0 | 1.0 / 1.0 |
| task-on-1500 | 0.833 / 0.833 | 0.556 / 1.0 | 1.0 / 1.0 |
| task-on-512 | 1.0 / 0.917 | 0.278 / 1.0 | 1.0 / 1.0 |
