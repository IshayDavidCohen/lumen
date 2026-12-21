# Regression and handoff (M4.5)

What was exercised before handoff, how to repeat it, and what remains open. Everything ran against synthetic data: the compose stack in this folder (PostgreSQL, RabbitMQ, Celery worker and Beat) and Lumen's Vite dev server with batches and ingestion mocked. Inference is the scripted model (`dev/scripted.py`); no real model was called.

Recorded on 2026-12-21 for M4.5, at the commit that updates this file.

## How to repeat it

| Layer | Command | Result |
|---|---|---|
| Service tests | the `pytest` run in [README.md](README.md#run-the-tests) | 270 passed, 0 skipped |
| Frontend types | `npx tsc --noEmit -p .` (repository root) | clean |
| Frontend unit tests | `npx vitest run` (repository root) | 27 passed |
| Live API checks | `python3 scripts/live/api_check.py` | 163 passed |
| Live browser checks | `sh scripts/live/run.sh` (runs the API checks first, then every `ui_*.py`) | 47 passed: demo 7, scroll 4, visual 24 (both themes), existing workflows 12 |

The live checks need the demonstration environment running:

```sh
docker compose -p lumen-assistant -f assistant-service/compose.yaml up -d --build
VITE_MOCK=true VITE_ASSISTANT_MOCK=false VITE_ASSISTANT_BASE_URL=http://localhost:8100 npx vite --port 5173
```

`api_check.py` calls the API as the browser does (Origin, `Content-Type`, `Idempotency-Key`) and validates every response against `openapi.yaml`. It needs Python 3.10+ with PyYAML and jsonschema. Its resilience sections stop, kill and restart compose services (`worker-killed` waits out the 120 s lease), and the revocation check removes and restores `synthetic-user-1`'s access to batch-0420. The `ui_*.py` scripts run headless Chromium in `mcr.microsoft.com/playwright/python:v1.49.1-jammy` and save screenshots to `live-out/`. They leave test conversations in the history.

## Scenarios

The scenarios IMPLEMENTATION.md requires for M4, then the M3 demonstration they build on.

| Scenario | Service tests | Live check (`api_check.py` section) | Outcome |
|---|---|---|---|
| Malformed JSON | `test_malformed_json_is_repaired_once`, `…_after_repairs_fails` | `m4-model` | One format repair, then completes with a chart; a model that never returns JSON fails with "The model returned an invalid response." |
| Clarification | `test_clarification_normal_mode_and_missing_data` | `m4-model`, `demo` | Options, no chart, when nothing has been plotted yet |
| Repeated SQL | `test_stalls_and_exhausted_budgets_end_with_a_disclosed_summary[#repeat]` | `m4-model` | Repeat detection stops the loop; the answer starts "I ran out of steps" and says it is incomplete |
| Empty results | `test_empty_result_keeps_session_readable`, `test_an_empty_result_is_answered_without_another_model_call` | `m4-model` | Graph and Analyze both say no rows and draw nothing; earlier turns stay readable |
| Truncated, not empty | `test_a_first_row_over_the_byte_limit_is_…`, `test_a_partial_result_too_large_to_preview_…` | none | Never reported as "no rows" |
| Expired or unknown result IDs | `test_invalid_figures_get_feedback_and_the_model_corrects_them[#foreign]` | `m4-model` | A chart citing a result from another reply is rejected with the IDs of this reply, and the model corrects it |
| Oversized charts | `test_oversized_chart_asks_for_aggregation` | `m4-oversize` (a worker with `ASSISTANT_LIMITS={"chart_max_points": 5}`) | 12 raw points are refused; the model aggregates to 3 |
| Lost polling | none: the client hook `useAssistantExecution` handles it | `ui_visual.py` (browser) | "Connection lost. Checking status…" while polls fail; polling resumes and Stop works afterwards |
| Double submission | `test_idempotency_key`, `test_missing_or_malformed_idempotency_key_is_a_422` | `m4-idempotency`, `controls` | Four concurrent submits with one key make one execution and one turn; a replay returns it; another body with that key is 422 |
| Restart | `test_celery_stack.py` (worker killed before and after the claim, duplicate message), lease and recovery tests in `test_execution_db.py` | `m4-restart`, `worker-stopped`, `worker-killed`, `api-down`, `db-down` | A reply running through a RabbitMQ restart completes, and so does one submitted meanwhile; a full service restart keeps history. A stopped worker leaves replies queued, then completes them. A killed worker's message is redelivered and skipped (never re-run); recovery fails the reply once the lease expires (143 s with the 120 s lease and 30 s Beat interval), and Retry completes it. The API down refuses connections, then recovers. The database down answers 503 with a readable message |
| Late completion after cancellation | `test_cancellation_during_inference_wins_over_the_late_reply`, `test_an_expired_lease_fences_the_stale_worker_…`, `test_cancellation_during_save_retries_wins` | `m4-cancel` | A reply cancelled during the model call stays cancelled and stores nothing. Cancelled during SQL, the query runs to its time limit, the scope grants are removed and nothing is written. Cancelling a completed reply keeps the result |
| Demonstration (M3) | `test_api_db.py` | `demo`, `controls`, `revoked`, `ui_demo.py` | Matches PSQL computed independently: batch-0419 12/15/48 ms, batch-0420 10/13/15 ms; the largest change is at iteration 2, 33 ms. A question about analysis_b ends with "Coverage: analysis_b is missing for batch-0420." |

## M4.5 changes in behaviour

The HTTP contract, frontend and model protocol are unchanged, and every check above passes as before. Two timings changed by design:

- **Stop** takes effect at the next checkpoint (before each model call and query). The UI shows "cancelled" immediately and nothing is written, but a model call or query already in flight runs to its own timeout (60 s and 10 s by default) before the worker moves on. M4 abandoned them at once.
- **A crashed worker's reply** fails after the lease (120 s) plus the Beat interval (30 s), instead of about 33 s. The lease has no heartbeat, so it must outlast the longest step plus the save retries (`Limits` checks this). Beat schedules recovery, but a worker runs it: with every worker down, nothing is recovered until one returns.

## Frontend

| Check | Script | Outcome |
|---|---|---|
| Demonstration in the browser | `ui_demo.py` | Graph, follow-up, history, Analyze, reload mid-reply then Stop, `#fail` then Retry; no 5xx and no console errors |
| Scroll pinning | `ui_scroll.py`, `components/assistant/followBottom.test.ts` | A composer growing by eight lines keeps a pinned conversation at the bottom; a reader scrolled up is not moved when it grows or shrinks |
| Light and dark themes | `ui_visual.py` | Conversation, fullscreen chart, PNG download inline and fullscreen (a valid PNG), failed reply with Retry, API unreachable toast, 503 toast with the service's message, lost polling, Stopped; restricted conversation listed and opened with its turns hidden |
| Existing workflows | `ui_existing.py` | Dashboard, Ingest, Topology and Datasets render. Batches search and open a batch; a parsed file opens its iteration in Data with the filter loaded, and Execute runs it. Data runs on its own. "Open in Assistant" preselects the batch. No console errors |

Fixed during M3 and M4: a growing composer no longer leaves a pinned conversation 192 px above the newest reply (`e1b63c6`), and a fullscreen chart no longer repeats its title (`745c6af`).

## Remaining gaps

For M5 or later, none blocking the synthetic demonstration:

- **Real model untested.** JSON validity, SQL accuracy, result accuracy and latency of the on-prem model are unmeasured (M5). `assistant/infrastructure/llm.py` is verified only against an httpx mock transport.
- **Real schemas, identity and outbox.** Relation names, metadata completeness flags, ownership mapping, identity propagation and the production outbox are synthetic stand-ins (M5); [INTEGRATION.md](INTEGRATION.md) lists what to verify on site. Generated SQL must stay disabled against real data until scope enforcement is verified there.
- **Gateway.** Forwarding of the eight routes is unverified (M5). Locally CORS admits only `http://localhost:5173`; other origins need `ASSISTANT_CORS_ORIGINS` (`dev/app.py`).
- **Scale.** No benchmark on a large table under concurrent ingestion (M5).
- **Mock batch status.** In mock mode batch-0419's files are queued, so the picker warns that its data may be incomplete, while the synthetic analyses are complete. Only batch-0419 and batch-0420 exist in both the mock batch list and the synthetic database; the other mock batches get "Unknown batch".
- **One browser user.** The frontend never sends `X-Lumen-Dev-User`; second-user behaviour is covered by the service tests and API checks only.
- **Restricted conversation.** It opens like an empty conversation, without saying why its turns are hidden. This is the approved M2 behaviour.
- **Not exercised by script.** Mobile and narrow layouts, keyboard-only navigation and screen readers. Rename and delete from the sidebar menu were exercised through the API, not the menu.
- **Data links.** Mock Data answers "no matching mock table found" for pipeline tables such as `FlowParser`. This predates the Assistant (`stepTarget` and the Data mock are unchanged on this branch).
