import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import * as Popover from "@radix-ui/react-popover";
import { Check, Search } from "lucide-react";
import type { BatchSummary } from "@/services/batches";
import { getBatchStatus, type BatchStatus } from "@/services/batchStatus";

/** Shown only when a batch's data may be incomplete. */
const PENDING_LABEL: Partial<Record<BatchStatus, string>> = {
  QUEUED: "Queued",
  PROCESSING: "Processing",
  FAILED: "Failed",
  COMPLETED_WITH_ERRORS: "Some files failed",
};

interface BatchPickerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  selected: string[];
  onToggle: (batchId: string) => void;
  batches: BatchSummary[] | undefined;
  isLoading: boolean;
  isError: boolean;
  onRetry: () => void;
  /** The trigger button */
  children: ReactNode;
}

function matches(batch: BatchSummary, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return [batch.batch_id, batch.title, batch.bl, batch.owner].some((v) => v?.toLowerCase().includes(q));
}

/** Searchable multi-select over the user's batches, with the Batches page's columns. Arrow keys and Enter select. */
export function BatchPicker({
  open,
  onOpenChange,
  selected,
  onToggle,
  batches,
  isLoading,
  isError,
  onRetry,
  children,
}: BatchPickerProps) {
  const listId = useId();
  const [query, setQuery] = useState("");
  const [active, setActive] = useState(0);
  const listRef = useRef<HTMLUListElement>(null);
  const visible = useMemo(() => (batches ?? []).filter((b) => matches(b, query)), [batches, query]);

  useEffect(() => setActive(0), [query, open]);
  useEffect(() => {
    listRef.current?.querySelector(`[data-index="${active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (visible.length === 0) return;
      const step = e.key === "ArrowDown" ? 1 : -1;
      setActive((i) => (i + step + visible.length) % visible.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const batch = visible[active];
      if (batch) onToggle(batch.batch_id);
    }
  };

  let body: ReactNode;
  if (isLoading) {
    body = <p className="px-3 py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">Loading batches…</p>;
  } else if (isError) {
    body = (
      <div className="flex flex-col items-center gap-2 px-3 py-6 text-xs text-zinc-500 dark:text-zinc-400">
        Couldn't load batches.
        <button type="button" onClick={onRetry} className="font-medium text-blue-600 hover:underline dark:text-blue-400">
          Retry
        </button>
      </div>
    );
  } else if (visible.length === 0) {
    body = <p className="px-3 py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">No batches match.</p>;
  } else {
    body = (
      <ul ref={listRef} id={listId} role="listbox" aria-multiselectable="true" aria-label="Batches" className="max-h-72 overflow-y-auto p-1">
        {visible.map((batch, index) => {
          const isSelected = selected.includes(batch.batch_id);
          const pending = PENDING_LABEL[getBatchStatus(batch)];
          const details = [
            batch.bl && `BL ${batch.bl}`,
            batch.owner,
            `${batch.file_count} file${batch.file_count === 1 ? "" : "s"}`,
          ].filter(Boolean);
          return (
            <li
              key={batch.batch_id}
              id={`${listId}-${index}`}
              data-index={index}
              role="option"
              aria-selected={isSelected}
              onMouseEnter={() => setActive(index)}
              onMouseDown={(e) => e.preventDefault()} // keep focus in the search field
              onClick={() => onToggle(batch.batch_id)}
              className={`flex cursor-pointer items-start gap-2.5 rounded-md px-2 py-2 ${
                index === active ? "bg-zinc-100 dark:bg-zinc-800/70" : ""
              }`}
            >
              <span
                className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border ${
                  isSelected
                    ? "border-zinc-900 bg-zinc-900 text-white dark:border-zinc-100 dark:bg-zinc-100 dark:text-zinc-900"
                    : "border-zinc-300 dark:border-zinc-600"
                }`}
              >
                {isSelected && <Check size={11} strokeWidth={3} />}
              </span>
              <span className="min-w-0 flex-1">
                <span className="flex items-baseline gap-2 text-sm">
                  <span className="font-mono text-xs text-zinc-900 dark:text-zinc-100">{batch.batch_id}</span>
                  <span className="truncate text-zinc-600 dark:text-zinc-400">{batch.title ?? "Untitled"}</span>
                </span>
                <span className="mt-0.5 flex gap-1.5 text-xs text-zinc-400 dark:text-zinc-500">
                  {details.join(" · ")}
                  {pending && <span className="text-amber-600 dark:text-amber-400">· {pending}</span>}
                </span>
              </span>
            </li>
          );
        })}
      </ul>
    );
  }

  return (
    <Popover.Root open={open} onOpenChange={onOpenChange}>
      <Popover.Trigger asChild>{children}</Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          side="top"
          align="start"
          sideOffset={8}
          collisionPadding={12}
          className="z-50 w-[min(24rem,calc(100vw-1.5rem))] rounded-xl border border-zinc-200 bg-white shadow-lg dark:border-zinc-800 dark:bg-zinc-900"
        >
          <div className="relative border-b border-zinc-100 p-2 dark:border-zinc-800">
            <Search size={13} className="pointer-events-none absolute left-4.5 top-1/2 -translate-y-1/2 text-zinc-400" />
            <input
              type="search"
              role="combobox"
              aria-expanded="true"
              aria-controls={listId}
              aria-activedescendant={visible.length ? `${listId}-${active}` : undefined}
              aria-label="Search batches"
              placeholder="Search batches…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={onKeyDown}
              className="h-8 w-full rounded-full border border-zinc-200 bg-white pl-8 pr-3 text-xs text-zinc-700 placeholder-zinc-400 focus:border-zinc-400 focus:outline-none dark:border-zinc-800 dark:bg-zinc-900/50 dark:text-zinc-300 dark:placeholder-zinc-500 dark:focus:border-zinc-600"
            />
          </div>
          {body}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}
