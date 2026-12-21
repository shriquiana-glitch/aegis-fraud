# Phase 2 evaluation

## Experiment

Reproduced Phase 1 from commit `6f18682` with model ID `7e431c9055bd9486`. Phase 2 produced `6c436ce8608e7e49` twice on Windows with Python 3.12.10. Run `uv run aegis-train --seed 42 --days 40 --daily 1500` to generate the current artifact and metrics.

The same 61,256 synthetic attempts were split by day into 42,880 training examples, 6,126 validation examples and 12,250 test examples. An independent random stream enriches the original transfers with simulated account creation dates and balance snapshots. Spending scales vary by customer. Newly created accounts are more common among simulated scam collectors by design. The overlap with legitimate accounts is a modeling assumption. Neither the scenario name nor raw identifiers enter the booster.

Training treats historical transfers as completed, including previously successful fraud. Validation starts from that history. For each candidate threshold from 0.15 to 0.95 in steps of 0.10, replay the same validation stream from an independent snapshot and immediately settle only approvals. Prefer a false-positive rate no greater than 0.30%, minimizing excess over that budget first. Then maximize hybrid F1 and break ties toward a higher threshold. The selected threshold was 0.65, with 7 false positives among 6,041 legitimate validation attempts. Continue the selected replay into the final eight days.

## Held-out results

| Metric | Phase 1 | Phase 2 |
| --- | ---: | ---: |
| Hybrid precision | 77.98% | 86.49% |
| Hybrid recall | 76.61% | 74.85% |
| Smishing recall | 50/84 (59.52%) | 59/84 (70.24%) |
| Account takeover recall | 49/55 (89.09%) | 48/55 (87.27%) |
| Mule forwarding recall | 32/32 (100%) | 21/32 (65.63%) |
| False positive rate | 37/12,079 (0.306%) | 20/12,079 (0.166%) |
| LightGBM PR-AUC, trapezoidal | 0.8328 | 0.8924 |
| LightGBM average precision | 0.8328 | 0.8927 |

| Policy | True negatives | False positives | False negatives | True positives |
| --- | ---: | ---: | ---: | ---: |
| Phase 1 hybrid | 12,042 | 37 | 40 | 131 |
| Phase 2 hybrid | 12,059 | 20 | 43 | 128 |
| Phase 2 booster at 0.65 | 12,069 | 10 | 47 | 124 |

The Phase 2 booster figures use the features observed during hybrid replay. They describe the raw scorer on that stream. A deployment with the rules disabled could see different settlement history. Several things changed together, including the context, graph semantics and threshold, so this comparison cannot attribute the gain to one feature.

### Interpreting the decline in mule recall

The engine missed three more fraudulent attempts overall. It caught nine more smishing transfers, one fewer account takeover and eleven fewer mule forwarding attempts. In Phase 1 every generated mule had at least three incoming attempts. Even blocked transfers counted as edges.

Phase 2 recorded the following settled credits in the preceding ten minutes.

| Distinct sources | Forwarding attempts | Blocked |
| --- | ---: | ---: |
| None | 6 | 1 |
| One or two | 24 | 18 |
| Three or more | 2 | 2 |

The fixed scenario stream still attempts downstream transfers even when earlier blocks removed the funding path. These counts measure decisions on attempts, not loss prevention or recoverable funds. The generator does not model a core banking system's funds-availability checks. Three-hop paths, direction, clocks, cycles, amount constraints and fan-out are checked separately with deterministic graph fixtures. This test set cannot establish detection rates for real multi-hop networks.

## Persistence and timing

Two live Uvicorn instances sharing one SQLite database received 24 concurrent score-and-settle retries across eight threads. The test verifies exactly one score for that ID, one settlement, one debit and one credit. It also submits eight distinct attempts for the same sender, restarts the API and checks the journal. Additional tests simulate an exception between debit and credit, change the deployed model, and confirm that pending and blocked transfers never become edges.

| Loopback sample | Phase 1 | Phase 2 |
| --- | ---: | ---: |
| p50 | 3.792 ms | 5.213 ms |
| p95 | 5.739 ms | 8.752 ms |
| p99 | 18.936 ms | 13.208 ms |
| Maximum | 73.359 ms | 85.311 ms |
| At least 25 ms | 9/1,000 | 6/1,000 |

Each run used 100 warm-ups and 1,000 sequential HTTP requests on a persistent connection. Phase 2 used a temporary on-disk SQLite database with WAL and full synchronization. The timer covers HTTP scoring including persistence. Separate confirmations after each approval are outside the timer. These are individual local samples with different workloads. The p99 target was met in the Phase 2 sample. Concurrent load, production storage and tail behavior require separate capacity testing.
