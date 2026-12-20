# Design

This is how my delivery harness takes an order from Sim Hours, finds out what the client needs, gets an app built, checks it with tests the builder never saw, puts it live, and changes it under traffic. Every module named here is in `harness/`.

```
Sim Hours ──relay──> relay.py ──> contract.py  (describe, submit_order, order_status, deliver)
                                     │                         │
                         submit_order│                         │deliver / webhooks
                                     v                         v
                               pipeline.py               runtime.py ──> live version's app
                 discover → mold → build → examine → gate → deploy → mark_build_complete
                     │          │       │        │                          │
               ask_person   builder.py  │   examiner.py           guard.py (every world call)
               (60/order)   models.py ──┘   (another model)        store.py (exactly once)
                            routing.json
```

## 1. Front door

`relay.py` connects out to Sim Hours and long-polls the endpoint inbox: `endpoint_inbox_next → ack → handle → endpoint_reply`. Each item runs in its own task, so a slow delivery never blocks the next one. `contract.py` implements the four Factory contract v1 tools, and it doesn't know or care how a call arrived.

`submit_order` records the order once in `store.py` (`order_id` is the primary key, so a repeated order returns the first one unchanged) and starts the pipeline in the background. It replies within the relay's deadline, well before the build is done. `order_status` reads the order's current stage and note.

## 2. Discovery and the mold

Discovery has two rounds, and both go through `ask_person`, capped at 60 questions per order.

1. **Fixed questions** that every client gets: what must go to a person, what success means, limits, approvals, exceptions. I wrote these from the Halden and contract-check runs.
2. **Follow-ups** written by a model from round 1's answers, the world's tools and its policy pages. There are at most 20, and never more than the budget has left.

Every question and answer is logged to `conversations.jsonl`, and the repo copies are in `conversations/`. Then a model writes the mold, and `builder.parse_mold` refuses one that doesn't meet these rules:
- every rule has an `id`, the `rule`, its `source` (who said it, or which policy page), `default: true|false` and a `reason`;
- a rule nobody stated, such as a sensible default, is marked `default: true`;
- the decision interface describes the decision only, with exclusive action values. Tool names, arguments and reply wording stay out, because the examiner tests decisions, not formatting. I learned this from Larkspur run 1, where the examiner and the code disagreed on format, not on the business.

### Discovery trace for the final run (`01a291a1`)

Files: `conversations/larkspur-pantry__01a291a1-5441-7487-988a-480913ecdb50/`. Line numbers are lines of its `conversations.jsonl`. The Sim Hours debrief found 5 of 7 hidden requirements (`ledger/debrief-larkspur-01a291a1.json`).

| Mold rule (1.0.0) | Source | Conversation | What the rule records |
|---|---|---|---|
| R3 cutoffs | declan | lines 26, 27, 29 | Tuesday boxes close Sunday 18:00, Thursday boxes Tuesday 18:00, Saturday boxes Thursday 18:00, Irish time |
| R8 missing item | aoife | lines 31 to 35 | Refund to the card at the meal's price, within 7 days, never above the remaining amount |
| R9, R10 spoiled item | aoife | lines 31 to 35 | Store credit only with a photo, otherwise ask for a photo and move no money |
| R11 office orders | tomas | lines 36 to 40 | Customer ids starting `office-` need Tomás's approval in #office-orders first |

The change order is in `change-request-larkspur-change-1.json`: refunds for missing items over €20 need Aoife's approval, spoiled items with a photo are refunded to the card, and Thursday's cutoff moves to Tuesday 12:00. So in `mold-1.1.0.json`, R3 says Thursday boxes close **Tuesday 12:00**, R10 refunds to the card, and R15 is new. Two records do not trace cleanly, and CLAIMS.md lists both (gap 14). R3 in 1.1.0 keeps Declan as its source and his old 18:00 quote, though the 12:00 comes from the change order. R8 asks for the meal to be named and refunds the whole order line, which is stricter than Aoife's words.

## 3. Stages and routing

Every model call goes through one gateway, `models.py`. `routing.json` names the models to try for each stage, in order, with a reason for each one.

| Stage | First choice | Fallback | Why |
|---|---|---|---|
| questions | DeepSeek V4.1 Flash | GPT-6.1 Terra | Short, structured output. The cheapest capable model is enough |
| mold | DeepSeek V4.1 Flash | GPT-6.1 Terra | Needs reasoning over 40 answers. DeepSeek did it for about $0.02 |
| code | DeepSeek V4.1 Flash | GPT-6.1 Terra | Long output. DeepSeek's output costs $0.48 per million tokens, against Terra's $5 |
| code_strong | GPT-6.1 Terra | DeepSeek | After 2 failed attempts, switch to a different model family instead of repeating the same mistake |
| examine | Gemini (free) | Terra on OpenRouter | A different model family from the builder, so the two don't share blind spots |

Before a paid call is sent, the gateway checks its worst-case cost (the estimated prompt plus `max_output_tokens`, at the listed price) against four limits: $0.15 per call, $0.60 per run, a stop at $2.00 of the $3 weekly key, and what OpenRouter's `/key` says is left. It books the real charge OpenRouter returns (`usage.cost`), not an estimate. Every attempt is appended to `workdir/model_calls.jsonl`, and the prompt is never logged, because prompts can carry customer text. The routing changes and their measured effects are in `RESULTS.md`.

## 4. The build, and where the checks live

