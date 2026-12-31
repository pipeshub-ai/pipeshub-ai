# Results of `bench_model_budget_priority.py`

Date: 2026-12-31. First results, one or two rounds: they will be replaced by five rounds of the final version. `known` and `queue` of `priority` ran before the limit was learned from refusals, which neither of them uses.

The provider is a stand-in: it waits as long as a model would and refuses above its limit. The gateway, the shared budget, the model's SDK, HTTP and Redis are real, with one process for chat and one for each of two indexing replicas (one replica in `backlog`). `main` is the product before, `adaptive` lets indexing make more calls at once without an order between the classes, `priority` is chat first, then indexing, then classification.

Each cell: median (lowest to highest round). "better" and "worse" only where the rounds of the two versions do not overlap; with fewer than five rounds that says little. "steps back" is the time until a class sends half of what it sent before a burst of chat; indexing need not do so while it stays within its share.

**backlog** (1 rounds each)

| figure | main | priority | against main | against adaptive |
|---|---|---|---|---|
| chat p50 s | 3.51 (3.51 to 3.51) | 3.61 (3.61 to 3.61) | worse |  |
| chat p95 s | 6.36 (6.36 to 6.36) | 6.34 (6.34 to 6.34) | better |  |
| chat refused | 0 (0 to 0) | 0 (0 to 0) | same |  |
| search p95 s | 0.357 (0.357 to 0.357) | 0.378 (0.378 to 0.378) | worse |  |
| 429s | 0 (0 to 0) | 2 (2 to 2) | worse |  |
| 429s to chat | 0 (0 to 0) | 1 (1 to 1) | worse |  |
| 429s of the embedding model | 0 (0 to 0) | 0 (0 to 0) | same |  |
| classified a minute | 24.2 (24.2 to 24.2) | 47.2 (47.2 to 47.2) | better |  |
| classify files failed | 0 (0 to 0) | 0 (0 to 0) | same |  |
| longest classify gap s | 12.6 (12.6 to 12.6) | 19.3 (19.3 to 19.3) | worse |  |
| requests a minute served | 68.5 (68.5 to 68.5) | 115 (115 to 115) | same |  |
| minutes to classify all | 62.8 (62.8 to 62.8) | 32.1 (32.1 to 32.1) | better |  |
| classify lateness p50 min | 29.4 (29.4 to 29.4) | 13.9 (13.9 to 13.9) | better |  |
| classify lateness p95 min | 55.9 (55.9 to 55.9) | 27 (27 to 27) | better |  |

**burst** (2 rounds each)

| figure | main | adaptive | priority | against main | against adaptive |
|---|---|---|---|---|---|
| chat p50 s | 3.52 (3.48 to 3.55) | 3.62 (3.62 to 3.62) | 3.58 (3.52 to 3.63) | same | same |
| chat p95 s | 6.19 (6.11 to 6.28) | 6.45 (6.45 to 6.45) | 6.44 (6.37 to 6.51) | worse | same |
| chat refused | 1.5 (0 to 3) | 23 (23 to 23) | 0.5 (0 to 1) | same | better |
| search p95 s | 0.368 (0.351 to 0.385) | 0.353 (0.353 to 0.353) | 0.404 (0.383 to 0.425) | same | worse |
| 429s | 30.5 (28 to 33) | 113 (113 to 113) | 6 (3 to 9) | better | better |
| 429s to chat | 11 (10 to 12) | 75 (75 to 75) | 4 (0 to 8) | better | better |
| 429s of the embedding model | 3 (1 to 5) | 4 (4 to 4) | 22 (22 to 22) | worse | worse |
| classified a minute | 59.4 (57.8 to 61) | 62.6 (62.6 to 62.6) | 48.7 (48 to 49.3) | worse | worse |
| classify files failed | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| longest classify gap s | 29.8 (29 to 30.7) | 30.5 (30.5 to 30.5) | 16.5 (15 to 17.9) | better | better |
| requests a minute served | 118 (114 to 121) | 110 (110 to 110) | 110 (109 to 112) | same | same |
| indexed a minute | 182 (180 to 185) | 160 (160 to 160) | 223 (222 to 224) | better | better |
| indexing steps back s | 16.2 (13.5 to 19) | 29 (29 to 29) | 27.8 (17 to 38.5) | same | same |
| indexing back s | 7.5 (0.5 to 14.5) | 1 (1 to 1) | 0.75 (0 to 1.5) | same | same |
| classify steps back s | 16 (13.5 to 18.5) | 29.5 (29.5 to 29.5) | 0.25 (0 to 0.5) | better | better |
| classify back s | 9.25 (2 to 16.5) | 0 (0 to 0) | 17.8 (17.5 to 18) | worse | worse |

