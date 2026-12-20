import { beforeEach, describe, expect, it } from "vitest";
import { NEW_DRAFT, useAssistantDrafts } from "./useAssistantDraft";

const store = () => useAssistantDrafts.getState();

beforeEach(() => useAssistantDrafts.setState({ drafts: {} }));

describe("assistant drafts", () => {
  it("reuses the Idempotency-Key for an unchanged request and makes a new one when it changes", () => {
    store().update("c1", { text: "Plot mean latency", mode: "graph", batchIds: ["batch-0419"] });
    const first = store().keyFor("c1");
    expect(store().keyFor("c1")).toBe(first);

    store().update("c1", { text: "Plot mean latency by iteration" });
    const afterText = store().keyFor("c1");
    expect(afterText).not.toBe(first);

    store().update("c1", { mode: "analyze" });
    const afterMode = store().keyFor("c1");
    expect(afterMode).not.toBe(afterText);

    store().update("c1", { batchIds: ["batch-0419", "batch-0420"] });
    expect(store().keyFor("c1")).not.toBe(afterMode);
  });

  it("clears the text and key after a send, keeps mode and selection, and never reuses the key", () => {
    store().update("c1", { text: "Plot", mode: "graph", batchIds: ["batch-0419"] });
    const key = store().keyFor("c1");
    store().sent("c1");
    expect(store().drafts.c1).toMatchObject({ text: "", mode: "graph", batchIds: ["batch-0419"], pending: null });

    store().update("c1", { text: "Plot" });
    expect(store().keyFor("c1")).not.toBe(key);
  });

  it("keeps text typed while the send was in flight", () => {
    store().update("c1", { text: "Plot" });
    store().keyFor("c1");
    store().update("c1", { text: "Plot, then compare" });
    store().sent("c1");
    expect(store().drafts.c1!.text).toBe("Plot, then compare");
  });

  it("keeps drafts per conversation and moves the new draft to its conversation", () => {
    store().update(NEW_DRAFT, { text: "First question", batchIds: ["batch-0419"] });
    store().update("c1", { text: "Unsent follow-up" });
    const key = store().keyFor(NEW_DRAFT);

    store().move(NEW_DRAFT, "c2");
    expect(store().drafts.c2).toMatchObject({ text: "First question", pending: { key } });
    expect(store().drafts[NEW_DRAFT]!.text).toBe("");
    expect(store().drafts.c1!.text).toBe("Unsent follow-up");
  });
});
