# Lumen Assistant · MVP

A user opens a batch, asks a question and gets a reproducible calculation or an interactive graph without exporting files. The assistant works over the tables already produced by the ETL pipeline. It cannot recover measurements discarded during ETL.

## What each mode promises

| Mode | Example | Expected behavior |
|---|---|---|
| Normal | “Explain what p95 means.” | Answer from conversation context. No database queries for measurements. |
| Graph | “Plot mean latency by iteration.” | Produce an inline interactive graph, or explain what is missing. |
| Analyze | “Which iterations account for the latency increase?” | Investigate with bounded SQL queries. Report evidence, uncertainty and optional supporting graphs. |

Graph and Analyze require at least one batch. The user can compare batches. Only compare compatible measurements with the same units and aggregation level. Describe any gaps in coverage.

## First demonstration

1. Open Assistant from batch-0419. Select Graph and request mean latency by iteration.
2. Verify the result against an independently computed fixture. Expand, zoom and download the chart.
3. Ask to exclude iteration 2 (iterations are zero-based). A new reply contains a second graph. The first stays intact.
4. Add batch-0420 and select Analyze. Ask what changed. Check that each reported measurement belongs to the correct batch.
5. Reload. Restore the conversation, both figures and the selection used for each message.

## Scope boundary

Keep the existing Data page, manual SQL editor, charts and ingestion workflows intact. Defer dashboards, graph libraries, explicit revision management, table pickers, automatic profiling, arbitrary code execution, SSE and viewport-based data loading. A large result should produce an actionable request to narrow or aggregate the data.

See [UX](UX.md), [architecture](ARCHITECTURE.md), [model protocol](LLM_PROTOCOL.md), [HTTP contract](openapi.yaml) and [implementation milestones](IMPLEMENTATION.md).
