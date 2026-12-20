import { useEffect, useLayoutEffect, useRef } from "react";
import type { AssistantMessage, Execution } from "@/services/assistant";
import { followBottom } from "./followBottom";
import { MessageItem } from "./MessageItem";

/** Within this distance of the bottom, new content keeps the view pinned to it. */
const STICK_THRESHOLD_PX = 80;

interface ConversationProps {
  conversationId: string;
  messages: AssistantMessage[];
  /** Polled state of the latest execution, newer than the messages' snapshot */
  activeExecution: Execution | undefined;
  connectionLost: boolean;
  /** Changes when the user sends: pin to the bottom again */
  pinToken: number;
  onChoose: (option: string) => void;
  onRetry: (message: AssistantMessage) => void;
}

/**
 * The messages, newest at the bottom. New content (replies, charts finishing
 * rendering) and a growing composer follow the bottom only while the user is
 * already there; once they scroll up to read, nothing moves until they come
 * back or send.
 */
export function Conversation({
  conversationId,
  messages,
  activeExecution,
  connectionLost,
  pinToken,
  onChoose,
  onRetry,
}: ConversationProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);

  const scrollToBottom = () => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  };

  // Opening a conversation or sending starts at the bottom.
  useLayoutEffect(() => {
    pinned.current = true;
    scrollToBottom();
  }, [conversationId, pinToken]);

  // Content growing (new messages, charts rendering) or the view shrinking (the
  // composer growing) keeps a pinned view at the bottom.
  useEffect(() => {
    const scroller = scrollRef.current;
    const content = contentRef.current;
    if (!scroller || !content) return;
    return followBottom(scroller, content, () => pinned.current);
  }, []);

  const onScroll = () => {
    const el = scrollRef.current;
    if (el) pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < STICK_THRESHOLD_PX;
  };

  const lastIndex = messages.length - 1;
  return (
    <div ref={scrollRef} onScroll={onScroll} className="min-h-0 flex-1 overflow-y-auto px-4">
      <div ref={contentRef} className="flex flex-col gap-8 pb-8 pt-4">
        {messages.map((message, i) => (
          <MessageItem
            key={message.id}
            message={message}
            execution={
              activeExecution?.execution_id === message.execution.execution_id ? activeExecution : message.execution
            }
            isLatest={i === lastIndex}
            connectionLost={connectionLost}
            onChoose={onChoose}
            onRetry={() => onRetry(message)}
          />
        ))}
      </div>
    </div>
  );
}
