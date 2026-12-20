import { useEffect, useRef, useState, type ReactNode } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import * as Dialog from "@radix-ui/react-dialog";
import { PanelLeftOpen, SquarePen } from "lucide-react";
import { ApiError } from "@/services/api";
import {
  cancelExecution,
  createConversation,
  getConversation,
  getExecution,
  isTerminalStatus,
  submitMessage,
  type AssistantMessage,
  type Execution,
  type SubmitMessageRequest,
} from "@/services/assistant";
import { EMPTY_DRAFT, NEW_DRAFT, useAssistantDrafts } from "@/hooks/useAssistantDraft";
import { assistantKeys, useAssistantExecution } from "@/hooks/useAssistantExecution";
import { useToast } from "@/components/ui/Toast";
import { Composer } from "@/components/assistant/Composer";
import { Conversation } from "@/components/assistant/Conversation";
import { HistorySidebar } from "@/components/assistant/HistorySidebar";
import { uuidv4 } from "@/lib/uuid";

const SIDEBAR_KEY = "lumen-assistant-history";
const DESKTOP_QUERY = "(min-width: 768px)";

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const media = window.matchMedia(query);
    const onChange = () => setMatches(media.matches);
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
  }, [query]);
  return matches;
}

function HeaderButton({ label, onClick, children }: { label: string; onClick: () => void; children: ReactNode }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      className="flex h-8 w-8 items-center justify-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
    >
      {children}
    </button>
  );
}

