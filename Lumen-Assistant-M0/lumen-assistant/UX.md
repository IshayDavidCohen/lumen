# Assistant page

Use the existing Lumen navigation, typography, spacing and light/dark theme. Add one entry at `/assistant`. Keep a single reading column, a collapsible history sidebar and a composer pinned below the conversation. Give graphs the full column width.

## Entry and selection

- Global entry opens a fresh draft in Normal mode. The empty page invites the user to ask a question or select a batch. Create a conversation on first send. The service titles it from the first user message.
- “Open in Assistant” on a batch opens a new draft with that batch selected. Reuse the existing batch list client and authorization. Deep links carry only the batch ID.
- Use a searchable multi-select popover in the composer. Show batch ID, title, baseline (`BatchSummary.bl`), owner and file count, matching Batches. Show a compact status for pending data. Handle loading, no matches and retry.
- Render removable chips with ID and title. Collapse overflow into “+N”. Send only IDs. Selection carries forward until changed. Restore from the latest user message when reopening a conversation.
- Show the submitted batch IDs on each user message. Changing selection affects future sends only. When scope changes, ask before reusing an ambiguous earlier graph.

## Interaction

Place Normal, Graph and Analyze pills beside the batch control. Keep the selected mode for follow-ups. Graph and Analyze show “Select a batch to continue” when empty. Enter sends, Shift+Enter inserts a newline. Send stays disabled while the message is empty or only whitespace. Preserve unsent text on submission failure.

During execution, show one real stage label and replace Send with Stop. Allow one active execution per conversation. Switching conversations detaches polling without cancelling the work. Reattach on return. A network interruption means status is unknown. Resume polling before offering resubmission. Each send gets a new `Idempotency-Key` (UUID), as for batch notes. Resending the same message after a lost response reuses it, so the service returns the original execution instead of starting a second one.

Render sanitized Markdown, then inline graphs. Use local Plotly assets, hover, zoom, reset, fullscreen and PNG download. Escape exits fullscreen. Preserve keyboard focus and label icon buttons. A failed chart should leave the text readable. Show graph source batches and any aggregation or sampling note.

Clarification choices (`Content.options`) populate the next user reply. Allow free text. A cancelled or failed execution has a visible terminal state. On retry submit a new request, with a new `Idempotency-Key`, only after confirming that the prior execution ended.

## History

Show New conversation and recent titles. Conversations without messages are not listed. Put Rename and Delete in a row menu. Confirm deletion, block deletion during active execution and select a new draft after deletion. On narrow screens use a drawer and keep charts inside the viewport.
