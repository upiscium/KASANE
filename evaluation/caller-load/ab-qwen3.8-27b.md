# Level 2 A/B: task text and excerpt window (model `qwen3.8-27b`)

Corpus `caller-load-1`, 1 run(s) per condition; means over runs. Model output and timings vary between runs.

| Condition | Fact retention | Recall | Drift-flag rate | Level 2 rate | Mean time (s) | p95 time (s) | Tokens in/out | Fallbacks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| Level 0 (baseline) | 0.822917 | 0.958333 | - | - | - | - | - | - |
| Level 1 (baseline) | 0.78125 | 0.916667 | - | - | - | - | - | - |
| task-off-512 | 0.865 | 0.958 | 0.0 | 0.778 | 16.3 | 30.1 | 1235.2/260.4 | {'level2_deadline': 2, 'level2_no_valid_claims': 2} |
| task-on-512 | 0.865 | 0.958 | 0.0 | 0.778 | 16.4 | 30.1 | 1244.0/260.3 | {'level2_deadline': 2, 'level2_no_valid_claims': 2} |

**Warning: provider or network failures occurred; these conditions are not comparable until re-run:** task-off-512 (2 task runs), task-on-512 (2 task runs)

## Where the axes should matter (fact retention / recall)

| Condition | Ambiguous queries (t01-t04) | Long bodies (t16-t18) | Others |
| --- | --- | --- | --- |
| task-off-512 | 1.0 / 0.833 | 0.278 / 1.0 | 1.0 / 1.0 |
| task-on-512 | 1.0 / 0.833 | 0.278 / 1.0 | 1.0 / 1.0 |
