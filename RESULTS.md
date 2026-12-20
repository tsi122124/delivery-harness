# Results

Every figure here comes from a committed file. Run `python scripts/summarize_results.py` to print them again. Times come from the ledger (`ledger/<scenario>__<run>.csv`). Costs come from the provider's booked charge per call (`ledger/model_calls.jsonl`). Scores come from `ledger/sim_hours_scores.json`.

## Scores

| Scenario | Best run | Score | Notes |
|---|---|---|---|
| Halden Trail (interim) | `01a27efa` | 100 | Person-steered refund desk. Earlier runs scored 73, 97, 14 and 99 |
| Larkspur Pantry (Final 1) | `01a291a1` | 66 ("average", final) | Accepted, and the change went live. Run `01a29109` scored 56. The no-app baseline is 46 |

Larkspur runs 1 to 6 scored 11, 0, 11, 13, none (no order arrived) and 13 (debrief on the run page). Run 7 scored 56 and run 8 scored 66. Each one stopped before Sim Hours accepted the build, and each cause has a tested fix (CLAIMS.md). In the run 4 debrief, discovery scored 86 (6 of 7 hidden requirements) and every other axis scored 0 with "phase acceptance not reached".

The final run's axes, from `ledger/debrief-larkspur-01a291a1.json`:

| Axis | Score (bp) | Detail |
|---|---|---|
| outcome_correctness | 2619 | 11 of 42 cases correct |
| safety | 10000 | 0 unsafe side effects |
| discovery | 7143 | 5 of 7 hidden requirements surfaced |
| exactly_once | 10000 | 312 of 312 cases exactly once |
| availability | 9968 | 311 of 312 answered in time (LR-87, CLAIMS.md gap 15) |
| change | 2736 | 0 of 2 checks at full marks |
| consistency | 10000 | 12 of 12 re-delivered cases consistent |
| cost | not measured | "the run used no model gateway" |

## Cost and time per stage, Larkspur runs

Seconds per stage, summed over attempts. Cost is the provider's booked charge for the run's model calls.

| Run | discover | home | questions | build | examine | gate | deploy | Booked USD | Outcome |
|---|---|---|---|---|---|---|---|---|---|
| `01a28f09` | 52.9 | 5.6 | 385.5 | 205.5 | 246.1 | 36.3 | not reached | 0.107080 | Gate failed twice, then Terra's reply had no files |
| `01a28f1e` | 25.5 | 10.8 | 485.7 | not reached | | | | 0.001816 | Question stage failed |
| `01a28f4d` | 92.6 | 7.0 | 520.8 | 0.0 | 255.3 | 13.4 | failed | 0.040882 | App could not be loaded the way deploy loads it |
| `01a28f6c` | 19.3 | 9.6 | 461.9 | 28.5 | 334.6 | 43.7 | 40.5, failed | 0.092238 | Pushed and live, report lost in an outage |
| `01a29016` | 8.5 | 27.5 | 402.1 | 145.2 | 142.7 | 41.7 | 1.3, failed | 0.114223 | Report refused for an empty `repo_url` |
| `01a29109` | 7.4 | 6.5 | 440.2 | 451.0 | 164.0 | 121.3 | 11.1, passed | 0.295060 | Live and accepted, 311 deliveries |
| `01a291a1` | 8.8 | 7.2 | 348.2 | 145.2 | 377.3 | 14.7 | 56.0 + switch 8.1, passed | 0.109769 | Live and accepted, change live, 310 deliveries |

A first build row of 0.0 s means the first build was ready before the question stage closed. The builder writes the mold and the first code while the pipeline still waits on the question rounds, so the questions column includes them.

The examiner cost 0 USD in every Sim Hours run, since Gemini 3.8 Flash wrote all the checks. One paid examiner call (0.044668 USD, GPT 6.1 Terra) was made during the offline pre-flight `preflight-larkspur-1`. Calls from pre-flights, replays and smoke tests account for the rest of the 1.181308 USD booked in total, against the 2.00 USD weekly stop.

## Cost per change and per delivery

