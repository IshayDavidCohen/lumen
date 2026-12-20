type Observer = Pick<ResizeObserver, "observe" | "disconnect">;
type ObserverConstructor = new (callback: () => void) => Observer;

/**
 * Keeps a pinned scroll view at the bottom when either its content grows
 * (replies, charts rendering) or the viewport itself shrinks (the composer
 * below it growing). A view the user scrolled away from is never moved.
 * Returns the cleanup.
 */
export function followBottom(
  scroller: Element & { scrollTop: number; scrollHeight: number },
  content: Element,
  isPinned: () => boolean,
  Observer: ObserverConstructor = ResizeObserver,
): () => void {
  const observer = new Observer(() => {
    if (isPinned()) scroller.scrollTop = scroller.scrollHeight;
  });
  observer.observe(content);
  observer.observe(scroller);
  return () => observer.disconnect();
}
