import type { AssistantChart, AssistantMode, MessageContent } from "./assistant";
import normalReply from "./fixtures/assistant/Content.normal.json";

// Scripted replies for the mock assistant, computed from a tiny synthetic
// dataset (the M2 seed in IMPLEMENTATION.md) so the demonstration works:
// graph, "exclude iteration 2", comparing batches, and Analyze.

interface SyntheticBatch {
  /** analysis_a latency pairs (ms) per zero-based iteration */
  latency: [number, number][];
  hasAnalysisB: boolean;
}

const DATA: Record<string, SyntheticBatch> = {
  "batch-0419": { latency: [[10, 14], [14, 16], [46, 50]], hasAnalysisB: true },
  "batch-0420": { latency: [[9, 11], [12, 14], [14, 16]], hasAnalysisB: false },
};

const TITLE = "Mean latency by iteration (ms)";
const NOTE = "AVG(latency_ms) per iteration from analysis_a.";

/** "a", "a and b", "a, b and c" */
function list(items: (string | number)[]): string {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

function mean([a, b]: [number, number]): number {
  return (a + b) / 2;
}

/** Iterations named after "exclude", "excluding", "without" or "except". */
export function excludedIterations(text: string): number[] {
  const match = text
    .toLowerCase()
    .match(/(?:exclud\w*|without|except)\s+(?:iterations?\s+)?(\d+(?:\s*(?:,|and|&)\s*\d+)*)/);
  return match ? [...new Set((match[1]!.match(/\d+/g) ?? []).map(Number))].sort((a, b) => a - b) : [];
}

interface Series {
  batchId: string;
  x: number[];
  y: number[];
}

function seriesFor(batchId: string, excluded: number[]): Series {
  const points = DATA[batchId]!.latency
    .map((pair, iteration) => ({ iteration, value: mean(pair) }))
    .filter((p) => !excluded.includes(p.iteration));
  return { batchId, x: points.map((p) => p.iteration), y: points.map((p) => p.value) };
}

function chart(series: Series[], note: string): AssistantChart {
  return {
    type: "plotly",
    figure: {
      data: series.map((s) => ({ type: "bar", name: s.batchId, x: s.x, y: s.y })),
      layout: {
        title: { text: TITLE },
        ...(series.length > 1 && { barmode: "group" }),
        xaxis: { title: { text: "iteration" }, type: "category" },
        yaxis: { title: { text: "mean_ms" } },
      },
    },
    batch_ids: series.map((s) => s.batchId),
    note,
  };
}

function highest(s: Series): { iteration: number; value: number } {
  const i = s.y.indexOf(Math.max(...s.y));
  return { iteration: s.x[i]!, value: s.y[i]! };
}

function missingNote(unknown: string[]): string {
  if (unknown.length === 0) return "";
  const verb = unknown.length === 1 ? "has" : "have";
  return `\n\n${list(unknown)} ${verb} no latency measurements, so ${unknown.length === 1 ? "it is" : "they are"} not included.`;
}

const CLARIFICATION: MessageContent = {
  text: "Which graph should I make? I can plot mean latency by iteration from analysis_a.",
  artifacts: [],
  options: ["Plot mean latency by iteration", "Plot mean latency by iteration, excluding iteration 2"],
};

function graphReply(text: string, known: string[], unknown: string[]): MessageContent {
  const excluded = excludedIterations(text);
  if (!/latency/i.test(text) && excluded.length === 0) return structuredClone(CLARIFICATION);

  const series = known.map((id) => seriesFor(id, excluded));
  if (series[0]!.x.length === 0) {
    return { text: "Every iteration is excluded, so there is nothing left to plot.", artifacts: [] };
  }
  const excludedNote = excluded.length ? `, excluding iteration ${list(excluded)}` : "";
  const top = series
    .map((s) => ({ ...highest(s), batchId: s.batchId }))
    .reduce((a, b) => (b.value > a.value ? b : a));
  const summary =
    series.length === 1
      ? `Mean latency by iteration for ${known[0]}${excludedNote}. Iteration ${top.iteration} is the highest at ${top.value} ms.`
      : `Mean latency by iteration for ${list(known)}${excludedNote}. The highest is iteration ${top.iteration} of ${top.batchId} at ${top.value} ms.`;
  const note = excluded.length ? `${NOTE} Iteration ${list(excluded)} excluded.` : NOTE;
  return { text: summary + missingNote(unknown), artifacts: [chart(series, note)] };
}

function coverageNote(known: string[]): string {
  const withB = known.filter((id) => DATA[id]!.hasAnalysisB);
  const withoutB = known.filter((id) => !DATA[id]!.hasAnalysisB);
  if (withB.length === 0 || withoutB.length === 0) return "";
  return ` Only analysis_a was compared. analysis_b exists for ${list(withB)} but not for ${list(withoutB)}.`;
}

function analyzeReply(text: string, known: string[], unknown: string[]): MessageContent {
  const excluded = excludedIterations(text);
  const series = known.map((id) => seriesFor(id, excluded));
  if (series[0]!.x.length === 0) {
    return { text: "Every iteration is excluded, so there is nothing left to analyze.", artifacts: [] };
  }

  if (series.length === 1) {
    const s = series[0]!;
    const top = highest(s);
    const rest = s.y.filter((_, i) => s.x[i] !== top.iteration);
    const gap = rest.length ? ` It is ${top.value - Math.max(...rest)} ms above the next highest.` : "";
    const values = list(s.x.map((it, i) => `iteration ${it} ${s.y[i]} ms`));
    return {
      text:
        `Mean latency in ${s.batchId}: ${values}. Iteration ${top.iteration} accounts for most of the latency.${gap}` +
        missingNote(unknown) +
        "\n\nThis does not establish a cause.",
      artifacts: [chart([s], NOTE)],
    };
  }

  // Compare the first two batches with data, iteration by iteration.
  const [a, b] = series as [Series, Series];
  const changes = a.x.map((iteration, i) => ({ iteration, from: a.y[i]!, to: b.y[i]!, diff: Math.abs(b.y[i]! - a.y[i]!) }));
  const largest = changes.reduce((x, y) => (y.diff > x.diff ? y : x));
  const others = changes.filter((c) => c !== largest).map((c) => `iteration ${c.iteration} by ${c.diff} ms`);
  return {
    text:
      `Compared with ${a.batchId}, ${b.batchId} changed most at iteration ${largest.iteration}: ` +
      `${largest.from} ms to ${largest.to} ms, a ${largest.diff} ms difference.` +
      (others.length ? ` The other iterations changed less: ${list(others)}.` : "") +
      coverageNote(known.slice(0, 2)) +
      missingNote(unknown) +
      "\n\nThis comparison does not establish a cause.",
    artifacts: [chart([a, b], "AVG(latency_ms) per iteration from analysis_a, one query per batch.")],
  };
}

/** The reply the mock gives for one submission. */
export function scriptedReply(mode: AssistantMode, text: string, batchIds: string[]): MessageContent {
  if (mode === "normal") return structuredClone(normalReply as MessageContent);

  const known = batchIds.filter((id) => id in DATA);
  const unknown = batchIds.filter((id) => !(id in DATA));
  if (known.length === 0) {
    return {
      text:
        `${list(unknown)} ${unknown.length === 1 ? "has" : "have"} no latency measurements in the mock data, ` +
        `so there is nothing to ${mode === "graph" ? "plot" : "analyze"}. Try batch-0419 or batch-0420.`,
      artifacts: [],
    };
  }
  return mode === "graph" ? graphReply(text, known, unknown) : analyzeReply(text, known, unknown);
}