**known** (2 rounds each)

| figure | main | adaptive | priority | against main | against adaptive |
|---|---|---|---|---|---|
| chat p50 s | 3.41 (3.33 to 3.49) | 3.54 (3.44 to 3.63) | 3.42 (3.34 to 3.51) | same | same |
| chat p95 s | 5.9 (5.84 to 5.96) | 7.49 (5.96 to 9.02) | 5.87 (5.76 to 5.97) | same | same |
| chat refused | 0 (0 to 0) | 2 (2 to 2) | 0 (0 to 0) | same | better |
| search p95 s | 0.359 (0.359 to 0.36) | 0.363 (0.361 to 0.365) | 0.365 (0.364 to 0.365) | worse | same |
| 429s | 14.5 (12 to 17) | 36 (32 to 40) | 0 (0 to 0) | better | better |
| 429s to chat | 2 (2 to 2) | 19.5 (18 to 21) | 0 (0 to 0) | better | better |
| 429s of the embedding model | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| classified a minute | 49.3 (47.9 to 50.6) | 50.2 (47.6 to 52.8) | 35.4 (35.2 to 35.7) | worse | worse |
| classify files failed | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| longest classify gap s | 30.5 (30.2 to 30.7) | 30.8 (30.4 to 31.1) | 10.7 (9.1 to 12.4) | better | better |
| requests a minute served | 105 (102 to 107) | 104 (98 to 109) | 101 (101 to 102) | same | same |
| indexed a minute | 122 (117 to 127) | 121 (117 to 124) | 174 (174 to 174) | better | better |

**queue** (2 rounds each)

| figure | main | adaptive | priority | against main | against adaptive |
|---|---|---|---|---|---|
| chat p50 s | 5.13 (4.9 to 5.36) | 5.82 (5.53 to 6.12) | 5.17 (5.01 to 5.34) | same | better |
| chat p95 s | 8.17 (7.74 to 8.6) | 9.49 (9.18 to 9.8) | 8.23 (8.01 to 8.45) | same | better |
| chat refused | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| search p95 s | 0.362 (0.362 to 0.363) | 0.361 (0.358 to 0.365) | 0.366 (0.361 to 0.371) | same | same |
| 429s | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| 429s to chat | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| 429s of the embedding model | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| classified a minute | 52.7 (52.5 to 53) | 53.2 (52.9 to 53.6) | 49.7 (49.7 to 49.7) | worse | worse |
| classify files failed | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| longest classify gap s | 5.94 (4.9 to 6.98) | 6.07 (4.87 to 7.28) | 7.66 (6.6 to 8.71) | same | same |
| requests a minute served | 121 (121 to 121) | 121 (121 to 121) | 122 (122 to 123) | same | same |
| indexed a minute | 199 (198 to 200) | 183 (183 to 184) | 220 (218 to 222) | better | better |

**unknown** (2 rounds each)

| figure | main | adaptive | priority | against main | against adaptive |
|---|---|---|---|---|---|
| chat p50 s | 3.4 (3.3 to 3.5) | 3.46 (3.35 to 3.56) | 3.5 (3.37 to 3.63) | same | same |
| chat p95 s | 5.9 (5.84 to 5.96) | 5.9 (5.85 to 5.96) | 5.93 (5.86 to 6) | same | same |
| chat refused | 2 (1 to 3) | 4 (3 to 5) | 0 (0 to 0) | better | better |
| search p95 s | 0.358 (0.356 to 0.36) | 0.359 (0.357 to 0.361) | 0.375 (0.374 to 0.375) | worse | worse |
| 429s | 25.5 (23 to 28) | 35.5 (35 to 36) | 5 (2 to 8) | better | better |
| 429s to chat | 9 (7 to 11) | 19 (18 to 20) | 5 (2 to 8) | same | better |
| 429s of the embedding model | 0 (0 to 0) | 0.5 (0 to 1) | 24 (18 to 30) | worse | worse |
| classified a minute | 50.7 (50.4 to 50.9) | 51.8 (50.4 to 53.1) | 30.2 (30.2 to 30.2) | worse | worse |
| classify files failed | 0 (0 to 0) | 0 (0 to 0) | 0 (0 to 0) | same | same |
| longest classify gap s | 29.3 (29.3 to 29.4) | 30.2 (29.6 to 30.8) | 14.3 (13.6 to 15) | better | better |
| requests a minute served | 105 (102 to 109) | 108 (103 to 113) | 105 (105 to 105) | same | same |
| indexed a minute | 128 (122 to 134) | 124 (117 to 130) | 222 (219 to 224) | better | better |
