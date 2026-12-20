import { ApiError } from "./api";
import type {
  AssistantMessage,
  AssistantMode,
  Conversation,
  ConversationSession,
  Execution,
  MessageContent,
  SubmitMessageRequest,
} from "./assistant";
import graphReply from "./fixtures/assistant/Content.graph.json";
import analyzeReply from "./fixtures/assistant/Content.analyze.json";
import normalReply from "./fixtures/assistant/Content.normal.json";

// In-memory assistant for VITE_ASSISTANT_MOCK=true. Replies are scripted per
// mode from the shared contract fixtures; an execution is queued, then
// running, then completed a few seconds after submission, computed on read.

const QUEUED_MS = 500;
const COMPLETE_MS = 3_000;
const MAX_MESSAGE_CHARS = 4000;
const MAX_TITLE_CHARS = 80;

const REPLIES: Record<AssistantMode, MessageContent> = {
  normal: normalReply as MessageContent,
  graph: graphReply as MessageContent,
  analyze: analyzeReply as MessageContent,
};

const STAGES: Record<AssistantMode, string> = {
  normal: "Writing answer",
  graph: "Building chart",
  analyze: "Querying data",
};

interface MockExecution {
  execution: Execution;
  conversationId: string;
  mode: AssistantMode;
  submittedAt: number;
}

interface MockConversation {
  conversation: Conversation;
  titleIsCustom: boolean;
  /** Messages without their execution snapshot, which is attached on read */
  messages: (Omit<AssistantMessage, "execution"> & { executionId: string })[];
  /** Idempotency-Key → the execution it started and the request it carried */
  requests: Map<string, { executionId: string; fingerprint: string }>;
}

const conversations = new Map<string, MockConversation>();
const executions = new Map<string, MockExecution>();
let counter = 0;

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function nextId(prefix: string): string {
  return `${prefix}-${String(++counter).padStart(4, "0")}`;
}

function now(): string {
  return new Date().toISOString();
}

function error(status: number, message: string): ApiError {
  return new ApiError({ code: "SERVER_ERROR", status, message });
}

function findConversation(conversationId: string): MockConversation {
  const entry = conversations.get(conversationId);
  if (!entry) throw error(404, `Conversation ${conversationId} not found`);
  return entry;
}

function findExecution(executionId: string): MockExecution {
  const entry = executions.get(executionId);
  if (!entry) throw error(404, `Execution ${executionId} not found`);
  return entry;
}

function isTerminal(execution: Execution): boolean {
  return ["completed", "failed", "cancelled"].includes(execution.status);
}

/** First line, whitespace collapsed, at most 80 characters. */
function titleFrom(text: string): string {
  const firstLine = text.trim().split("\n")[0] ?? "";
  return firstLine.replace(/\s+/g, " ").slice(0, MAX_TITLE_CHARS);
}

/** Moves an execution along by elapsed time and writes the reply on completion. */
function advance(entry: MockExecution): Execution {
  const { execution } = entry;
  if (isTerminal(execution)) return execution;

  const elapsed = Date.now() - entry.submittedAt;
  if (elapsed < QUEUED_MS) return execution;
  if (elapsed < COMPLETE_MS) {
    entry.execution = { execution_id: execution.execution_id, status: "running", stage: STAGES[entry.mode] };
    return entry.execution;
  }

  entry.execution = { execution_id: execution.execution_id, status: "completed" };
  const conversation = conversations.get(entry.conversationId);
  const reply = conversation?.messages.find(
    (m) => m.role === "assistant" && m.executionId === execution.execution_id,
  );
  if (conversation && reply) {
    reply.content = structuredClone(REPLIES[entry.mode]);
    conversation.conversation.updated_at = now();
  }
  return entry.execution;
}

function hasActiveExecution(entry: MockConversation): boolean {
  return entry.messages.some((m) => {
    const execution = executions.get(m.executionId);
    return execution !== undefined && !isTerminal(advance(execution));
  });
}

