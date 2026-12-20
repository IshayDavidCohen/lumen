import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import type { Config, Data, Layout } from "plotly.js";
import { useThemeStore } from "@/hooks/useTheme";
import type { PlotlyFigure } from "@/services/assistant";

// Direct Plotly integration. The basic bundle (scatter, line, bar) is loaded
// on first use and bundled locally, so it works offline.

type PlotlyApi = typeof import("plotly.js-basic-dist-min");

let plotlyLoader: Promise<PlotlyApi> | null = null;

function loadPlotly(): Promise<PlotlyApi> {
  plotlyLoader ??= import("plotly.js-basic-dist-min").then(
    (module) => ((module as { default?: PlotlyApi }).default ?? module) as PlotlyApi,
  );
  return plotlyLoader;
}

// Same series colors as components/Chart.tsx.
const SERIES_COLORS = ["#3b82f6", "#14b8a6", "#f59e0b", "#f43f5e", "#8b5cf6", "#06b6d4", "#84cc16", "#ec4899"];

// Service-controlled chart configuration: hover, zoom, pan and reset. PNG
// download and fullscreen are buttons next to the chart.
const CONFIG: Partial<Config> = {
  displaylogo: false,
  responsive: false, // resizing is handled with a ResizeObserver
  scrollZoom: false,
  doubleClick: "reset",
  modeBarButtonsToRemove: [
    "toImage",
    "select2d",
    "lasso2d",
    "autoScale2d",
    "zoomIn2d",
    "zoomOut2d",
    "toggleSpikelines",
    "hoverClosestCartesian",
    "hoverCompareCartesian",
  ],
};

type Theme = "light" | "dark";
type LayoutRecord = Record<string, unknown>;

function asRecord(value: unknown): LayoutRecord {
  return value && typeof value === "object" ? (value as LayoutRecord) : {};
}

/** The figure's layout on Lumen's light or dark palette. The page background is the chart background. */
function themedLayout(layout: LayoutRecord, theme: Theme): Partial<Layout> {
  const dark = theme === "dark";
  const text = dark ? "#d4d4d8" : "#3f3f46"; // zinc-300 / zinc-700
  const muted = dark ? "#a1a1aa" : "#71717a"; // zinc-400 / zinc-500
  const grid = dark ? "#27272a" : "#e4e4e7"; // zinc-800 / zinc-200
  const background = dark ? "#09090b" : "#fafafa"; // zinc-950 / zinc-50, as AppShell
  const font = { family: "Geist, ui-sans-serif, system-ui, sans-serif", size: 12, color: text };
  const axis = (key: "xaxis" | "yaxis") => ({
    automargin: true,
    gridcolor: grid,
    linecolor: grid,
    zerolinecolor: grid,
    tickfont: { color: muted },
    ...asRecord(layout[key]),
  });

  return {
    ...layout,
    autosize: true,
    font,
    colorway: SERIES_COLORS,
    margin: { t: 48, r: 16, b: 48, l: 56, ...asRecord(layout.margin) },
    title: { x: 0, xanchor: "left", font: { size: 14, color: text }, ...asRecord(layout.title) },
    legend: { orientation: "h", y: -0.2, ...asRecord(layout.legend) },
    xaxis: axis("xaxis"),
    yaxis: axis("yaxis"),
    paper_bgcolor: background,
    plot_bgcolor: background,
    hoverlabel: { font: { family: font.family } },
    modebar: { bgcolor: "transparent", color: muted, activecolor: text },
  } as Partial<Layout>;
}

export interface PlotlyChartHandle {
  downloadPng: (filename: string) => void;
}

interface PlotlyChartProps {
  figure: PlotlyFigure;
  className?: string;
  onError?: () => void;
}

/**
 * One Plotly plot. Resizes with its container (including fullscreen
 * transitions), re-themes in place on theme changes, and is purged on unmount.
 */
export const PlotlyChart = forwardRef<PlotlyChartHandle, PlotlyChartProps>(function PlotlyChart(
  { figure, className = "", onError },
  ref,
) {
  const containerRef = useRef<HTMLDivElement>(null);
  const plotlyRef = useRef<PlotlyApi | null>(null);
  const theme = useThemeStore((s) => s.theme);
  const themeRef = useRef(theme);
  themeRef.current = theme;
  const plottedThemeRef = useRef<Theme | null>(null);
  const onErrorRef = useRef(onError);
  onErrorRef.current = onError;
  const [ready, setReady] = useState(false);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    let disposed = false;
    let observer: ResizeObserver | undefined;

    loadPlotly()
      .then(async (Plotly) => {
        if (disposed) return;
        plotlyRef.current = Plotly;
        plottedThemeRef.current = themeRef.current;
        await Plotly.newPlot(el, figure.data as unknown as Data[], themedLayout(figure.layout, themeRef.current), CONFIG);
        if (disposed) return;
        observer = new ResizeObserver(() => {
          if (!disposed) Plotly.Plots.resize(el);
        });
        observer.observe(el);
        setReady(true);
      })
      .catch((error: unknown) => {
        if (import.meta.env.DEV) console.error("Chart failed to render", error);
        if (!disposed) onErrorRef.current?.();
      });

    return () => {
      disposed = true;
      observer?.disconnect();
      setReady(false);
      plotlyRef.current?.purge(el);
    };
  }, [figure]);

  useEffect(() => {
    const el = containerRef.current;
    const Plotly = plotlyRef.current;
    if (!ready || !el || !Plotly || plottedThemeRef.current === theme) return;
    plottedThemeRef.current = theme;
    void Plotly.react(el, figure.data as unknown as Data[], themedLayout(figure.layout, theme), CONFIG);
  }, [ready, theme, figure]);

  useImperativeHandle(
    ref,
    () => ({
      downloadPng: (filename: string) => {
        const el = containerRef.current;
        const Plotly = plotlyRef.current;
        if (!el || !Plotly || !ready) return;
        void Plotly.downloadImage(el, {
          format: "png",
          filename,
          width: el.clientWidth,
          height: el.clientHeight,
          scale: 2,
        });
      },
    }),
    [ready],
  );

  return <div ref={containerRef} className={className} />;
});