export default function AssistantPage() {
  const { conversationId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const isDesktop = useMediaQuery(DESKTOP_QUERY);
  const [sidebarOpen, setSidebarOpen] = useState(() => localStorage.getItem(SIDEBAR_KEY) !== "closed");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [sending, setSending] = useState(false);
  const [pinToken, setPinToken] = useState(0);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const draftId = conversationId ?? NEW_DRAFT;
  const draft = useAssistantDrafts((s) => s.drafts[draftId]) ?? EMPTY_DRAFT;
  const drafts = useAssistantDrafts.getState;

  const session = useQuery({
    queryKey: assistantKeys.conversation(conversationId ?? ""),
    queryFn: ({ signal }) => getConversation(conversationId!, signal),
    enabled: conversationId !== undefined,
    retry: (count, error) => !(error instanceof ApiError && error.status === 404) && count < 2,
  });
  const messages = session.data?.messages ?? [];
  const latest = messages[messages.length - 1];
  const { execution, connectionLost } = useAssistantExecution(conversationId, latest?.execution);
  const isActive = execution !== undefined && !isTerminalStatus(execution.status);

  // Unknown or deleted conversation: back to a new draft.
  useEffect(() => {
    if (session.error instanceof ApiError && session.error.status === 404) {
      toast("That conversation no longer exists", "error");
      navigate("/assistant", { replace: true });
    }
  }, [session.error, navigate, toast]);

  // "Open in Assistant" deep link: a new draft with that batch selected.
  useEffect(() => {
    const batch = searchParams.get("batch");
    if (!batch || conversationId) return;
    drafts().reset(NEW_DRAFT, { batchIds: [batch] });
    setSearchParams({}, { replace: true });
  }, [searchParams, conversationId, setSearchParams, drafts]);

  // Reopening a conversation restores the mode and selection of its latest message.
  useEffect(() => {
    if (!conversationId || !session.data || drafts().drafts[conversationId]) return;
    const lastUser = [...session.data.messages].reverse().find((m) => m.role === "user");
    if (lastUser) drafts().reset(conversationId, { mode: lastUser.mode, batchIds: lastUser.batch_ids });
  }, [conversationId, session.data, drafts]);

  /** Show a new execution state, and wait for the conversation to include it. */
  const started = async (id: string, started: Execution) => {
    queryClient.setQueryData(assistantKeys.execution(started.execution_id), started);
    void queryClient.invalidateQueries({ queryKey: assistantKeys.history });
    await queryClient.invalidateQueries({ queryKey: assistantKeys.conversation(id) });
  };

  const fail = (error: unknown) => toast(error instanceof Error ? error.message : "Something went wrong", "error");

  const send = async () => {
    const current = drafts().drafts[draftId] ?? EMPTY_DRAFT;
    if (!/\S/.test(current.text) || sending || isActive) return;
    if (current.mode !== "normal" && current.batchIds.length === 0) return;

    const key = drafts().keyFor(draftId);
    const request: SubmitMessageRequest = { mode: current.mode, content: current.text, batch_ids: current.batchIds };
    setSending(true);
    setPinToken((t) => t + 1);
    let id = conversationId;
    try {
      if (!id) {
        id = (await createConversation()).id;
        drafts().move(NEW_DRAFT, id);
        navigate(`/assistant/${encodeURIComponent(id)}`, { replace: true });
      }
      const execution = await submitMessage(id, request, key);
      drafts().sent(id);
      await started(id, execution);
    } catch (error) {
      fail(error); // the text and its Idempotency-Key stay, so resending can't duplicate
    } finally {
      setSending(false);
      textareaRef.current?.focus();
    }
  };

  const stop = async () => {
    if (!conversationId || !execution) return;
    try {
      await started(conversationId, await cancelExecution(execution.execution_id));
    } catch (error) {
      fail(error);
    }
  };

  // Resend the failed turn's request as a new message, once its execution has ended.
  const retry = async (reply: AssistantMessage) => {
    const index = messages.findIndex((m) => m.id === reply.id);
    const asked = messages[index - 1];
    if (!conversationId || asked?.role !== "user") return;
    setSending(true);
    setPinToken((t) => t + 1);
    try {
      const prior = await getExecution(reply.execution.execution_id);
      if (!isTerminalStatus(prior.status)) {
        toast("The previous reply is still running", "info");
        return;
      }
      const request = { mode: asked.mode, content: asked.content.text, batch_ids: asked.batch_ids };
      await started(conversationId, await submitMessage(conversationId, request, uuidv4()));
    } catch (error) {
      fail(error);
    } finally {
      setSending(false);
    }
  };

  const choose = (option: string) => {
    drafts().update(draftId, { text: option });
    textareaRef.current?.focus();
  };

  const setSidebar = (open: boolean) => {
    setSidebarOpen(open);
    localStorage.setItem(SIDEBAR_KEY, open ? "open" : "closed");
  };
  const openHistory = () => (isDesktop ? setSidebar(true) : setDrawerOpen(true));
  const newConversation = () => {
    setDrawerOpen(false);
    navigate("/assistant");
  };
  const onDeleted = (id: string) => {
    drafts().remove(id);
    if (id === conversationId) navigate("/assistant", { replace: true });
  };

  const sidebar = (onCollapse: () => void, onNavigate: () => void) => (
    <HistorySidebar
      activeId={conversationId}
      activeIsBusy={isActive}
      onNew={newConversation}
      onCollapse={onCollapse}
      onNavigate={onNavigate}
      onDeleted={onDeleted}
    />
  );

  const composer = (
    <Composer
      ref={textareaRef}
      draft={draft}
      onChange={(patch) => drafts().update(draftId, patch)}
      onSend={() => void send()}
      onStop={() => void stop()}
      isActive={isActive}
      isSending={sending}
      autoFocus={isDesktop}
    />
  );

  // Centered composer until the first message is sent.
  const empty = conversationId === undefined ? !sending : session.data !== undefined && messages.length === 0 && !sending;
  const historyHidden = !isDesktop || !sidebarOpen;

  return (
    <div className="flex h-[calc(100dvh-3.5rem)] overflow-hidden">
      {isDesktop && sidebarOpen && (
        <aside className="w-64 shrink-0 border-r border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-950">
          {sidebar(() => setSidebar(false), () => {})}
        </aside>
      )}
      {!isDesktop && (
        <Dialog.Root open={drawerOpen} onOpenChange={setDrawerOpen}>
          <Dialog.Portal>
            <Dialog.Overlay className="fixed inset-0 z-40 bg-black/40" />
            <Dialog.Content
              aria-describedby={undefined}
              className="fixed inset-y-0 left-0 z-50 w-72 max-w-[85vw] border-r border-zinc-200 bg-white shadow-xl focus:outline-none dark:border-zinc-800 dark:bg-zinc-950"
            >
              <Dialog.Title className="sr-only">Conversations</Dialog.Title>
              {sidebar(() => setDrawerOpen(false), () => setDrawerOpen(false))}
            </Dialog.Content>
          </Dialog.Portal>
        </Dialog.Root>
      )}

      <section aria-label="Assistant" className="flex min-w-0 flex-1 flex-col">
        <div className="flex h-12 shrink-0 items-center gap-1 px-2">
          {historyHidden && (
            <>
              <HeaderButton label="Show history" onClick={openHistory}>
                <PanelLeftOpen size={16} />
              </HeaderButton>
              <HeaderButton label="New conversation" onClick={newConversation}>
                <SquarePen size={15} />
              </HeaderButton>
            </>
          )}
        </div>

        {empty ? (
          <div className="flex flex-1 flex-col items-center justify-center overflow-y-auto px-4 pb-[12vh]">
            <h1 className="mb-6 text-center text-2xl font-semibold tracking-tight text-zinc-900 dark:text-zinc-100">
              What would you like to investigate?
            </h1>
            <div className="w-full max-w-3xl">{composer}</div>
          </div>
        ) : (
          <>
            <Conversation
              conversationId={conversationId ?? NEW_DRAFT}
              messages={messages}
              activeExecution={execution}
              connectionLost={connectionLost}
              pinToken={pinToken}
              onChoose={choose}
              onRetry={(message) => void retry(message)}
            />
            <div className="shrink-0 px-4 pb-4">
              <div className="mx-auto max-w-3xl">{composer}</div>
            </div>
          </>
        )}
      </section>
    </div>
  );
}
