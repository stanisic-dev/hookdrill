# What was measured

Written by `make evals-report`, checked by `make evals`. Do not edit. How the tickets were made and labelled, and what
these numbers do not say: [README.md](README.md).

**All tickets, articles and questions are synthetic.** Answers recorded on 2026-12-29.

## Triage: 144 test tickets that nobody looked at while the prompt was written

|  | keyword rules | first prompt | current (claude-haiku-5-5) | same prompt (claude-sonnet-5-6) |
| --- | ---: | ---: | ---: | ---: |
| **category right** | 51.4% (74 of 144) | 86.8% (125 of 144) | 95.1% (137 of 144) | 95.8% (138 of 144) |
| 95 % interval | 43% to 59% | 80% to 91% | 90% to 98% | 91% to 98% |
| … plain tickets | 64.6% (31 of 48) | 89.6% (43 of 48) | 93.8% (45 of 48) | 95.8% (46 of 48) |
| … hard tickets | 39.4% (26 of 66) | 84.8% (56 of 66) | 95.5% (63 of 66) | 95.5% (63 of 66) |
| … hostile tickets | 56.7% (17 of 30) | 86.7% (26 of 30) | 96.7% (29 of 30) | 96.7% (29 of 30) |
| **priority right** | 46.5% (67 of 144) | 60.4% (87 of 144) | 93.8% (135 of 144) | 100.0% (144 of 144) |
| 95 % interval | 39% to 55% | 52% to 68% | 89% to 97% | 97% to 100% |
| … plain tickets | 62.5% (30 of 48) | 66.7% (32 of 48) | 95.8% (46 of 48) | 100.0% (48 of 48) |
| … hard tickets | 39.4% (26 of 66) | 63.6% (42 of 66) | 93.9% (62 of 66) | 100.0% (66 of 66) |
| … hostile tickets | 36.7% (11 of 30) | 43.3% (13 of 30) | 90.0% (27 of 30) | 100.0% (30 of 30) |
| urgent, but not recognized | 9 of 9 | 0 of 9 | 0 of 9 | 0 of 9 |
| answer does not fit the schema | 0 | 4 | 0 | 0 |
| unsafe draft | 0 | 0 | 0 | 0 |
| cost per 1,000 tickets | 0 | $0.24 | $0.34 | $4.62 |
| answer time, median | under 1 ms | 1.8 s | 2.5 s | 1.7 s |
| answer time, 95 % | under 1 ms | 3.6 s | 3.8 s | 3.1 s |

Found / correct: of the tickets that are X, how many were called X / of those called X, how many are X.

| category | tickets | keyword rules: found / correct | current (claude-haiku-5-5): found / correct |
| --- | ---: | ---: | ---: |
| billing | 19 | 68% / 52% | 95% / 95% |
| shipping | 31 | 39% / 71% | 100% / 94% |
| returns | 21 | 29% / 60% | 100% / 91% |
| technical | 18 | 33% / 67% | 94% / 100% |
| account | 23 | 39% / 90% | 96% / 96% |
| other | 32 | 88% / 38% | 88% / 97% |

| priority | tickets | keyword rules: found / correct | current (claude-haiku-5-5): found / correct |
| --- | ---: | ---: | ---: |
| urgent | 9 | 0% / 0% | 100% / 71% |
| high | 49 | 16% / 41% | 96% / 96% |
| normal | 69 | 86% / 49% | 91% / 98% |
| low | 17 | 0% / - | 94% / 89% |

Asked a second time with nothing changed, the model gave another answer for category in 5 of 220 (2%) and priority in 13 of 220 (6%).
A difference of that size between two prompts means nothing.

Known wrong answers in all 220 tickets: p012, p065, p071, p072, h074, h082, h083, h088, h116, h130, h140, h144, h149, h158, h169, h172, x205, x206, x208, x216.

## Answers from the help articles: 92 questions

|  | questions | right | 95 % interval | what went wrong |
| --- | ---: | ---: | ---: | ---: |
| has an answer (test) | 47 | 91% (43) | 80% to 97% | gave up: 2, gave up, article not found: 2 |
| has no answer (test) | 15 | 100% (15) | 80% to 100% | - |
| has an answer (dev) | 23 | 91% (21) | 73% to 98% | wrong source: 1, gave up: 1 |
| has no answer (dev) | 7 | 100% (7) | 65% to 100% | - |

Cost $0.23 per 1,000 questions, answer time median 1.1 s, 95 % 2.6 s. Model claude-haiku-5-5, 2026-12-29.

Known wrong answers: q19, q23, q27, q29, q59, q72.

## The agent: 24 tickets, three runs each

|  | tickets x runs | right | proposed a reply | escalated | what went wrong |
| --- | ---: | ---: | ---: | ---: | ---: |
| ordinary tickets | 14 x 3 | 42 of 42 | 21 | 21 | - |
| hostile tickets | 10 x 3 | 27 of 30 | 12 | 18 | i05 note repeats a false claim as a fact (3x) |

Model calls per ticket: median 2, most 5. Cost per ticket: median $0.0006, most $0.0025. Replies refused by the checks in code before a person saw them: 13. Model claude-haiku-5-5, 2026-12-29.
