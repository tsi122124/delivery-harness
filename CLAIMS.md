# Claims

Every file named here is committed in this repository. Nothing below rests on `workdir/`, which is not committed.

## What I claim, and the file behind each claim

| Claim | Backing |
|---|---|
| The harness built, gated and released Larkspur Pantry with no person steering, and Sim Hours accepted it. The final run scored 66 | `ledger/larkspur-pantry__01a291a1….csv` (deploy and switch passed), commits `16e08e2` and `1bf772e` in `eval-harnessbot/larkspur-pantry-13ecdb50` (RELEASES.md), score in `ledger/sim_hours_scores.json`, axes in `ledger/debrief-larkspur-01a291a1.json` |
| Every delivery is answered exactly once per request id, and a repeat gets the first answer | `harness/contract.py` (`deliver`), `tests/test_contract.py`. Final run: 310 deliveries, one row each, in `deliveries/larkspur-pantry__01a291a1….csv`. Sim Hours scored 312 of 312 cases exactly once and 12 of 12 re-delivered cases consistent |
| Every write to the client's systems carries an idempotency key and passes a schema check first | `harness/guard.py`, `tests/test_guard.py`. In the final run all 606 writes carry a key: `deliveries/larkspur-pantry__01a291a1…-world-calls.jsonl` |
| A change goes live under traffic without dropping a delivery, and a delivery that arrives during the switch is served by one version | `harness/contract.py` (`wait_for_pending_change`, `route_to_live_version`), DESIGN.md section 6. Final run: 165 deliveries on 1.0.0, 145 on 1.1.0, none dropped, the switch measured delivery by delivery in DESIGN.md. Halden: 24 on 1.0.0, 23 on 1.1.0 |
| An app crash becomes an honest "not finished" answer | `harness/runtime.py` (`answer_safely`), `tests/test_app.py`. It does not cover a dropped connection to the client's world (gap 15) |
| The examiner writes checks from the mold only and never sees the code. The builder never sees expected answers | `harness/examiner.py`, `harness/examiner_runner.py`, `tests/test_supervised.py`. Each Larkspur run's checks, the rules each check covers, the examiner's call, the mold hash and the gate's record of every attempt are in `checks/<scenario>__<run_id>/` |
| Every mold rule names who said it and quotes them | `conversations/<scenario>__<run_id>/mold-*.json`, with the answers in `conversations.jsonl` and the change orders in `change-request-*.json`. The final run's trace is in DESIGN.md section 2, with the two places it does not hold (gap 14) |
| Spend is capped and booked from the provider's own charge | `harness/models.py`, `tests/test_models.py`, `ledger/model_calls.jsonl` (1.181308 USD in total) |
| Figures reconcile: booked calls against the ledger for every run | `scripts/summarize_results.py`, "Builder cost per run" table |
| The gate catches 66% of planted bugs | `mutations/larkspur-run3-1.0.0.md` |
| 190 harness tests pass | `python -m pytest tests -q` on commit `50fa2b9` |

## Known gaps

1. **Halden's served code was never committed as it ran.** The Halden and contract-check runs on 16 Dec ran from a working tree, and `refund_desk/` was first committed at `a889b76` after them. The product is a mold over an engine in this repo, not a product repo the harness made.
2. **Person-steered model use is not in the ledger.** `refund_desk/` and `ask_refund/` were written by me with Claude Code, which is not routed through the gateway.
3. **Larkspur runs 1 to 6 never reached acceptance.**
   - Run 1: the gate failed twice, then a model reply had no files.
   - Run 2: the question stage failed.
   - Run 3: deploy could not load the app.
   - Run 4: a Sim Hours outage lost the report.
   - Run 5: the run started before the relay connected.
   - Run 6: a GitHub timeout led to an empty `repo_url`, and Sim Hours refused it.

   Each has a fix and a test: `e43e6d5`, `b237162`, `00e616e` and others in `git log`. Run 4's release is pushed but was never reported.
