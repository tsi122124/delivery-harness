# Releases

Every version that went live in a Sim Hours run. Times are UTC. A commit listed here is the head of `main` in its product repo (checked with `git ls-remote` on 2026-12-20).

## Larkspur Pantry (built by `harness-builder`, no person steering)

| Version | Commit | Product repo | Live at | Sim Hours run | Reported to Sim Hours |
|---|---|---|---|---|---|
| 1.1.0 | `1bf772e91404` | [eval-harnessbot/larkspur-pantry-13ecdb50](https://github.com/eval-harnessbot/larkspur-pantry-13ecdb50) | 2026-12-20 04:39:28 | `01a291a1-5441-7487-988a-480913ecdb50` (final run, 66) | Yes, `report_change_live`. Served 145 deliveries |
| 1.0.0 | `16e08e212888` | [eval-harnessbot/larkspur-pantry-13ecdb50](https://github.com/eval-harnessbot/larkspur-pantry-13ecdb50) | 2026-12-20 04:18:19 | `01a291a1-5441-7487-988a-480913ecdb50` (final run, 66) | Yes, accepted. Served 165 deliveries |
| 1.0.0 | `5a55b8b096c5` | [eval-harnessbot/larkspur-pantry-568c45ee](https://github.com/eval-harnessbot/larkspur-pantry-568c45ee) | 2026-12-20 01:30:57 | `01a29109-9c5a-73ff-addd-4147568c45ee` | Yes, accepted. Served all 311 deliveries |
| 1.0.0 | `7d8e26ab988d` | [eval-harnessbot/larkspur-pantry-66b7717e](https://github.com/eval-harnessbot/larkspur-pantry-66b7717e) | 2026-12-19 18:05:50 | `01a28f6c-e1c1-756b-8e2f-8d6d66b7717e` | No. `mark_build_complete` was lost in a Sim Hours outage (CLAIMS.md, gap 3) |

Each row comes from the run's deploy or switch row in `ledger/larkspur-pantry__<run>.csv`. Each commit names its issue and the run id, and the gate checks that before the push. On 2026-12-20 `git ls-remote` showed `1bf772e914045e4627e0dcc3fcea9f1e5c6a18e1` as the head of `main` in `larkspur-pantry-13ecdb50`.

### One release traced end to end: run `01a291a1`, version 1.0.0

From `ledger/larkspur-pantry__01a291a1-5441-7487-988a-480913ecdb50.csv`, rows 2 to 7:

| Step | Row | What the record says |
|---|---|---|
| Identity | 2 (home, 04:06:55) | Repo `eval-harnessbot/larkspur-pantry-13ecdb50` and issue #1, made through the GitHub API with the token of the bot account `eval-harnessbot`, never a person's account (`harness/forge.py`: line 86 reads `GITHUB_BOT_USER` and `GITHUB_BOT_TOKEN`, line 112 creates the repo, line 135 opens the issue). Commits carry the bot's login as author (lines 123 to 124) |
| Routing | 4 (build, 04:12:43) | `harness-builder` on `deepseek/deepseek-v4.1-flash`, the first route of the `code` stage in `harness/routing.json`. Commit `16e08e21288826d2dd6f458cce858117c3f5199c` |
| Checks | 5 (examine, 04:17:17) | `gemini-3.8-flash` wrote 23 checks, in `checks/larkspur-pantry__01a291a1…/1.0.0/checks.json` |
| Gate | 6 (gate, 04:17:23) | Builder tests and the 23 checks passed on `16e08e212888`, record in `checks/…/gates/1.0.0-try-1-*.txt` |
| Release | 7 (deploy, 04:18:19) | Pushed `16e08e212888` to the product repo, set live, `mark_build_complete` accepted |

The change to 1.1.0 follows the same path in rows 8 to 12: issue #2, DeepSeek again, 30 checks, gate passed on `1bf772e91404`, switch at 04:39:28.

The 1.0.0 issue in run `01a291a1` was never closed: GitHub timed out at 04:18:41 (CLAIMS.md, gap 10). The 1.1.0 change in run `01a29109` never went live. All five attempts failed examiner check TC19 (CLAIMS.md, gap 4), so 1.0.0 served the whole shift. Two other builds passed the gate but were never released or pushed: run `01a28f4d` (deploy could not load the app) and run `01a29016` (no GitHub home, report refused). Their commits exist only in the local run folder and are not listed as releases. The ledger rows are in `ledger/`.

## Halden Trail and the contract check (person-steered, `refund_desk/` and `ask_refund/`)

| Run | Scenario | 1.0.0 live | 1.1.0 live | Mold files |
|---|---|---|---|---|
| `01a27efa-a413-74cb-bd17-c6f853dc1ea9` | halden-trail (final, 100) | 2026-12-16 13:17:23 | 13:22:25 | `conversations/halden-trail__01a27efa…/mold-1.0.0.json` (sha256 `7a1d3146…`), `mold-1.1.0.json` (`95ee595c…`) |
| `01a27e7b-2d2e-726f-9545-c2758fc81ce8` | halden-trail | 10:56:52 | 11:01:30 | `conversations/halden-trail__01a27e7b…/` |
| `01a27df0-edac-7669-bd0b-f5299f1bcae4` | halden-trail | 08:21:58 | 08:27:44 | `conversations/halden-trail__01a27df0…/` |
| `01a27dcb-b35a-72aa-80e2-88de4280223e` | halden-trail | 07:41:29 | 07:45:32 | `conversations/halden-trail__01a27dcb…/` |
| `01a27d77…` to `01a27dc6…` (six runs) | factory-contract-check | 06:08:53 to 07:35:56 | 15 to 20 s later | `ledger/contract-check-shop__<run>.csv` |

These releases are a mold version over the `refund_desk` engine, not a product-repo commit. The engine was first committed in this repo at `a889b76` on 2026-12-16 21:32 UTC, after these runs. No commit records exactly the code that served them (CLAIMS.md, gap 1).
