# Phase 1 evaluation

Local run on Windows with Python 3.12.10, LightGBM 4.7.0 and the pinned uv environment. Seed 42 produced 61,256 synthetic attempts across 40 days. Training used 42,880 attempts, validation used 6,126 and testing used 12,250. Validation selected a 0.45 threshold for the hybrid policy.

| Policy | Precision | Recall | True negatives | False positives | False negatives | True positives |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| LightGBM | 82.05% | 74.85% | 12,051 | 28 | 43 | 128 |
| LightGBM plus rules | 77.98% | 76.61% | 12,042 | 37 | 40 | 131 |

The model's trapezoidal PR-AUC was 0.8328. Average precision was 0.8328 rounded to four decimal places. Test prevalence was 171 of 12,250 attempts (1.40%). At the same cutoff, the rule overrides caught three more fraudulent attempts and blocked nine additional legitimate attempts. An operational threshold needs a cost model for both errors.

| Synthetic scenario | Hybrid detections | Recall |
| --- | ---: | ---: |
| Account takeover | 49 / 55 | 89.09% |
| Smishing | 50 / 84 | 59.52% |
| Mule forwarding | 32 / 32 | 100.00% |

Smishing accounts for 34 of the 40 missed cases. The generator uses the victim's familiar device. The next experiment should measure detection on the first victim in each ring separately from later attempts. Every generated mule forwards quickly after at least three senders, matching a rule by construction. The 32 detections offer no evidence about slower or layered laundering.

## Local latency sample

One warm local TCP run with a single client and one process used 100 warm-up requests followed by 1,000 measured attempts.

| p50 | p95 | p99 | Maximum | At least 25 ms |
| ---: | ---: | ---: | ---: | ---: |
| 3.792 ms | 5.739 ms | 18.936 ms | 73.359 ms | 9 / 1,000 |

The p99 was within the 25 ms target on this run. Nine requests exceeded the budget. Hardware, concurrency and operating system scheduling affect this measurement. This experiment does not establish a production latency guarantee.
