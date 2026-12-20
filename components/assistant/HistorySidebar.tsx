import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import * as AlertDialog from "@radix-ui/react-alert-dialog";
import * as Dialog from "@radix-ui/react-dialog";
import * as DropdownMenu from "@radix-ui/react-dropdown-menu";
import { MoreHorizontal, PanelLeftClose, Pencil, SquarePen, Trash2 } from "lucide-react";
import {
  deleteConversation,
  listConversations,
  renameConversation,
  type Conversation,
} from "@/services/assistant";
import { assistantKeys } from "@/hooks/useAssistantExecution";
import { useToast } from "@/components/ui/Toast";

const DIALOG_CLASSES =
  "fixed left-1/2 top-1/2 z-50 w-[calc(100vw-2rem)] max-w-sm -translate-x-1/2 -translate-y-1/2 rounded-lg border bg-white p-6 shadow-xl border-zinc-200 dark:border-zinc-700 dark:bg-zinc-900";
const CANCEL_CLASSES =
  "rounded-md px-3 py-1.5 text-xs font-medium text-zinc-600 hover:bg-zinc-100 dark:text-zinc-400 dark:hover:bg-zinc-800";
const MENU_ITEM_CLASSES =
  "flex cursor-pointer items-center gap-2 rounded px-2 py-1.5 text-xs outline-none data-[disabled]:cursor-not-allowed data-[disabled]:opacity-50 data-[highlighted]:bg-zinc-100 dark:data-[highlighted]:bg-zinc-800";

interface HistorySidebarProps {
  activeId: string | undefined;
  /** The open conversation has a running reply, so it can't be deleted */
  activeIsBusy: boolean;
  onNew: () => void;
  onCollapse: () => void;
  /** After following a link (closes the mobile drawer) */
  onNavigate: () => void;
  onDeleted: (conversationId: string) => void;
}

function RenameDialog({ conversation, onClose }: { conversation: Conversation; onClose: () => void }) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const [title, setTitle] = useState(conversation.title);
  const rename = useMutation({
    mutationFn: () => renameConversation(conversation.id, title.trim()),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: assistantKeys.history });
      void queryClient.invalidateQueries({ queryKey: assistantKeys.conversation(conversation.id) });
      onClose();
    },
    onError: (error) => toast(error.message, "error"),
  });

  return (
    <Dialog.Root open onOpenChange={(open) => !open && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-black/40" />
        <Dialog.Content aria-describedby={undefined} className={DIALOG_CLASSES}>
          <Dialog.Title className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">Rename conversation</Dialog.Title>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (title.trim()) rename.mutate();
            }}
          >
            <input
              aria-label="Title"
              autoFocus
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              className="mt-3 w-full rounded-md border px-2.5 py-1.5 text-sm border-zinc-200 bg-white text-zinc-800 focus:border-zinc-400 focus:outline-none dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:focus:border-zinc-500"
            />
            <div className="mt-4 flex justify-end gap-2">
              <Dialog.Close asChild>
                <button type="button" className={CANCEL_CLASSES}>
                  Cancel
                </button>
              </Dialog.Close>
              <button
                type="submit"
                disabled={!title.trim() || rename.isPending}
                className="rounded-md bg-blue-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-blue-500 disabled:opacity-60"
              >
                {rename.isPending ? "Saving…" : "Save"}
              </button>
            </div>
          </form>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

function DeleteDialog({
  conversation,
  onClose,
  onDeleted,
}: {
  conversation: Conversation;
  onClose: () => void;
  onDeleted: (id: string) => void;
}) {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const remove = useMutation({
    mutationFn: () => deleteConversation(conversation.id),
    onSuccess: () => {
      queryClient.removeQueries({ queryKey: assistantKeys.conversation(conversation.id) });
      void queryClient.invalidateQueries({ queryKey: assistantKeys.history });
      onDeleted(conversation.id);
      onClose();
    },
    onError: (error) => {
      toast(error.message, "error");
      onClose();
    },
  });

  return (
    <AlertDialog.Root open onOpenChange={(open) => !open && onClose()}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="fixed inset-0 z-40 bg-black/40" />
        <AlertDialog.Content className={DIALOG_CLASSES}>
          <AlertDialog.Title className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">
            Delete this conversation?
          </AlertDialog.Title>
          <AlertDialog.Description className="mt-2 text-xs text-zinc-500 dark:text-zinc-400">
            “{conversation.title}” and its graphs will be removed. This can't be undone.
          </AlertDialog.Description>
          <div className="mt-4 flex justify-end gap-2">
            <AlertDialog.Cancel asChild>
              <button className={CANCEL_CLASSES}>Cancel</button>
            </AlertDialog.Cancel>
            <AlertDialog.Action asChild>
              <button
                disabled={remove.isPending}
                onClick={(e) => {
                  e.preventDefault();
                  remove.mutate();
                }}
                className="rounded-md bg-red-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-red-500 disabled:opacity-60"
              >
                {remove.isPending ? "Deleting…" : "Delete"}
              </button>
            </AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  );
}

