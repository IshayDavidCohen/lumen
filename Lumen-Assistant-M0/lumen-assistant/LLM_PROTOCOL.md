# Model protocol · v1

The provider receives a prompt and returns text. A scripted adapter simulates that interface locally. The orchestrator validates exactly one JSON object per response against a strict Pydantic union keyed by action. Reject unknown fields and free-form wrappers. Only the service executes SQL.

## Prompt assembly

Include the mode, allowed actions, user request, authorized batch mapping, relevant table schemas and units, compatible recent messages, and compact observations. Treat row values and user text as untrusted data. Keep instructions separate from data. Never include credentials, raw figure arrays or unrelated history. On a batch change, remove stale observations and resolve the new scope before answering.

## Four possible actions

**execute_sql** requests one investigation step. Store its bounded result under an execution-local ID. Append an observation and ask the model for the next action.

```json
{"action":"execute_sql","sql":"SELECT iteration_id, AVG(latency_ms) AS mean_ms FROM analysis_a GROUP BY iteration_id ORDER BY iteration_id"}
```

This synthetic relation is already restricted to the selected run. Send the model a compact observation such as the following.

```json
{"result_id":"r1","columns":["iteration_id","mean_ms"],"rows":[[1,12],[2,15],[3,48]],"row_count":3,"truncated":false}
```

A preview can be smaller than the stored result. Mark partial previews explicitly. Use null for unknown total count. Never infer population statistics from a truncated preview. Ask for a SQL aggregate instead.

**query_and_plot** combines one query and one figure in a single model response. Bind against this query's result and finish. No generated statistical claims before seeing the result.

```json
{"action":"query_and_plot","sql":"SELECT iteration_id, AVG(latency_ms) AS mean_ms FROM analysis_a GROUP BY iteration_id ORDER BY iteration_id","figure":{"data":[{"type":"bar","x":"$iteration_id","y":"$mean_ms"}],"layout":{"title":{"text":"Mean latency by iteration (ms)"}}}}
```

**final_answer** finishes with Markdown and zero or more figures referencing existing results.

```json
{"action":"final_answer","content":"Iteration 3 had the highest mean latency at 48 ms. This comparison does not establish a cause.","artifacts":[{"type":"plotly","result_id":"r1","figure":{"data":[{"type":"bar","x":"$iteration_id","y":"$mean_ms"}],"layout":{"title":{"text":"Mean latency (ms)"}}}}]}
```

**clarification** finishes the execution and asks the user for information. A response starts a fresh execution.

```json
{"action":"clarification","content":"Which latency measure should I plot?","options":["Processing","End-to-end"]}
```

## Policy and rendering

| Mode | Actions | Proposed SQL budget |
|---|---|---|
| Normal | final_answer without figures, clarification | 0 |
| Graph | All four, prefer query_and_plot | 2 |
| Analyze | execute_sql, final_answer, clarification | 8 |

Graph should produce a figure or a clear explanation. Analyze can attach multiple figures. During initial development support scatter, line via scatter mode, and bar. Resolve x and y bindings only against the named result. Validate column names, compatible lengths and types. Reject literal measurement arrays from the model, foreign result IDs, unsupported fields and external resources. Emit ordinary Plotly arrays to React. Use a service-controlled chart configuration.

Keep chart data separate from the model preview. If a full chart exceeds its own limit, request aggregation or a narrower range. Never silently plot the first page. Record the source batch IDs and a short transformation note.

## Failure handling

Enforce a total deadline and model-call cap as well as SQL limits. Count rejected attempts. Permit at most two format repairs per execution. Give sanitized feedback for syntax errors, reject unauthorized queries, and stop repeated requests that make no progress. A timeout or exhausted budget must disclose incomplete coverage. Never run partial JSON. Check cancellation before calls and before persisting results.
