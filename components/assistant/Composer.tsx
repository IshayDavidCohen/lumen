import { forwardRef, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowUp, Plus, Square, X } from "lucide-react";
import { MAX_MESSAGE_CHARS } from "@/services/assistant";
import { listBatches } from "@/services/batches";
import type { AssistantDraft } from "@/hooks/useAssistantDraft";
import { assistantKeys } from "@/hooks/useAssistantExecution";
import { BatchPicker } from "./BatchPicker";
import { ModePills } from "./ModePills";

/** Chips shown before collapsing the rest into "+N". */
const MAX_CHIPS = 3;

interface ComposerProps {
  draft: AssistantDraft;
  onChange: (patch: Partial<Pick<AssistantDraft, "text" | "mode" | "batchIds">>) => void;
  onSend: () => void;
  onStop: () => void;
  /** A reply is running: Send becomes Stop */
  isActive: boolean;
  isSending: boolean;
  autoFocus?: boolean;
}

/**
 * One rounded field: selected batches above an auto-growing textarea, batch
 * selection and mode on the bottom left, Send/Stop on the bottom right.
 */
export const Composer = forwardRef<HTMLTextAreaElement, ComposerProps>(function Composer(
  { draft, onChange, onSend, onStop, isActive, isSending, autoFocus },
  textareaRef,
) {
  const localRef = useRef<HTMLTextAreaElement | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const batches = useQuery({
    queryKey: assistantKeys.batches,
    queryFn: ({ signal }) => listBatches({ signal }),
  });

  // Grow with the content up to max-h-60, then scroll.
  useLayoutEffect(() => {
    const el = localRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [draft.text]);

  const needsBatch = draft.mode !== "normal" && draft.batchIds.length === 0;
  const canSend = /\S/.test(draft.text) && !needsBatch && !isSending && !isActive;
  const titles = new Map((batches.data?.batches ?? []).map((b) => [b.batch_id, b.title]));
  const shown = draft.batchIds.slice(0, MAX_CHIPS);
  const hidden = draft.batchIds.length - shown.length;

  const toggleBatch = (batchId: string) =>
    onChange({
      batchIds: draft.batchIds.includes(batchId)
        ? draft.batchIds.filter((id) => id !== batchId)
        : [...draft.batchIds, batchId],
    });

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    if (canSend) onSend();
  };

  return (
    <div className="rounded-3xl border border-zinc-200 bg-white px-3 pb-2 pt-3 shadow-sm transition-colors focus-within:border-zinc-300 dark:border-zinc-800 dark:bg-zinc-900 dark:focus-within:border-zinc-700">
      {draft.batchIds.length > 0 && (
        <div className="mb-2 flex flex-wrap gap-1.5 px-1">
          {shown.map((id) => (
            <span
              key={id}
              className="inline-flex h-7 max-w-full items-center gap-1.5 rounded-full bg-zinc-100 pl-2.5 pr-1 text-xs dark:bg-zinc-800"
            >
              <span className="font-mono text-zinc-900 dark:text-zinc-100">{id}</span>
              {titles.get(id) && <span className="max-w-40 truncate text-zinc-500 dark:text-zinc-400">{titles.get(id)}</span>}
              <button
                type="button"
                aria-label={`Remove ${id}`}
                onClick={() => toggleBatch(id)}
                className="flex h-5 w-5 items-center justify-center rounded-full text-zinc-400 hover:bg-zinc-200 hover:text-zinc-700 dark:hover:bg-zinc-700 dark:hover:text-zinc-200"
              >
                <X size={12} />
              </button>
            </span>
          ))}
          {hidden > 0 && (
            <button
              type="button"
              onClick={() => setPickerOpen(true)}
              className="h-7 rounded-full bg-zinc-100 px-2.5 text-xs text-zinc-600 hover:bg-zinc-200 dark:bg-zinc-800 dark:text-zinc-300 dark:hover:bg-zinc-700"
            >
              +{hidden}
            </button>
          )}
        </div>
      )}

      <textarea
        ref={(el) => {
          localRef.current = el;
          if (typeof textareaRef === "function") textareaRef(el);
          else if (textareaRef) textareaRef.current = el;
        }}
        aria-label="Message"
        rows={1}
        autoFocus={autoFocus}
        maxLength={MAX_MESSAGE_CHARS}
        placeholder={draft.batchIds.length ? "Ask about the selected batches…" : "Ask a question…"}
        value={draft.text}
        onChange={(e) => onChange({ text: e.target.value })}
        onKeyDown={onKeyDown}
        className="block max-h-60 w-full resize-none border-0 bg-transparent px-1 text-sm leading-6 text-zinc-900 placeholder-zinc-400 focus:outline-none dark:text-zinc-100 dark:placeholder-zinc-500"
      />

      <div className="mt-2 flex items-center gap-1">
        <BatchPicker
          open={pickerOpen}
          onOpenChange={setPickerOpen}
          selected={draft.batchIds}
          onToggle={toggleBatch}
          batches={batches.data?.batches}
          isLoading={batches.isLoading}
          isError={batches.isError}
          onRetry={() => void batches.refetch()}
        >
          <button
            type="button"
            aria-label="Select batches"
            className="inline-flex h-7 items-center gap-1 rounded-full px-2 text-xs font-medium text-zinc-500 transition-colors hover:bg-zinc-100 hover:text-zinc-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
          >
            <Plus size={15} />
            <span className="hidden sm:inline">Batches</span>
          </button>
        </BatchPicker>
        <ModePills value={draft.mode} onChange={(mode) => onChange({ mode })} />

        <div className="ml-auto flex min-w-0 items-center gap-2">
          {needsBatch && (
            <span className="truncate text-xs text-zinc-500 dark:text-zinc-400">Select a batch to continue</span>
          )}
          {isActive ? (
            <button
              type="button"
              aria-label="Stop"
              onClick={onStop}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-zinc-900 text-white transition-colors hover:bg-zinc-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 dark:bg-zinc-100 dark:text-zinc-900 dark:hover:bg-zinc-300"
            >
              <Square size={11} fill="currentColor" />
            </button>
          ) : (
            <button
              type="button"
              aria-label="Send"
              onClick={onSend}
              disabled={!canSend}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-blue-600 text-white transition-colors hover:bg-blue-500 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 disabled:cursor-not-allowed disabled:bg-zinc-200 disabled:text-zinc-400 dark:disabled:bg-zinc-800 dark:disabled:text-zinc-600"
            >
              <ArrowUp size={16} strokeWidth={2.5} />
            </button>
          )}
        </div>
      </div>
    </div>
  );
});