function validate(request: SubmitMessageRequest): void {
  // Same rule as openapi.yaml (pattern \S): at least one non-whitespace character.
  if (!/\S/.test(request.content)) throw error(422, "Enter a message");
  if (request.content.length > MAX_MESSAGE_CHARS) {
    throw error(422, `Messages are limited to ${MAX_MESSAGE_CHARS} characters`);
  }
  if (request.mode !== "normal" && request.batch_ids.length === 0) {
    throw error(422, "Select a batch to continue");
  }
  if (new Set(request.batch_ids).size !== request.batch_ids.length) {
    throw error(422, "Each batch can be selected once");
  }
}

// ── Mock API ──────────────────────────────────────────────────

export async function mockListConversations(): Promise<Conversation[]> {
  await delay(200);
  return [...conversations.values()]
    .filter((c) => c.messages.length > 0)
    .map((c) => ({ ...c.conversation }))
    .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

export async function mockCreateConversation(title?: string): Promise<Conversation> {
  await delay(150);
  const conversation: Conversation = { id: nextId("conv"), title: title ?? "New conversation", updated_at: now() };
  conversations.set(conversation.id, {
    conversation,
    titleIsCustom: title !== undefined,
    messages: [],
    requests: new Map(),
  });
  return { ...conversation };
}

export async function mockGetConversation(conversationId: string): Promise<ConversationSession> {
  await delay(200);
  const entry = findConversation(conversationId);
  const messages = entry.messages.map(({ executionId, ...message }) => ({
    ...structuredClone(message),
    execution: { ...advance(findExecution(executionId)) },
  }));
  return { conversation: { ...entry.conversation }, messages };
}

export async function mockRenameConversation(conversationId: string, title: string): Promise<Conversation> {
  await delay(150);
  const entry = findConversation(conversationId);
  if (!title.trim()) throw error(422, "Enter a title");
  entry.conversation.title = title;
  entry.conversation.updated_at = now();
  entry.titleIsCustom = true;
  return { ...entry.conversation };
}

export async function mockDeleteConversation(conversationId: string): Promise<void> {
  await delay(200);
  const entry = findConversation(conversationId);
  if (hasActiveExecution(entry)) throw error(409, "Stop the running reply before deleting this conversation");
  for (const message of entry.messages) executions.delete(message.executionId);
  conversations.delete(conversationId);
}

export async function mockSubmitMessage(
  conversationId: string,
  request: SubmitMessageRequest,
  idempotencyKey: string,
): Promise<Execution> {
  await delay(250);
  const entry = findConversation(conversationId);
  validate(request);

  const fingerprint = JSON.stringify([request.mode, request.content, request.batch_ids]);
  const seen = entry.requests.get(idempotencyKey);
  if (seen) {
    if (seen.fingerprint !== fingerprint) {
      throw error(422, "This Idempotency-Key was already used for a different message");
    }
    return { ...advance(findExecution(seen.executionId)) };
  }
  if (hasActiveExecution(entry)) throw error(409, "Another reply is still running in this conversation");

  const execution: Execution = { execution_id: nextId("exec"), status: "queued" };
  executions.set(execution.execution_id, {
    execution,
    conversationId,
    mode: request.mode,
    submittedAt: Date.now(),
  });
  entry.requests.set(idempotencyKey, { executionId: execution.execution_id, fingerprint });

  const createdAt = now();
  const turn = { mode: request.mode, batch_ids: [...request.batch_ids], created_at: createdAt, executionId: execution.execution_id };
  entry.messages.push(
    { id: nextId("msg"), role: "user", content: { text: request.content, artifacts: [] }, ...turn },
    { id: nextId("msg"), role: "assistant", content: { text: "", artifacts: [] }, ...turn },
  );
  if (!entry.titleIsCustom && entry.messages.length === 2) entry.conversation.title = titleFrom(request.content);
  entry.conversation.updated_at = createdAt;
  return { ...execution };
}

export async function mockGetExecution(executionId: string): Promise<Execution> {
  await delay(100);
  return { ...advance(findExecution(executionId)) };
}

export async function mockCancelExecution(executionId: string): Promise<Execution> {
  await delay(150);
  const entry = findExecution(executionId);
  if (!isTerminal(advance(entry))) {
    entry.execution = { execution_id: executionId, status: "cancelled" };
  }
  return { ...entry.execution };
}