/** New conversation, recent titles and a Rename / Delete menu per row. */
export function HistorySidebar({ activeId, activeIsBusy, onNew, onCollapse, onNavigate, onDeleted }: HistorySidebarProps) {
  const history = useQuery({ queryKey: assistantKeys.history, queryFn: ({ signal }) => listConversations(signal) });
  const [renaming, setRenaming] = useState<Conversation | null>(null);
  const [deleting, setDeleting] = useState<Conversation | null>(null);

  return (
    <div className="flex h-full flex-col">
      <div className="flex h-12 shrink-0 items-center gap-1 px-2">
        <button
          type="button"
          onClick={onNew}
          className="inline-flex h-8 flex-1 items-center gap-2 rounded-md px-2 text-sm font-medium text-zinc-700 hover:bg-zinc-100 dark:text-zinc-300 dark:hover:bg-zinc-800/60"
        >
          <SquarePen size={15} />
          New conversation
        </button>
        <button
          type="button"
          aria-label="Hide history"
          title="Hide history"
          onClick={onCollapse}
          className="flex h-8 w-8 items-center justify-center rounded-md text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
        >
          <PanelLeftClose size={16} />
        </button>
      </div>

      <nav aria-label="Conversations" className="min-h-0 flex-1 overflow-y-auto px-2 pb-4">
        {history.isLoading && <p className="px-2 py-2 text-xs text-zinc-400">Loading…</p>}
        {history.isError && (
          <p className="px-2 py-2 text-xs text-zinc-500 dark:text-zinc-400">
            Couldn't load history.{" "}
            <button type="button" onClick={() => void history.refetch()} className="font-medium text-blue-600 hover:underline dark:text-blue-400">
              Retry
            </button>
          </p>
        )}
        {history.data?.length === 0 && <p className="px-2 py-2 text-xs text-zinc-400">No conversations yet</p>}
        <ul className="flex flex-col gap-0.5">
          {history.data?.map((conversation) => {
            const isActive = conversation.id === activeId;
            return (
              <li
                key={conversation.id}
                className={`group flex items-center rounded-md ${
                  isActive ? "bg-zinc-100 dark:bg-zinc-800/70" : "hover:bg-zinc-100/70 dark:hover:bg-zinc-800/40"
                }`}
              >
                <Link
                  to={`/assistant/${encodeURIComponent(conversation.id)}`}
                  onClick={onNavigate}
                  aria-current={isActive ? "page" : undefined}
                  className={`min-w-0 flex-1 truncate px-2 py-1.5 text-sm ${
                    isActive ? "text-zinc-900 dark:text-zinc-100" : "text-zinc-600 dark:text-zinc-400"
                  }`}
                >
                  {conversation.title}
                </Link>
                <DropdownMenu.Root>
                  <DropdownMenu.Trigger asChild>
                    <button
                      type="button"
                      aria-label={`Options for ${conversation.title}`}
                      className="mr-1 flex h-6 w-6 shrink-0 items-center justify-center rounded text-zinc-400 opacity-0 hover:text-zinc-700 focus-visible:opacity-100 group-hover:opacity-100 data-[state=open]:opacity-100 dark:hover:text-zinc-200 [@media(hover:none)]:opacity-100"
                    >
                      <MoreHorizontal size={15} />
                    </button>
                  </DropdownMenu.Trigger>
                  <DropdownMenu.Portal>
                    <DropdownMenu.Content
                      align="end"
                      sideOffset={4}
                      className="z-50 min-w-32 rounded-md border border-zinc-200 bg-white p-1 text-zinc-700 shadow-lg dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-300"
                    >
                      <DropdownMenu.Item className={MENU_ITEM_CLASSES} onSelect={() => setRenaming(conversation)}>
                        <Pencil size={13} />
                        Rename
                      </DropdownMenu.Item>
                      <DropdownMenu.Item
                        className={`${MENU_ITEM_CLASSES} text-red-600 dark:text-red-400`}
                        disabled={isActive && activeIsBusy}
                        onSelect={() => setDeleting(conversation)}
                      >
                        <Trash2 size={13} />
                        {isActive && activeIsBusy ? "Delete (reply running)" : "Delete"}
                      </DropdownMenu.Item>
                    </DropdownMenu.Content>
                  </DropdownMenu.Portal>
                </DropdownMenu.Root>
              </li>
            );
          })}
        </ul>
      </nav>

      {renaming && <RenameDialog conversation={renaming} onClose={() => setRenaming(null)} />}
      {deleting && <DeleteDialog conversation={deleting} onClose={() => setDeleting(null)} onDeleted={onDeleted} />}
    </div>
  );
}
