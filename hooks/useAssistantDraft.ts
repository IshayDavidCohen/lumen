import { create } from "zustand";
import type { AssistantMode } from "@/services/assistant";
import { uuidv4 } from "@/lib/uuid";

/** Draft key for a conversation that hasn't been created yet. */
export const NEW_DRAFT = "new";

export interface AssistantDraft {
  text: string;
  mode: AssistantMode;
  batchIds: string[];
  /**
   * Idempotency-Key of the send in progress or last failed send, with the
   * request it was made for. Resending the same request reuses the key; a
   * changed text, mode or selection gets a new one.
   */
  pending: { key: string; fingerprint: string } | null;
}

export const EMPTY_DRAFT: AssistantDraft = { text: "", mode: "normal", batchIds: [], pending: null };

type DraftFields = Pick<AssistantDraft, "text" | "mode" | "batchIds">;

interface DraftState {
  /** One draft per conversation (and NEW_DRAFT), kept while switching conversations */
  drafts: Record<string, AssistantDraft>;
  update: (id: string, patch: Partial<DraftFields>) => void;
  /** Replace a draft, e.g. a deep link that opens a new draft with one batch selected. */
  reset: (id: string, fields?: Partial<DraftFields>) => void;
  /** Idempotency-Key for sending the draft as it is now. */
  keyFor: (id: string) => string;
  /**
   * The send succeeded: clear its key and, unless the user has typed since,
   * its text. Mode and selection stay for follow-ups.
   */
  sent: (id: string) => void;
  /** A new conversation was created from a draft: move the draft to it. */
  move: (from: string, to: string) => void;
  remove: (id: string) => void;
}

function fingerprint(draft: AssistantDraft): string {
  return JSON.stringify([draft.text, draft.mode, draft.batchIds]);
}

export const useAssistantDrafts = create<DraftState>((set, get) => {
  const draft = (id: string) => get().drafts[id] ?? EMPTY_DRAFT;
  const put = (id: string, value: AssistantDraft) =>
    set((state) => ({ drafts: { ...state.drafts, [id]: value } }));

  return {
    drafts: {},
    update: (id, patch) => put(id, { ...draft(id), ...patch }),
    reset: (id, fields) => put(id, { ...EMPTY_DRAFT, ...fields }),
    keyFor: (id) => {
      const current = draft(id);
      const print = fingerprint(current);
      if (current.pending?.fingerprint === print) return current.pending.key;
      const key = uuidv4();
      put(id, { ...current, pending: { key, fingerprint: print } });
      return key;
    },
    sent: (id) => {
      const current = draft(id);
      const unchanged = current.pending?.fingerprint === fingerprint(current);
      put(id, { ...current, text: unchanged ? "" : current.text, pending: null });
    },
    move: (from, to) =>
      set((state) => ({ drafts: { ...state.drafts, [to]: draft(from), [from]: EMPTY_DRAFT } })),
    remove: (id) =>
      set((state) => {
        const { [id]: _removed, ...rest } = state.drafts;
        return { drafts: rest };
      }),
  };
});
