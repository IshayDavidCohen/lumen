# Model protocol · v2.1

The provider receives a prompt and returns text. A scripted adapter simulates that interface locally. The orchestrator validates exactly one JSON object per response against a strict Pydantic union keyed by action. Reject unknown fields and free-form wrappers. Only the service executes SQL.

## Prompt assembly

Include the mode, allowed actions, user request, authorized batch mapping, relevant table schemas and units, compatible recent messages, and compact observations. Treat row values and user text as untrusted data. Keep instructions separate from data. Never include credentials, raw figure arrays or unrelated history. On a batch change, remove stale observations and resolve the new scope before answering. An earlier turn enters the context only when every batch it used is in the current selection, and then whole (request, reply, chart SQL and figures) or not at all: A then A+B keeps A; A then B, or A+B then B, drops it; clearing the selection keeps only turns that used no batches. Authorized turns stay visible in the conversation either way.

## Three possible actions

**execute_sql** requests one investigation step. Store its bounded result under an execution-local ID. Append an observation and ask the model for the next action.

```json
{"action":"execute_sql","sql":"SELECT iteration, AVG(latency_ms) AS mean_ms FROM analysis_a GROUP BY iteration ORDER BY iteration"}
```

This synthetic relation is already restricted to the selected run. Send the model a compact observation such as the following.

```json
{"result_id":"r1","columns":["iteration","mean_ms"],"rows":[[0,12],[1,15],[2,48]],"row_count":3,"truncated":false}
```

A preview can be smaller than the stored result. Mark partial previews explicitly. Use null for unknown total count. Never infer population statistics from a truncated preview. Ask for a SQL aggregate instead.

**query_and_plot** combines one query and one figure in a single model response. Bind against this query's result and finish. No generated statistical claims before seeing the result: the reply text is empty, and the service writes the chart note from the parsed SQL (aggregates, grouping, relations, filter). If only the figure was invalid, the model may resend the same SQL with a corrected figure; the service rebinds the stored result instead of running the query again.

```json
{"action":"query_and_plot","sql":"SELECT iteration, AVG(latency_ms) AS mean_ms FROM analysis_a GROUP BY iteration ORDER BY iteration","figure":{"data":[{"type":"bar","x":"$iteration","y":"$mean_ms"}],"layout":{"title":{"text":"Mean latency by iteration (ms)"}}}}
```

**final_answer** finishes with Markdown, zero or more figures referencing existing results and, optionally, response choices.

```json
{"action":"final_answer","content":"Iteration 2 had the highest mean latency at 48 ms. This comparison does not establish a cause.","artifacts":[{"type":"plotly","result_id":"r1","figure":{"data":[{"type":"bar","x":"$iteration","y":"$mean_ms"}],"layout":{"title":{"text":"Mean latency (ms)"}}}}]}
```

To ask the user for information, finish with `final_answer` and add `options`. The service stores them as `Content.options`, and the UI offers them as choices for the next reply. The user's reply, a choice or free text, starts a fresh execution.

```json
{"action":"final_answer","content":"Which latency measure should I plot?","options":["Processing","End-to-end"]}
```

## Policy and rendering

| Mode | Actions | Proposed SQL budget |
|---|---|---|
| Normal | final_answer without figures | 0 |
| Graph | All three, prefer query_and_plot | 2 |
| Analyze | execute_sql, final_answer | 8 |

Every mode may answer with `options`. Budgets and the other limits are configurable. Their defaults live in `assistant-service/app/config.py`.

Graph should produce a figure or a clear explanation. Analyze can attach multiple figures. During initial development support scatter, line via scatter mode, and bar. Resolve x and y bindings only against the named result. An optional `group` binding splits the rows into one trace per distinct value, named by that value, so one figure can compare batches:

```json
{"data":[{"type":"bar","x":"$iteration","y":"$mean_ms","group":"$batch_id"}],"layout":{"title":{"text":"Mean latency by iteration (ms)"},"barmode":"group"}}
```

Supported trace fields: `type`, `x`, `y`, `group`, `name` (not with `group`), `mode` (scatter), `orientation` (bar). Layout fields: `title`, `xaxis` and `yaxis` (`title`, `type`), `barmode`, `showlegend`. Several bar traces default to `barmode: group`. Validate column names, compatible lengths and types. Reject literal measurement arrays from the model, foreign result IDs, unsupported fields and external resources. Emit ordinary Plotly arrays to React. Use a service-controlled chart configuration.

Keep chart data separate from the model preview. If a full chart exceeds its own limit, request aggregation or a narrower range. Never silently plot the first page. Record the source batch IDs and a short transformation note.

## Failure handling

Enforce a total deadline and model-call cap as well as SQL limits. Count rejected attempts. Permit at most two format repairs per execution. Give sanitized feedback for syntax errors, reject unauthorized queries, and stop repeated requests that make no progress. Never run partial JSON. Check cancellation before calls and before persisting results.

The last model call is reserved. When the SQL or model-call budget runs out, or two steps in a row make no progress, the service asks once for a `final_answer` that summarizes only the evidence observed so far, and appends a statement that the answer is incomplete. A timeout fails the execution and says coverage is incomplete.

The service discloses missing coverage itself, whatever the model wrote, in Graph and Analyze. It covers the analyses relevant to the investigation: every approved analysis a query referenced, including a query that failed or returned nothing, and every approved analysis the request names. Each one not available for every selected batch is listed after the answer (for example "Coverage: analysis_b is missing for batch-0420."). A chart note lists the gaps of the analyses its own query read.
