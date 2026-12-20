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
import { scriptedReply } from "./mockAssistantReplies";

// In-memory assistant for VITE_ASSISTANT_MOCK=true, saved to localStorage so
// conversations survive a page refresh. Replies are scripted
// (mockAssistantReplies.ts). An execution is queued, then running, then
// finished a few seconds after submission, computed from its submission time
// on every read, so one that was running before a refresh still finishes.
//
// Mock-only: a message containing "#fail" fails the first time it is sent in
// a conversation, and succeeds when retried, to demonstrate recovery.

const STORAGE_KEY = "lumen-assistant-mock-v1";
const QUEUED_MS = 500;
const FAIL_MS = 1_800;
const COMPLETE_MS = 3_000;
const MAX_MESSAGE_CHARS = 4000;
const MAX_TITLE_CHARS = 80;
const FAIL_TRIGGER = /#fail\b/i;

const STAGES: Record<AssistantMode, string> = {
  normal: "Writing answer",
  graph: "Building chart",
  analyze: "Querying data",
};

type StoredMessage = Omit<AssistantMessage, "execution"> & { executionId: string };

interface StoredConversation {
  conversation: Conversation;
  titleIsCustom: boolean;
  messages: StoredMessage[];
  /** Idempotency-Key → the execution it started and the request it carried */
  requests: Record<string, { executionId: string; fingerprint: string }>;
}

interface StoredExecution {
  execution: Execution;
  conversationId: string;
  mode: AssistantMode;
  submittedAt: number;
  /** Decided at submission, revealed when the execution finishes */
  outcome: { reply: MessageContent } | { error: string };
}

interface MockState {
  counter: number;
  conversations: Record<string, StoredConversation>;
  executions: Record<string, StoredExecution>;
  /** Conversation + message pairs whose "#fail" has already failed once */
  failedOnce: string[];
}

let state: MockState | null = null;

function storage(): Storage | null {
  return typeof localStorage === "undefined" ? null : localStorage;
}

function db(): MockState {
  if (state) return state;
  try {
    const raw = storage()?.getItem(STORAGE_KEY);
    if (raw) state = JSON.parse(raw) as MockState;
  } catch {
    // corrupt or unavailable storage: start empty
  }
  state ??= { counter: 0, conversations: {}, executions: {}, failedOnce: [] };
  return state;
}

function save(): void {
  try {
    storage()?.setItem(STORAGE_KEY, JSON.stringify(db()));
  } catch {
    // storage full or unavailable: keep working in memory
  }
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function nextId(prefix: string): string {
  return `${prefix}-${String(++db().counter).padStart(4, "0")}`;
}

function now(): string {
  return new Date().toISOString();
}

function error(status: number, message: string): ApiError {
  return new ApiError({ code: "SERVER_ERROR", status, message });
}

function findConversation(conversationId: string): StoredConversation {
  const entry = db().conversations[conversationId];
  if (!entry) throw error(404, `Conversation ${conversationId} not found`);
  return entry;
}

function findExecution(executionId: string): StoredExecution {
  const entry = db().executions[executionId];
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

/** Moves an execution along by elapsed time and writes its outcome when it finishes. */
function advance(entry: StoredExecution): Execution {
  const { execution } = entry;
  if (isTerminal(execution)) return execution;

  const id = execution.execution_id;
  const elapsed = Date.now() - entry.submittedAt;
  const fails = "error" in entry.outcome;
  const finishAt = fails ? FAIL_MS : COMPLETE_MS;

  if (elapsed < QUEUED_MS) return execution;
  if (elapsed < finishAt) {
    if (execution.status !== "running") {
      entry.execution = { execution_id: id, status: "running", stage: STAGES[entry.mode] };
      save();
    }
    return entry.execution;
  }

  const conversation = db().conversations[entry.conversationId];
  if ("error" in entry.outcome) {
    entry.execution = { execution_id: id, status: "failed", error: entry.outcome.error };
  } else {
    entry.execution = { execution_id: id, status: "completed" };
    const reply = conversation?.messages.find((m) => m.role === "assistant" && m.executionId === id);
    if (reply) reply.content = structuredClone(entry.outcome.reply);
  }
  if (conversation) conversation.conversation.updated_at = now();
  save();
  return entry.execution;
}

function hasActiveExecution(entry: StoredConversation): boolean {
  return entry.messages.some((m) => {
    const execution = db().executions[m.executionId];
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

function outcomeFor(conversationId: string, request: SubmitMessageRequest): StoredExecution["outcome"] {
  if (FAIL_TRIGGER.test(request.content)) {
    const failKey = `${conversationId}\n${request.content}`;
    if (!db().failedOnce.includes(failKey)) {
      db().failedOnce.push(failKey);
      return { error: "Simulated failure (mock #fail). Retry to recover." };
    }
  }
  const text = request.content.replace(FAIL_TRIGGER, "");
  return { reply: scriptedReply(request.mode, text, request.batch_ids) };
}

// ── Mock API ──────────────────────────────────────────────────

export async function mockListConversations(): Promise<Conversation[]> {
  await delay(200);
  return Object.values(db().conversations)
    .filter((c) => c.messages.length > 0)
    .map((c) => ({ ...c.conversation }))
    .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
}

export async function mockCreateConversation(title?: string): Promise<Conversation> {
  await delay(150);
  const conversation: Conversation = { id: nextId("conv"), title: title ?? "New conversation", updated_at: now() };
  db().conversations[conversation.id] = {
    conversation,
    titleIsCustom: title !== undefined,
    messages: [],
    requests: {},
  };
  save();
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
  save();
  return { ...entry.conversation };
}

export async function mockDeleteConversation(conversationId: string): Promise<void> {
  await delay(200);
  const entry = findConversation(conversationId);
  if (hasActiveExecution(entry)) throw error(409, "Stop the running reply before deleting this conversation");
  for (const message of entry.messages) delete db().executions[message.executionId];
  delete db().conversations[conversationId];
  save();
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
  const seen = entry.requests[idempotencyKey];
  if (seen) {
    if (seen.fingerprint !== fingerprint) {
      throw error(422, "This Idempotency-Key was already used for a different message");
    }
    return { ...advance(findExecution(seen.executionId)) };
  }
  if (hasActiveExecution(entry)) throw error(409, "Another reply is still running in this conversation");

  const execution: Execution = { execution_id: nextId("exec"), status: "queued" };
  db().executions[execution.execution_id] = {
    execution,
    conversationId,
    mode: request.mode,
    submittedAt: Date.now(),
    outcome: outcomeFor(conversationId, request),
  };
  entry.requests[idempotencyKey] = { executionId: execution.execution_id, fingerprint };

  const createdAt = now();
  const turn = { mode: request.mode, batch_ids: [...request.batch_ids], created_at: createdAt, executionId: execution.execution_id };
  entry.messages.push(
    { id: nextId("msg"), role: "user", content: { text: request.content, artifacts: [] }, ...turn },
    { id: nextId("msg"), role: "assistant", content: { text: "", artifacts: [] }, ...turn },
  );
  if (!entry.titleIsCustom && entry.messages.length === 2) entry.conversation.title = titleFrom(request.content);
  entry.conversation.updated_at = createdAt;
  save();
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
    save();
  }
  return { ...entry.execution };
}
