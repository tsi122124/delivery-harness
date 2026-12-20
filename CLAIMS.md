# Claims

## What I claim, and the file behind each claim

| Claim | Backing |
|---|---|
| The harness built, gated and released Larkspur Pantry with no person steering, and Sim Hours accepted it | `ledger/larkspur-pantry__01a29109….csv` (deploy passed), commit `5a55b8b` in `eval-harnessbot/larkspur-pantry-568c45ee`, score 56 in `ledger/sim_hours_scores.json` |
| Every delivery is answered exactly once per request id, and a repeat gets the first answer | `harness/contract.py` (`deliver`), `tests/test_contract.py`. All 311 run 7 deliveries are in `deliveries/larkspur-pantry__01a29109….csv`, one row each |
| Every write to the client's systems carries an idempotency key and passes a schema check first | `harness/guard.py`, `tests/test_guard.py`, the idempotency keys in `workdir/runs/<run>/world-calls.jsonl` |
| An app crash becomes an honest "not finished" answer, never a missed delivery | `harness/runtime.py` (`answer_safely`), `tests/test_app.py` |
| The examiner writes checks from the mold only and never sees the code. The builder never sees expected answers | `harness/examiner.py`, `harness/examiner_runner.py`, `tests/test_supervised.py`. Each Larkspur run's checks, the rules each check covers, the examiner's call, the mold hash and the gate's record of every attempt are in `checks/<scenario>__<run_id>/` |
| A change goes live without dropping a delivery (Halden) | `deliveries/halden-trail__01a27efa….csv`: 24 deliveries on 1.0.0, 23 on 1.1.0, none dropped |
| Spend is capped and booked from the provider's own charge | `harness/models.py`, `tests/test_models.py`, `ledger/model_calls.jsonl` (1.071539 USD in total) |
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
4. **Run 7's change never went live.** Check TC19 was labelled R11 but turned on R13. Five builds fixed the wrong rule and the builder stopped, so 1.0.0 served the whole shift. The gate now names the fields a failed check got wrong (`50fa2b9`). That change is tested, but no live run has used it yet.
5. **Run 7's app resolved nothing.** Of 311 deliveries, 267 were escalated and 43 asked for more information. The rules in the mold were right, but `app.py` read the real tickets with guessed field names and values. The builder had only ever seen tool schemas, and the examiner's checks only test `rules.decide`, so the gate could not see it. The builder now shows the model real calls from the client's earlier runs (`1f50c07`). That is tested, but not yet measured live.
6. **One of 7 hidden requirements was not found** (run 4 debrief), and 23 of 40 questions repeated an earlier answer.
7. **The examiner decides how many checks to write,** and nothing forces at least one check per rule. 31 of 92 planted bugs survived.
8. **Builds and gates run on my laptop,** not in an isolated sandbox.
9. **Examiner calls are not tagged with their run** in `model_calls.jsonl`. I matched them to runs by time (RESULTS.md).
10. **GitHub from this machine times out at times.** Run 7's issue was never closed because of it, and run 6's repo `larkspur-pantry-88db2e91` stayed empty. The empty repos `larkspur-pantry-45c920e2`, `-44e67e65` and `-fb9e10df` are from runs that never released.
11. **One test was flaky once** (`test_release_from_the_home_is_gated_pushed_reported_and_closed`, a JSONDecodeError). It passed on the rerun and in every full run since.
12. **The ledger's build `cost_usd` is a running total** per order, not the cost of one attempt. `summarize_results.py` no longer sums it.
13. **The Halden runs' checks were not kept.** Their run folders hold no `checks/` or `gates/` files, so `checks/` covers the Larkspur runs only. The Halden gate results are in its ledger rows.

## A note to the client (Larkspur Pantry)

Your app is live and safe. In its first shift it answered every one of 311 tickets exactly once, and it never moved money or changed an order on a guess. It also did not solve them. Almost every ticket went to a person or asked the customer for more detail, because the app misread how your helpdesk and order system label things. I have fixed how the harness learns those labels, and the next build is checked against your real tickets. I would not let it act on refunds on its own until one more shift shows it resolving missing-meal and skip tickets correctly. Until then, keep one person on the queue it hands over.
