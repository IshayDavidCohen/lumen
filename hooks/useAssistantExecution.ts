import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getExecution, isTerminalStatus, type Execution } from "@/services/assistant";

const POLL_INTERVAL_MS = 2_000;

export const assistantKeys = {
  history: ["assistant", "conversations"] as const,
  conversation: (id: string) => ["assistant", "conversation", id] as const,
  execution: (id: string) => ["assistant", "execution", id] as const,
  batches: ["assistant", "batches"] as const,
};

/**
 * Polls the conversation's active execution every 2 s until it ends, then
 * refetches the conversation and history. `snapshot` is the latest execution
 * the conversation shows; nothing is polled once it is terminal.
 *
 * Leaving the conversation stops polling without cancelling the work; coming
 * back resumes it from the conversation's snapshot. A failed poll means the
 * status is unknown (`connectionLost`); polling continues until it recovers.
 */
export function useAssistantExecution(conversationId: string | undefined, snapshot: Execution | undefined) {
  const queryClient = useQueryClient();
  const activeId = snapshot && !isTerminalStatus(snapshot.status) ? snapshot.execution_id : undefined;

  const query = useQuery({
    queryKey: assistantKeys.execution(activeId ?? ""),
    queryFn: ({ signal }) => getExecution(activeId!, signal),
    enabled: activeId !== undefined,
    staleTime: 0,
    retry: false,
    refetchInterval: (q) => (q.state.data && isTerminalStatus(q.state.data.status) ? false : POLL_INTERVAL_MS),
    refetchIntervalInBackground: true,
  });

  const polled = activeId ? query.data : undefined;
  const finished = polled !== undefined && isTerminalStatus(polled.status);

  useEffect(() => {
    if (!finished || !conversationId) return;
    void queryClient.invalidateQueries({ queryKey: assistantKeys.conversation(conversationId) });
    void queryClient.invalidateQueries({ queryKey: assistantKeys.history });
  }, [finished, conversationId, queryClient]);

  return {
    /** The freshest state of the latest execution */
    execution: polled ?? snapshot,
    connectionLost: activeId !== undefined && query.isError,
  };
}
