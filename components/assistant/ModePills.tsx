import { useRef, type KeyboardEvent } from "react";
import type { AssistantMode } from "@/services/assistant";
import { MODE_LABELS } from "./MessageItem";

const MODES: AssistantMode[] = ["normal", "graph", "analyze"];

/** Normal / Graph / Analyze as a radio group: arrow keys move the selection. */
export function ModePills({ value, onChange }: { value: AssistantMode; onChange: (mode: AssistantMode) => void }) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);

  const onKeyDown = (e: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const step = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowUp" ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const next = (index + step + MODES.length) % MODES.length;
    onChange(MODES[next]!);
    refs.current[next]?.focus();
  };

  return (
    <div role="radiogroup" aria-label="Mode" className="flex items-center gap-0.5">
      {MODES.map((mode, i) => {
        const selected = mode === value;
        return (
          <button
            key={mode}
            ref={(el) => {
              refs.current[i] = el;
            }}
            type="button"
            role="radio"
            aria-checked={selected}
            tabIndex={selected ? 0 : -1}
            onClick={() => onChange(mode)}
            onKeyDown={(e) => onKeyDown(e, i)}
            className={`h-7 rounded-full px-2.5 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 ${
              selected
                ? "bg-zinc-900 text-white dark:bg-zinc-100 dark:text-zinc-900"
                : "text-zinc-500 hover:bg-zinc-100 hover:text-zinc-800 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
            }`}
          >
            {MODE_LABELS[mode]}
          </button>
        );
      })}
    </div>
  );
}