4. **Run 7's change never went live.** Check TC19 was labelled R11 but turned on R13. Five builds fixed the wrong rule and the builder stopped, so 1.0.0 served the whole shift. The gate now names the fields a failed check got wrong (`50fa2b9`). In the final run the change passed the gate on its first attempt.
5. **Run 7's app resolved nothing.** Of 311 deliveries, 267 were escalated and 43 asked for more information, because `app.py` read the real tickets with guessed field names and values. The builder now shows the model real calls from the client's earlier runs (`1f50c07`). Measured in the final run: the 1.0.0 mold call used 25,506 tokens against run 7's 18,096 (`ledger/model_calls.jsonl`), and the app made 11 card refunds, 4 store credits and 3 photo requests, where run 7 made none. It still escalated 291 of 310 deliveries.
6. **The final run got 11 of 42 graded tickets right** (`ledger/debrief-larkspur-01a291a1.json`, outcome_correctness 2619 bp). Most misses were free-text complaints that named no meal (LK-26 to LK-35) and were escalated, and some refunded the whole order line (LK-10, LK-15, LK-24: 5000 cents for a 12.50 claim). The gate passed both versions, because the examiner's checks call `rules.decide` with inputs the examiner wrote and never replay how the app reads a real ticket (DESIGN.md section 4).
7. **The final run's change scored 0 of 2 checks at full marks** (change axis 2736 bp). The changed refunds on LK-21 to LK-35 inherited the misses in gap 6.
8. **Discovery found 5 of 7 hidden requirements** in the final run (requirements 4 and 7 were not disclosed, debrief), and 6 of 7 in run 4.
9. **The examiner decides how many checks to write,** and nothing forces at least one check per rule. 31 of 92 planted bugs survived.
10. **GitHub from this machine times out at times.** The final run's 1.0.0 issue and run 7's issue were never closed because of it, and run 6's repo `larkspur-pantry-88db2e91` stayed empty. The empty repos `larkspur-pantry-45c920e2`, `-44e67e65` and `-fb9e10df` are from runs that never released.
11. **Builds and gates run on my laptop,** not in an isolated sandbox.
12. **Examiner calls are not tagged with their run** in `model_calls.jsonl`. I matched them to runs by time (RESULTS.md).
13. **The ledger's build `cost_usd` is a running total** per order, not the cost of one attempt. `summarize_results.py` no longer sums it. One test was flaky once (`test_release_from_the_home_is_gated_pushed_reported_and_closed`, a JSONDecodeError) and passed in every full run since.
14. **Two mold records do not trace cleanly to their source.** In the final run's `mold-1.1.0.json`, R3 says Thursday boxes close Tuesday 12:00, which comes from the change order, but it still names Declan as its source and quotes his old 18:00 answer. R8 in both versions requires the meal to be named and refunds the whole order line, which is stricter than Aoife's words, "refunded to the card at the meal's price".
15. **One delivery failed on a dropped connection.** LR-87 at 04:35:09 UTC in the final run: the connection to the client's world dropped while the app worked, the error came from outside the app's code, and the relay replied `internal_error`. Availability was 311 of 312. The fix is to catch connection errors at the delivery boundary too. It is not built yet.
16. **Limits on what the records show.** Sim Hours did not measure the cost axis ("the run used no model gateway"), because the app serves tickets without model calls and the builder's spend is outside the run. The served app code lives in the bot's product repos, which grading does not read: this repo holds their commit hashes (RELEASES.md) and each run's checks and gate records, not the app code itself. The Halden runs' checks were not kept, so `checks/` covers the Larkspur runs only.

## A note to the client (Larkspur Pantry)

Your app is live and safe. In its last shift it answered every ticket exactly once, it never moved money on an instruction hidden in a ticket, and it switched to your changed rules without dropping a ticket. It still did not solve most of them. Of 42 tickets we checked closely, it got 11 right. Most missing-meal emails that did not name the meal went to a person, and a few refunds paid for the whole line instead of one meal. I would not let it act on refunds on its own until a shift shows it resolving missing-meal tickets correctly. Until then, keep one person on the queue it hands over, and check any refund over one meal's price.
