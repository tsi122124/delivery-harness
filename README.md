# Delivery harness

A harness that takes a software order from a client in Sim Hours and runs it end to end. It asks the client's people what they need, writes that down as a mold of sourced rules, gets an app built, gates it on checks the builder never saw, puts it live, serves the client's tickets with exactly-once safety, and changes it under traffic without dropping a delivery.

It implements Factory contract v1 (`describe`, `submit_order`, `order_status`, `deliver`) over the Sim Hours relay.

- **How it works:** [DESIGN.md](DESIGN.md)
- **What it cost and how long it took:** [RESULTS.md](RESULTS.md)
- **What I claim and what is still weak:** [CLAIMS.md](CLAIMS.md)
- **Every release:** [RELEASES.md](RELEASES.md)
- **The records behind every figure:** [ledger/](ledger/), [deliveries/](deliveries/), [conversations/](conversations/), [mutations/](mutations/)

## Run it

Python 3.12 on Windows or Linux.

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt     # .venv/bin/pip on Linux
cp .env.example .env                              # then fill in the relay key, model keys and bot account
.venv/Scripts/python -m harness.relay             # connects out to Sim Hours and serves the contract
```

The relay keeps running and serves every run started from the Sim Hours page. Run data goes to `workdir/runs/<run_id>/`, one SQLite store and one product folder per run. That folder is not committed, and `scripts/export_records.py` copies its records into the committed folders.

```bash
.venv/Scripts/python -m pytest tests -q             # the harness's own tests
.venv/Scripts/python scripts/export_records.py      # workdir -> ledger/, deliveries/, conversations/
.venv/Scripts/python scripts/summarize_results.py   # the figures RESULTS.md quotes
.venv/Scripts/python scripts/plant_bugs.py <release> <package> <checks.json> <name>   # the planted-bug record
.venv/Scripts/python scripts/replay_build.py <recorded product dir> --label <name>   # rebuild offline from a recorded run
```

`workdir/MODELS_OFF` (an empty file) stops every model call at once.

## Coding harnesses and models registered

| Harness | What it builds | Models |
|---|---|---|
| `harness-builder` (`harness/builder.py`) | Apps for clients the harness has no app for, such as Larkspur Pantry. No person steers it | Routed per stage by `harness/routing.json`: DeepSeek V4.1 Flash first, GPT-6.1 Terra as the fallback and for stalled builds, both through OpenRouter |
| `examiner` (`harness/examiner.py`) | The release checks, from the mold alone. It never sees the code | Gemini 3.8 Flash (free), then GPT-6.1 Terra on OpenRouter. Gemini 4 Hydrogen was dropped after seven HTTP 503s in a row (RESULTS.md) |
| `tsion-harness` (the pipeline itself) | Nothing. It asks, gates, deploys, switches and records | None |
| Person-steered (`harness/supervised.py`) | The Halden Trail refund desk (`refund_desk/`) and the contract-check app (`ask_refund/`), written by me with Claude Code | Not routed through the gateway, so their model use is not in the ledger (see CLAIMS.md) |

Every model call goes through `harness/models.py`. It enforces a budget on the program team's $3 a week OpenRouter key: $0.15 per call, $0.60 per run, and a stop at $2.00. It books the provider's real charge and logs each call, without its prompt, to `workdir/model_calls.jsonl`, copied to `ledger/model_calls.jsonl`.

## What is mine and what is borrowed

I wrote all the code in `harness/`, `refund_desk/`, `ask_refund/`, `scripts/` and `tests/` with Claude Code as my pair. I copied no code from other projects. These ideas come from public work, credited here:

- **[DUBSOpenHub/dark-factory](https://github.com/DUBSOpenHub/dark-factory)** (MIT). Checks written by a separate agent and kept out of the builder's reach, a hash of what they were written from, an examiner from another model family, and failure feedback that shows only which check failed. My versions are in `harness/examiner.py`, `harness/examiner_runner.py` and the gate in `harness/pipeline.py`.
- **[strongdm/attractor](https://github.com/strongdm/attractor)** (Apache-2.0). A per-stage model "stylesheet" and a gate with retry. My version is `harness/routing.json` with a reason on every route, and the attempt loop in `harness/builder.py`.
- **Escalating to a stronger model after repeated failures,** an idea I first read about in a review of OctopusGarden. I couldn't verify that project, so I cite it as an idea only. My version is the `code_strong` stage.

These parts are my own design: the relay front door, the exactly-once delivery store (`harness/store.py`), the guard on every world call (`harness/guard.py`), the version-pinned releases and pointer switch (`harness/supervised.py`, `harness/pipeline.py`), the budget gateway (`harness/models.py`), the bot-owned product repos (`harness/forge.py`) and the free pre-gate checks (`harness/builder.py`).

## Limitations

The main ones are listed here. The full list, each with its evidence, is in [CLAIMS.md](CLAIMS.md).

- Builds, tests and the gate run on the same machine as the harness, not in an isolated sandbox.
- The examiner decides how many checks to write, and nothing forces at least one check per rule.
- A build's quality depends on a cheap model, so some builds need retries. Larkspur runs 1 to 6 never reached acceptance. Run 7 did and scored 56, but its app resolved none of its 311 tickets on its own. The final run, run 8, scored 66: accepted, the change live, every delivery exactly once, but 11 of 42 graded tickets right (CLAIMS.md, gaps 3 to 7).
- The examiner's checks test the decision function, not how the app reads a real ticket, so the gate passed builds that misread real tickets (DESIGN.md section 4).

## Results

| Scenario | Final run | Score | Records |
|---|---|---|---|
| Halden Trail (interim) | `01a27efa` | 100 | `ledger/`, `deliveries/`, `conversations/halden-trail__01a27efa…/` |
| Larkspur Pantry (Final 1) | `01a291a1` | 66 | `ledger/debrief-larkspur-01a291a1.json`, RELEASES.md, RESULTS.md, `checks/larkspur-pantry__01a291a1…/` |
