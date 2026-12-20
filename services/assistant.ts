import { apiDelete, apiGet, apiPatch, apiPost, BASE_URL } from "./api";
import {
  mockCancelExecution,
  mockCreateConversation,
  mockDeleteConversation,
  mockGetConversation,
  mockGetExecution,
  mockListConversations,
  mockRenameConversation,
  mockSubmitMessage,
} from "./mockAssistant";

// Client for the assistant service. The contract is
// Lumen-Assistant-M0/lumen-assistant/openapi.yaml; keep these types in step with it
// and with services/fixtures/assistant/, which the service's contract test checks.

type AssistantEnv = Pick<ImportMetaEnv, "VITE_MOCK" | "VITE_ASSISTANT_MOCK" | "VITE_ASSISTANT_BASE_URL">;

/** VITE_ASSISTANT_MOCK wins when set (including "false"); empty or unset falls back to VITE_MOCK. */
export function assistantMockEnabled(env: AssistantEnv): boolean {
  return (env.VITE_ASSISTANT_MOCK || env.VITE_MOCK) === "true";
}

/** VITE_ASSISTANT_BASE_URL when set, otherwise the app's base URL. */
export function assistantBaseUrl(env: AssistantEnv, fallback: string): string {
  return env.VITE_ASSISTANT_BASE_URL || fallback;
}

const USE_MOCK = assistantMockEnabled(import.meta.env);
const ASSISTANT_URL = assistantBaseUrl(import.meta.env, BASE_URL);

// ── Types ─────────────────────────────────────────────────────

export type AssistantMode = "normal" | "graph" | "analyze";

export type ExecutionStatus = "queued" | "running" | "completed" | "failed" | "cancelled";

/** Longest message the service accepts (openapi `Submit.content.maxLength`). */
export const MAX_MESSAGE_CHARS = 4000;

export interface Conversation {
  id: string;
  title: string;
  updated_at: string;
}

export interface Execution {
  /** Assistant execution, not an ETL run_id */
  execution_id: string;
  status: ExecutionStatus;
  /** Current step, e.g. "Querying data"; omitted when there is none */
  stage?: string;
  /** Readable failure reason; omitted unless failed */
  error?: string;
}

/** Plotly figure with x and y already resolved to arrays by the service. */
export interface PlotlyFigure {
  data: Record<string, unknown>[];
  layout: Record<string, unknown>;
}

export interface AssistantChart {
  type: "plotly";
  figure: PlotlyFigure;
  /** Batches the chart's data came from */
  batch_ids: string[];
  /** Aggregation or sampling note, written by the service, e.g. "avg(latency_ms) per batch_id, iteration from analysis_a." */
  note: string;
}

export interface MessageContent {
  /** Markdown; empty while the reply is pending */
  text: string;
  artifacts: AssistantChart[];
  /** Choices for the next reply when the assistant asks for information */
  options?: string[];
}

export interface AssistantMessage {
  id: string;
  role: "user" | "assistant";
  mode: AssistantMode;
  /** The selection submitted with this turn */
  batch_ids: string[];
  content: MessageContent;
  created_at: string;
  /** Both messages of a turn carry the same current execution snapshot */
  execution: Execution;
}

export interface ConversationSession {
  conversation: Conversation;
  /** Submission order, including pending replies */
  messages: AssistantMessage[];
}

export interface SubmitMessageRequest {
  mode: AssistantMode;
  content: string;
  /** Required (at least one) in graph and analyze modes */
  batch_ids: string[];
}

export function isTerminalStatus(status: ExecutionStatus): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

// ── Service API ───────────────────────────────────────────────

function conversationPath(conversationId: string): string {
  return `/assistant/conversations/${encodeURIComponent(conversationId)}`;
}

function executionPath(executionId: string): string {
  return `/assistant/executions/${encodeURIComponent(executionId)}`;
}

/** The caller's conversations that have messages, most recently updated first. */
export async function listConversations(signal?: AbortSignal): Promise<Conversation[]> {
  if (USE_MOCK) return mockListConversations();
  return apiGet<Conversation[]>("/assistant/conversations", signal, ASSISTANT_URL);
}

/** Without a title, the service names it after the first message. */
export async function createConversation(title?: string): Promise<Conversation> {
  if (USE_MOCK) return mockCreateConversation(title);
  return apiPost<Conversation>(
    "/assistant/conversations",
    title ? { title } : {},
    undefined,
    undefined,
    ASSISTANT_URL,
  );
}

export async function getConversation(
  conversationId: string,
  signal?: AbortSignal,
): Promise<ConversationSession> {
  if (USE_MOCK) return mockGetConversation(conversationId);
  return apiGet<ConversationSession>(conversationPath(conversationId), signal, ASSISTANT_URL);
}

export async function renameConversation(
  conversationId: string,
  title: string,
): Promise<Conversation> {
  if (USE_MOCK) return mockRenameConversation(conversationId, title);
  return apiPatch<Conversation>(conversationPath(conversationId), { title }, undefined, ASSISTANT_URL);
}

/** Rejected with 409 while a reply is running. */
export async function deleteConversation(conversationId: string): Promise<void> {
  if (USE_MOCK) return mockDeleteConversation(conversationId);
  return apiDelete(conversationPath(conversationId), undefined, ASSISTANT_URL);
}

/**
 * Starts a reply. Poll the returned execution, then refetch the conversation
 * once it is terminal. 409 if another reply in the conversation is running.
 *
 * `idempotencyKey` (UUID, see lib/uuid.ts) identifies this one send, as for
 * batch notes: resend the same message with the same key after a lost response
 * and the service returns the original execution instead of starting another.
 */
export async function submitMessage(
  conversationId: string,
  request: SubmitMessageRequest,
  idempotencyKey: string,
): Promise<Execution> {
  if (USE_MOCK) return mockSubmitMessage(conversationId, request, idempotencyKey);
  return apiPost<Execution>(
    `${conversationPath(conversationId)}/messages`,
    request,
    undefined,
    { "Idempotency-Key": idempotencyKey },
    ASSISTANT_URL,
  );
}

export async function getExecution(executionId: string, signal?: AbortSignal): Promise<Execution> {
  if (USE_MOCK) return mockGetExecution(executionId);
  return apiGet<Execution>(executionPath(executionId), signal, ASSISTANT_URL);
}

/** Safe to repeat; returns the terminal state if the execution already ended. */
export async function cancelExecution(executionId: string): Promise<Execution> {
  if (USE_MOCK) return mockCancelExecution(executionId);
  return apiPost<Execution>(`${executionPath(executionId)}/cancel`, {}, undefined, undefined, ASSISTANT_URL);
}