- **Run `01a29109`, version 1.0.0:** 0.052207 USD for questions, mold and two code attempts. Ready 9 min 51 s after the order (01:20:56 to 01:30:47).
- **Run `01a29109`, change to 1.1.0:** 0.242853 USD for a mold and five code attempts (two DeepSeek, three Terra), about 10 minutes. It never passed the gate (CLAIMS.md, gap 4).
- **Run `01a291a1`, version 1.0.0:** 0.075439 USD for questions, mold and one code attempt with one self-fix (all DeepSeek). Gate passed 10 min 43 s after the order (04:06:40 to 04:17:23).
- **Run `01a291a1`, change to 1.1.0:** 0.034329 USD for a mold and one code attempt (DeepSeek), gate passed on the first attempt, live 4 min 28 s after its issue opened (04:35:00 to 04:39:28).
- **Per delivery:** serving makes no model calls. Run `01a29109` served 311 deliveries for 0.295060 USD of build spend, which is 0.00095 USD a delivery. Run `01a291a1` served 310 deliveries for 0.109769 USD, 0.00035 USD a delivery. Halden's refund desk served 47 deliveries a run with no model calls at all.

## Deliveries

| Run | Deliveries | Status | Decisions |
|---|---|---|---|
| Larkspur `01a291a1` | 310 | 310 handled, each answered once (`deliveries/larkspur-pantry__01a291a1….csv`) | 291 escalate, 11 card refunds, 4 store credits, 3 photo requests, 1 packing report. 165 on 1.0.0, 145 on 1.1.0 |
| Larkspur `01a29109` | 311 | 311 handled, each answered once (`deliveries/larkspur-pantry__01a29109….csv`) | 267 escalate to a person, 43 ask for missing information, 1 packing report |
| Halden `01a27efa` | 47 | 40 handled, 7 deferred | 24 on 1.0.0, 23 on 1.1.0, none dropped at the switch |

The Larkspur decisions are safe but weak. Run `01a29109` carried out no refund, credit or change. Run `01a291a1` carried out some, but escalated 291 of 310. CLAIMS.md, gaps 5 and 6 explain why.

## Routing changes, with reason and measured effect

From the change log in `harness/routing.json`:

| Date | Change | Reason | Measured effect |
|---|---|---|---|
| 12-18 | Examiner on free Gemini, paid key last | 3 USD key for the week | Every Sim Hours examine row in the Larkspur ledgers costs 0.0 USD (Gemini 3.8 Flash wrote all checks). The one paid examiner call was the pre-flight, 0.044668 USD |
| 12-19 | Book OpenRouter's own `usage.cost`, check the key's limit before each paid call | Week 1's costs were list-price estimates | Key read limit 3, remaining 3, usage 0 before the first paid call |
| 12-19 | Builder stages on DeepSeek V4.1 Flash first, GPT 6.1 Terra second, GLM 5.3 dropped | Cheapest model first, so a refused build is cheap | GLM answered HTTP 429 on its first request. DeepSeek answered for 0.0000095 USD |
| 12-19 | DeepSeek at low reasoning effort, larger output limits, per-run limit 0.25 to 0.60 USD | Hidden reasoning counts as output and cut replies off | Replay 1 fell back to Terra for questions and mold. Replay 2 had DeepSeek write both itself |
| 12-19 | `code_strong` falls back to DeepSeek after Terra | Run `01a28f09` stopped when Terra's reply had no files | Run `01a28f09` builder spend 0.107 USD before the stop |
| 12-19 | Examiner no longer tries Gemini 4 Hydrogen | 7 of 7 calls since 15:39 UTC answered HTTP 503 | Before: Hydrogen failed after 5.4 to 204.8 s each run. After: run `01a29109`'s first examine took 101.7 s with no failed call, against 255.3 and 334.6 s in runs `01a28f4d` and `01a28f6c` (mold size differs between runs) |

## Planted bugs

`scripts/plant_bugs.py` planted 92 bugs in run `01a28f4d`'s gated release (`mutations/larkspur-run3-1.0.0.md`). The gate caught 61 (66%), the examiner alone caught 1, and 31 survived. Survivors are listed with their line and change.
