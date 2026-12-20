import { describe, expect, it } from "vitest";
import { followBottom } from "./followBottom";

class FakeObserver {
  static last: FakeObserver;
  observed: unknown[] = [];
  disconnected = false;
  constructor(readonly callback: () => void) {
    FakeObserver.last = this;
  }
  observe(target: unknown) {
    this.observed.push(target);
  }
  disconnect() {
    this.disconnected = true;
  }
}

function setup(pinned: boolean) {
  const scroller = { scrollTop: 200, scrollHeight: 1000 } as unknown as HTMLElement;
  const content = {} as HTMLElement;
  const stop = followBottom(scroller, content, () => pinned, FakeObserver);
  return { scroller, content, stop, observer: FakeObserver.last };
}

describe("followBottom", () => {
  it("observes the content and the scroll viewport, so a growing composer is seen too", () => {
    const { scroller, content, observer } = setup(true);
    expect(observer.observed).toEqual([content, scroller]);
  });

  it("moves a pinned view to the bottom on any resize", () => {
    const { scroller, observer } = setup(true);
    observer.callback();
    expect(scroller.scrollTop).toBe(1000);
  });

  it("never moves a view the user scrolled away from", () => {
    const { scroller, observer } = setup(false);
    observer.callback();
    expect(scroller.scrollTop).toBe(200);
  });

  it("disconnects on cleanup", () => {
    const { stop, observer } = setup(true);
    stop();
    expect(observer.disconnected).toBe(true);
  });
});
