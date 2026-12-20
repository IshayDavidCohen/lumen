import { useRef, useState, type ReactNode } from "react";
import * as Dialog from "@radix-ui/react-dialog";
import { Download, Maximize2, X } from "lucide-react";
import type { AssistantChart as Chart } from "@/services/assistant";
import { PlotlyChart, type PlotlyChartHandle } from "./PlotlyChart";

/** The figure's own title, which Plotly draws inside the chart. */
function figureTitle(chart: Chart): string | undefined {
  const title = (chart.figure.layout.title as { text?: unknown } | undefined)?.text;
  return typeof title === "string" && title ? title : undefined;
}

function fileName(title: string): string {
  return title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "chart";
}

function IconButton({ label, onClick, children }: { label: string; onClick: () => void; children: ReactNode }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      className="flex h-7 w-7 items-center justify-center rounded-md text-zinc-500 transition-colors hover:bg-zinc-100 hover:text-zinc-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
    >
      {children}
    </button>
  );
}

/** Source batches and the aggregation note. */
function Caption({ chart }: { chart: Chart }) {
  return (
    <p className="min-w-0 truncate text-xs text-zinc-500 dark:text-zinc-400" title={chart.note}>
      {chart.batch_ids.join(", ")}
      {chart.note && ` · ${chart.note}`}
    </p>
  );
}

/** An inline graph with PNG download and fullscreen. A chart that fails to render leaves the text readable. */
export function AssistantChart({ chart }: { chart: Chart }) {
  const inlineRef = useRef<PlotlyChartHandle>(null);
  const fullscreenRef = useRef<PlotlyChartHandle>(null);
  const [fullscreen, setFullscreen] = useState(false);
  const [failed, setFailed] = useState(false);
  const drawn = figureTitle(chart);
  const title = drawn ?? "Chart";

  if (failed) {
    return <p className="text-xs text-zinc-500 dark:text-zinc-400">This chart couldn't be displayed.</p>;
  }

  return (
    <figure>
      <PlotlyChart ref={inlineRef} figure={chart.figure} onError={() => setFailed(true)} className="h-80 w-full sm:h-96" />
      <figcaption className="mt-1 flex items-center gap-2">
        <Caption chart={chart} />
        <div className="ml-auto flex shrink-0">
          <IconButton label="Download PNG" onClick={() => inlineRef.current?.downloadPng(fileName(title))}>
            <Download size={15} />
          </IconButton>
          <IconButton label="Fullscreen" onClick={() => setFullscreen(true)}>
            <Maximize2 size={15} />
          </IconButton>
        </div>
      </figcaption>

      <Dialog.Root open={fullscreen} onOpenChange={setFullscreen}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-40 bg-black/40" />
          <Dialog.Content
            aria-describedby={undefined}
            className="fixed inset-2 z-50 flex flex-col rounded-lg bg-zinc-50 p-4 shadow-xl focus:outline-none sm:inset-6 dark:bg-zinc-950"
          >
            <div className="flex items-center gap-2">
              {/* Plotly already draws the figure's own title: keep it for screen readers only */}
              <Dialog.Title
                className={
                  drawn ? "sr-only" : "min-w-0 truncate text-sm font-medium text-zinc-900 dark:text-zinc-100"
                }
              >
                {title}
              </Dialog.Title>
              <div className="ml-auto flex shrink-0">
                <IconButton label="Download PNG" onClick={() => fullscreenRef.current?.downloadPng(fileName(title))}>
                  <Download size={15} />
                </IconButton>
                <IconButton label="Exit fullscreen" onClick={() => setFullscreen(false)}>
                  <X size={16} />
                </IconButton>
              </div>
            </div>
            <PlotlyChart ref={fullscreenRef} figure={chart.figure} className="mt-2 min-h-0 w-full flex-1" />
            <div className="mt-2">
              <Caption chart={chart} />
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </figure>
  );
}
