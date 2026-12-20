# Implementation and acceptance

Start with the end-to-end Graph scenario. M1 and M2 can proceed independently against [openapi.yaml](openapi.yaml). The milestones describe work to implement. They do not imply passing builds.

## M0 · Freeze the interface

- Validate the eight HTTP operations. Align frontend fixtures and FastAPI responses with the same schemas. Use execution_id throughout polling. Every submission carries an `Idempotency-Key` header, as batch notes do.
- Preserve Lumen's existing batch list. Confirm the selected IDs are sent on each message. Keep raw model actions internal.
- Choose configurable limits for query duration, returned bytes, chart points and model calls. Record defaults in the service configuration (`assistant-service/app/config.py`).
- Add `VITE_ASSISTANT_BASE_URL` and `VITE_ASSISTANT_MOCK`, each falling back to the existing setting. Set up an isolated, reproducible environment for the service.

## M1 · React

- Start from feature/assistant, derived from feature/batches-page. Reuse its API wrapper, navigation, batch controls, existing mock switch and TanStack Query conventions.
- Implement [UX.md](UX.md). Load the Plotly basic bundle lazily and render Markdown with a safe renderer. Both must be bundled for offline deployment. Put polling behind one hook. Use a 2-second initial interval while active and stop on terminal states. Keep fixtures behind the same client contract.
- Verify keyboard selection, mobile layout, offline chart assets, fullscreen, PNG export, restore, rename, delete, cancellation and retry.

## M2 · FastAPI and PostgreSQL

- Add one isolated assistant service. Use a synthetic database, scripted model and local HTTP configuration. Implement both database roles, migrations and the bounded loop in [LLM_PROTOCOL.md](LLM_PROTOCOL.md).
- Seed batch-0419 and batch-0420 with distinct run IDs. Both have analysis_a. Only the first has analysis_b. Include an unauthorized third run with an unmistakable outlier.
- For batch-0419 seed paired latency values (10,14), (14,16), (46,50) for iterations 0, 1 and 2 in an `iteration` column. Expected means are 12, 15 and 48 ms. For batch-0420 use (9,11), (12,14), (14,16). Expected means are 10, 13 and 15 ms.
- Verify a query without a run filter returns only authorized, selected rows. Test joins, denied columns, writes, timeouts, result limits and cancellation races. Verify access revocation on stored history.

## M3 · End-to-end demo

Run the UI with mocks disabled against the local service and real synthetic PostgreSQL. Only model inference is scripted. Complete the demonstration in [PRODUCT.md](PRODUCT.md). Verify query results independently. The comparison should show the largest change at iteration 2, a 33 ms difference. Missing analysis_b must be disclosed.

## M4 · Regression and handoff

Exercise malformed JSON, clarification, repeated SQL, empty results, expired result IDs, oversized charts, lost polling, double submission (same Idempotency-Key), restart and late completion after cancellation. Record tested commands, results and remaining gaps. Verify the existing Data and Batches workflows still work.

## M5 · On-prem integration

Confirm actual relation names, metadata completeness flags, ownership mapping, identity propagation and database isolation. Verify the gateway forwards all eight routes. Benchmark a representative large table under concurrent ingestion. Test the real model on known-answer prompts across all modes. Measure JSON validity, semantic SQL accuracy, result accuracy and latency separately. Never enable generated SQL against real data before verifying scope enforcement.
