# Releases

Every version that went live in a Sim Hours run. Times are UTC. A commit listed here is the head of `main` in its product repo (checked with `git ls-remote` on 2026-12-20).

## Larkspur Pantry (built by `harness-builder`, no person steering)

| Version | Commit | Product repo | Live at | Sim Hours run | Reported to Sim Hours |
|---|---|---|---|---|---|
| 1.0.0 | `5a55b8b096c5` | [eval-harnessbot/larkspur-pantry-568c45ee](https://github.com/eval-harnessbot/larkspur-pantry-568c45ee) | 2026-12-20 01:30:57 | `01a29109-9c5a-73ff-addd-4147568c45ee` | Yes, accepted. Served all 311 deliveries |
| 1.0.0 | `7d8e26ab988d` | [eval-harnessbot/larkspur-pantry-66b7717e](https://github.com/eval-harnessbot/larkspur-pantry-66b7717e) | 2026-12-19 18:05:50 | `01a28f6c-e1c1-756b-8e2f-8d6d66b7717e` | No. `mark_build_complete` was lost in a Sim Hours outage (CLAIMS.md, gap 3) |

Each row comes from the run's deploy row in `ledger/larkspur-pantry__<run>.csv`. Each commit names its issue and the run id, and the gate checks that before the push.

The 1.1.0 change in run `01a29109` never went live. All five attempts failed examiner check TC19 (CLAIMS.md, gap 4), so 1.0.0 served the whole shift. Two other builds passed the gate but were never released or pushed: run `01a28f4d` (deploy could not load the app) and run `01a29016` (no GitHub home, report refused). Their commits exist only in the local run folder and are not listed as releases. The ledger rows are in `ledger/`.

## Halden Trail and the contract check (person-steered, `refund_desk/` and `ask_refund/`)

| Run | Scenario | 1.0.0 live | 1.1.0 live | Mold files |
|---|---|---|---|---|
| `01a27efa-a413-74cb-bd17-c6f853dc1ea9` | halden-trail (final, 100) | 2026-12-16 13:17:23 | 13:22:25 | `conversations/halden-trail__01a27efa…/mold-1.0.0.json` (sha256 `7a1d3146…`), `mold-1.1.0.json` (`95ee595c…`) |
| `01a27e7b-2d2e-726f-9545-c2758fc81ce8` | halden-trail | 10:56:52 | 11:01:30 | `conversations/halden-trail__01a27e7b…/` |
| `01a27df0-edac-7669-bd0b-f5299f1bcae4` | halden-trail | 08:21:58 | 08:27:44 | `conversations/halden-trail__01a27df0…/` |
| `01a27dcb-b35a-72aa-80e2-88de4280223e` | halden-trail | 07:41:29 | 07:45:32 | `conversations/halden-trail__01a27dcb…/` |
| `01a27d77…` to `01a27dc6…` (six runs) | factory-contract-check | 06:08:53 to 07:35:56 | 15 to 20 s later | `ledger/contract-check-shop__<run>.csv` |

These releases are a mold version over the `refund_desk` engine, not a product-repo commit. The engine was first committed in this repo at `a889b76` on 2026-12-16 21:32 UTC, after these runs. No commit records exactly the code that served them (CLAIMS.md, gap 1).