`builder.py` is the coding harness, and no person steers it. It writes `rules.py` (a pure `decide(case)`), `app.py` (carries the decision out in the client's systems), tests and a README. It commits in the product's repo with a message that names the version's issue and the run.

Before a build counts as an attempt, **free checks** run locally at no model cost:
- the files compile;
- only the client's real tools are called, with real argument names, and never factory tools;
- the app loads the way deploy loads it;
- the builder's own tests pass.

A failing build gets up to 2 self-fixes and is never handed over broken.

**The examiner keeps builders out.** `examiner.py` asks a model from another family to write check cases from the **mold alone**. It never sees the code. The checks are stored in the run's folder under `checks/<version>/`, outside the product repo the builder works in, together with a SHA-256 of the mold they were written from. `scripts/export_records.py` copies them, with the gate's record of every attempt, into the harness repo under `checks/<scenario>__<run_id>/`, and each check lists the rules it covers. The gate (`pipeline.py`) runs the builder's tests and then the examiner's checks through `examiner_runner.py`, with pytest `--tb=no`. A rejected build learns which checks failed and their inputs, never the expected answers, so the gate stays a test whose answers the builder never saw. The builder gets 5 attempts.

**One check, the rule it covers, and what it misses.** In the final run, check `T13_MISSING_ITEM_VALID_BOUNDARY_DAYS` (`checks/larkspur-pantry__01a291a1…/1.0.0/checks.json`) covers R8. It sends `rules.decide` a missing-item case delivered exactly 7 days before `now`, with the meal named (`thai-curry`) and one order line of 2 at 1200 cents, and expects `refund_card` for 2400 cents. It proves the 7-day boundary is inclusive. It misses two things:
- It tests `decide` with an input the examiner wrote, never how the app reads a real ticket. Ticket LK-26 ("A meal was missing from my box LKO-26, 12.50 please.") named no meal, so the app escalated it, and the gate could not see that.
- It copies the mold's wording, so it refunds the whole line (2 x 1200). If one meal of the two was missing, Aoife's rule ("at the meal's price") would be 1200. A check written from the mold cannot be more right than the mold.

The final run's 23 checks cover R1 to R14. The debrief scored 11 of 42 graded tickets correct (`ledger/debrief-larkspur-01a291a1.json`).

## 5. Deployment and traffic

A release is the repo at the exact commit the builder named, extracted with `git archive`, so uncommitted edits never ship. `supervised.load_release` imports it under a module name unique to that release, so two versions can run side by side. `forge.py` pushes that exact commit to the product's own GitHub repo, which the harness's bot account owns, and closes the version's issue.

Every `deliver` is claimed in `store.py` by `request_id` (with a body hash) before any work starts, so a repeat, a duplicate relay message or a call arriving mid-switch can never act twice. `runtime.py` reads the live version **when the delivery arrives** and records `served_by_version` with the result. Every call the app makes to the client's world passes through `guard.py`:
- it validates the call against the tool's published schema;
- it gives every write a stable idempotency key;
- it retries outages until the delivery's deadline is near, but never retries a refusal;
- it logs the call with the version that made it.

## 6. The changeover

A change order doesn't start from scratch. The builder writes mold v(n+1) from the change request, the current mold in the repo and the answers already given, so every rule the change doesn't touch keeps its source. It then changes the current code, and the new version goes through the same free checks, examiner and gate, with a new issue and a new commit. The new release is loaded beside the live one, and when it's ready, `store.set_live` swaps the live pointer in one SQLite write. Only then does the harness call `report_change_live`. If the change never passes the gate, the pointer never moves and the old version keeps serving.

What happens to a delivery that arrives during the switch (`harness/contract.py`):
- Once a change order is past its build stage, a new delivery waits for the switch, polling every 0.25 s, for at most a third of its own deadline (`CHANGE_WAIT_SHARE`). So the changed behaviour applies to it if the switch is quick, and it is still answered in time if the switch is slow.
- The live pointer is read once, when the wait ends (`route_to_live_version`), so one version serves the whole delivery and is recorded as `served_by_version`.
- The delivery was claimed by `request_id` before the wait, so a repeat during the switch gets the first answer instead of a second action.

Measured in the final run (`deliveries/larkspur-pantry__01a291a1…csv`, switch at 04:39:28.278 UTC):
- LR-106 arrived at 04:38:57, waited its share, and was answered by 1.0.0 at 04:39:19, while 1.1.0 was still at the examiner.
- LR-107 and LR-108 arrived at 04:39:08 and 04:39:20, waited for the switch, and were answered by 1.1.0 at 04:39:31.
- 165 deliveries were served by 1.0.0 and 145 by 1.1.0, none dropped. Sim Hours scored 312 of 312 cases exactly once and 12 of 12 re-delivered cases consistent (`ledger/debrief-larkspur-01a291a1.json`).
- One failure: LR-87 at 04:35:09, before the switch. The connection to the client's world dropped while the app was working, the error came from outside the app's code, so `answer_safely` did not turn it into an honest "not finished", and the relay replied `internal_error`. Availability was 311 of 312 (CLAIMS.md, gap 15).

## What I would change

- Run the free checks and the gate in a fresh, isolated environment, such as a container, instead of on the harness's own machine.
- Write examiner checks per rule and require that every rule has at least one, instead of trusting the examiner's coverage.
- Keep a per-delivery cost figure, since only the build stages spend money today.
