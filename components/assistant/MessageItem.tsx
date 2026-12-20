import { Loader2, RotateCcw } from "lucide-react";
import type { AssistantMessage, AssistantMode, Execution } from "@/services/assistant";
import { AssistantChart } from "./AssistantChart";
import { MarkdownText } from "./MarkdownText";

export const MODE_LABELS: Record<AssistantMode, string> = {
  normal: "Normal",
  graph: "Graph",
  analyze: "Analyze",
};

interface MessageItemProps {
  message: AssistantMessage;
  /** Freshest state of this turn's execution (polled), falling back to the message's snapshot */
  execution: Execution;
  /** Only the latest reply offers choices and Retry */
  isLatest: boolean;
  connectionLost: boolean;
  onChoose: (option: string) => void;
  onRetry: () => void;
}

function ExecutionLine({
  execution,
  isLatest,
  connectionLost,
  onRetry,
}: Pick<MessageItemProps, "execution" | "isLatest" | "connectionLost" | "onRetry">) {
  switch (execution.status) {
    case "queued":
    case "running":
      return (
        <p role="status" className="flex items-center gap-2 text-xs text-zinc-500 dark:text-zinc-400">
          <Loader2 size={14} className="animate-spin" />
          {connectionLost ? "Connection lost. Checking status…" : (execution.stage ?? "Queued")}
        </p>
      );
    case "failed":
      return (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <p role="alert" className="text-xs text-red-600 dark:text-red-400">
            {execution.error ?? "The reply failed."}
          </p>
          {isLatest && (
            <button
              type="button"
              onClick={onRetry}
              className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium text-zinc-600 hover:bg-zinc-100 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
            >
              <RotateCcw size={12} />
              Retry
            </button>
          )}
        </div>
      );
    case "cancelled":
      return <p className="text-xs text-zinc-400 dark:text-zinc-500">Stopped</p>;
    case "completed":
      return null;
  }
}

export function MessageItem({ message, execution, isLatest, connectionLost, onChoose, onRetry }: MessageItemProps) {
  if (message.role === "user") {
    const scope = message.batch_ids.length ? ` · ${message.batch_ids.join(", ")}` : "";
    return (
      <div className="mx-auto flex w-full max-w-3xl flex-col items-end gap-1">
        <div className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl bg-zinc-100 px-4 py-2.5 text-sm text-zinc-900 dark:bg-zinc-800/80 dark:text-zinc-100">
          {message.content.text}
        </div>
        <p className="px-1 text-xs text-zinc-400 dark:text-zinc-500">
          {MODE_LABELS[message.mode]}
          {scope}
        </p>
      </div>
    );
  }

  const { text, artifacts, options } = message.content;
  return (
    <div className="flex flex-col gap-4">
      {text && (
        <div className="mx-auto w-full max-w-3xl">
          <MarkdownText text={text} />
        </div>
      )}
      {artifacts.map((chart, i) => (
        <div key={i} className="mx-auto w-full max-w-5xl">
          <AssistantChart chart={chart} />
        </div>
      ))}
      {isLatest && options && options.length > 0 && (
        <div className="mx-auto flex w-full max-w-3xl flex-wrap gap-2">
          {options.map((option) => (
            <button
              key={option}
              type="button"
              onClick={() => onChoose(option)}
              className="rounded-full border border-zinc-200 px-3 py-1.5 text-xs text-zinc-700 transition-colors hover:bg-zinc-100 dark:border-zinc-800 dark:text-zinc-300 dark:hover:bg-zinc-800/60"
            >
              {option}
            </button>
          ))}
        </div>
      )}
      <div className="mx-auto w-full max-w-3xl empty:hidden">
        <ExecutionLine execution={execution} isLatest={isLatest} connectionLost={connectionLost} onRetry={onRetry} />
      </div>
    </div>
  );
}
