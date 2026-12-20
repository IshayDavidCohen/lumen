import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  mockCancelExecution,
  mockCreateConversation,
  mockDeleteConversation,
  mockGetConversation,
  mockGetExecution,
  mockListConversations,
  mockSubmitMessage,
} from "./mockAssistant";
import type { SubmitMessageRequest } from "./assistant";
import graphReply from "./fixtures/assistant/Content.graph.json";

/** Runs a mock call to completion under fake timers. */
async function run<T>(promise: Promise<T>): Promise<T> {
  const settled = promise.then(
    (value) => ({ value }),
    (error: unknown) => ({ error }),
  );
  await vi.advanceTimersByTimeAsync(500);
  const result = await settled;
  if ("error" in result) throw result.error;
  return result.value;
}

function graphRequest(overrides: Partial<SubmitMessageRequest> = {}): SubmitMessageRequest {
  return {
    mode: "graph",
    content: "Plot mean latency by iteration",
    batch_ids: ["batch-0419"],
    ...overrides,
  };
}

function send(conversationId: string, request = graphRequest(), key: string = crypto.randomUUID()) {
  return run(mockSubmitMessage(conversationId, request, key));
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("mock assistant", () => {
  it("runs a graph turn from queued to completed and stores the reply", async () => {
    const conversation = await run(mockCreateConversation());
    const execution = await send(conversation.id);
    expect(execution.status).toBe("queued");

    await vi.advanceTimersByTimeAsync(500);
    const running = await run(mockGetExecution(execution.execution_id));
    expect(running).toMatchObject({ status: "running", stage: "Building chart" });

    await vi.advanceTimersByTimeAsync(3_000);
    expect(await run(mockGetExecution(execution.execution_id))).toEqual({
      execution_id: execution.execution_id,
      status: "completed",
    });

    const session = await run(mockGetConversation(conversation.id));
    expect(session.conversation.title).toBe("Plot mean latency by iteration");
    expect(session.messages.map((m) => m.role)).toEqual(["user", "assistant"]);
    expect(session.messages.every((m) => m.execution.execution_id === execution.execution_id)).toBe(true);
    expect(session.messages[0]!.batch_ids).toEqual(["batch-0419"]);
    expect(session.messages[1]!.content).toEqual(graphReply);
  });

  it("hides conversations without messages from history", async () => {
    const empty = await run(mockCreateConversation());
    const used = await run(mockCreateConversation());
    await send(used.id);

    const ids = (await run(mockListConversations())).map((c) => c.id);
    expect(ids).toContain(used.id);
    expect(ids).not.toContain(empty.id);
  });

  it("returns the original execution for an identical retry and rejects a changed one", async () => {
    const conversation = await run(mockCreateConversation());
    const key = crypto.randomUUID();
    const first = await send(conversation.id, graphRequest(), key);
    const retry = await send(conversation.id, graphRequest(), key);

    expect(retry.execution_id).toBe(first.execution_id);
    expect((await run(mockGetConversation(conversation.id))).messages).toHaveLength(2);
    await expect(send(conversation.id, graphRequest({ content: "Something else" }), key)).rejects.toMatchObject({
      status: 422,
    });
  });

  it("allows one active reply, blocks deletion while active and cancels idempotently", async () => {
    const conversation = await run(mockCreateConversation());
    const execution = await send(conversation.id);

    await expect(send(conversation.id)).rejects.toMatchObject({ status: 409 });
    await expect(run(mockDeleteConversation(conversation.id))).rejects.toMatchObject({ status: 409 });

    const cancelled = await run(mockCancelExecution(execution.execution_id));
    expect(cancelled.status).toBe("cancelled");
    await vi.advanceTimersByTimeAsync(5_000);
    expect((await run(mockCancelExecution(execution.execution_id))).status).toBe("cancelled");
    expect((await run(mockGetConversation(conversation.id))).messages[1]!.content.text).toBe("");

    await run(mockDeleteConversation(conversation.id));
    await expect(run(mockGetConversation(conversation.id))).rejects.toMatchObject({ status: 404 });
  });

  it("requires a batch in graph and analyze modes", async () => {
    const conversation = await run(mockCreateConversation());
    await expect(send(conversation.id, graphRequest({ batch_ids: [] }))).rejects.toMatchObject({ status: 422 });
    await expect(send(conversation.id, graphRequest({ mode: "normal", batch_ids: [] }))).resolves.toMatchObject({
      status: "queued",
    });
  });

  it.each(["", "   ", "\n\t \n"])("rejects a whitespace-only message (%j)", async (content) => {
    const conversation = await run(mockCreateConversation());
    await expect(send(conversation.id, graphRequest({ content }))).rejects.toMatchObject({ status: 422 });
  });
});

describe("mock assistant demonstration scenarios", () => {
  async function turn(conversationId: string, request: SubmitMessageRequest) {
    await send(conversationId, request);
    await vi.advanceTimersByTimeAsync(3_500);
    const session = await run(mockGetConversation(conversationId));
    return session.messages[session.messages.length - 1]!;
  }

  it("adds a second graph when asked to exclude iteration 2 and keeps the first intact", async () => {
    const conversation = await run(mockCreateConversation());
    await turn(conversation.id, graphRequest());
    const second = await turn(conversation.id, graphRequest({ content: "Exclude iteration 2" }));

    const session = await run(mockGetConversation(conversation.id));
    expect(session.messages[1]!.content.artifacts[0]!.figure.data[0]).toMatchObject({ x: [0, 1, 2], y: [12, 15, 48] });
    expect(second.content.artifacts[0]!.figure.data[0]).toMatchObject({ x: [0, 1], y: [12, 15] });
    expect(second.content.artifacts[0]!.note).toContain("Iteration 2 excluded");
  });

  it("plots one trace per selected batch", async () => {
    const conversation = await run(mockCreateConversation());
    const reply = await turn(conversation.id, graphRequest({ batch_ids: ["batch-0419", "batch-0420"] }));
    const chart = reply.content.artifacts[0]!;
    expect(chart.batch_ids).toEqual(["batch-0419", "batch-0420"]);
    expect(chart.figure.data.map((t) => t.name)).toEqual(["batch-0419", "batch-0420"]);
    expect(chart.figure.data[1]).toMatchObject({ y: [10, 13, 15] });
  });

  it("finds the 33 ms change at iteration 2 and discloses the missing analysis_b", async () => {
    const conversation = await run(mockCreateConversation());
    const reply = await turn(
      conversation.id,
      graphRequest({ mode: "analyze", content: "What changed?", batch_ids: ["batch-0419", "batch-0420"] }),
    );
    expect(reply.content.text).toContain("iteration 2: 48 ms to 15 ms, a 33 ms difference");
    expect(reply.content.text).toContain("analysis_b exists for batch-0419 but not for batch-0420");
    expect(reply.content.artifacts[0]!.batch_ids).toEqual(["batch-0419", "batch-0420"]);
  });

  it("explains missing data and asks for clarification when the request is unclear", async () => {
    const conversation = await run(mockCreateConversation());
    const missing = await turn(conversation.id, graphRequest({ batch_ids: ["batch-0400"] }));
    expect(missing.content).toMatchObject({ artifacts: [] });
    expect(missing.content.text).toContain("no latency measurements");

    const unclear = await turn(conversation.id, graphRequest({ content: "Show me something" }));
    expect(unclear.content.options).toHaveLength(2);
  });

  it("fails a #fail message once, then succeeds on retry", async () => {
    const conversation = await run(mockCreateConversation());
    const request = graphRequest({ content: "Plot mean latency by iteration #fail" });
    const failed = await turn(conversation.id, request);
    expect(failed.execution).toMatchObject({ status: "failed", error: expect.stringContaining("Retry") });

    const retried = await turn(conversation.id, request);
    expect(retried.execution.status).toBe("completed");
    expect(retried.content.artifacts).toHaveLength(1);
  });
});

describe("mock assistant persistence", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("restores conversations after a page refresh and finishes replies that were running", async () => {
    const saved = new Map<string, string>();
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => saved.get(k) ?? null,
      setItem: (k: string, v: string) => void saved.set(k, v),
      removeItem: (k: string) => void saved.delete(k),
    });

    vi.resetModules();
    const before = await import("./mockAssistant");
    const conversation = await run(before.mockCreateConversation());
    await run(before.mockSubmitMessage(conversation.id, graphRequest(), crypto.randomUUID()));

    vi.resetModules(); // a refresh: fresh module state, same storage
    const after = await import("./mockAssistant");
    expect((await run(after.mockListConversations())).map((c) => c.id)).toContain(conversation.id);
    await vi.advanceTimersByTimeAsync(3_500);
    const session = await run(after.mockGetConversation(conversation.id));
    expect(session.messages[1]!.execution.status).toBe("completed");
    expect(session.messages[1]!.content).toEqual(graphReply);
  });
});
