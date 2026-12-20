import { describe, expect, it } from "vitest";
import { assistantBaseUrl, assistantMockEnabled } from "./assistant";

describe("assistant environment", () => {
  it("lets VITE_ASSISTANT_MOCK=false override VITE_MOCK=true", () => {
    expect(assistantMockEnabled({ VITE_MOCK: "true", VITE_ASSISTANT_MOCK: "false" })).toBe(false);
  });

  it("lets VITE_ASSISTANT_MOCK=true override VITE_MOCK=false", () => {
    expect(assistantMockEnabled({ VITE_MOCK: "false", VITE_ASSISTANT_MOCK: "true" })).toBe(true);
  });

  it.each([undefined, ""])("falls back to VITE_MOCK when VITE_ASSISTANT_MOCK is %j", (value) => {
    expect(assistantMockEnabled({ VITE_MOCK: "true", VITE_ASSISTANT_MOCK: value })).toBe(true);
    expect(assistantMockEnabled({ VITE_MOCK: "false", VITE_ASSISTANT_MOCK: value })).toBe(false);
  });

  it("uses VITE_ASSISTANT_BASE_URL when set, otherwise the app's base URL", () => {
    expect(assistantBaseUrl({ VITE_ASSISTANT_BASE_URL: "http://localhost:8100" }, "http://localhost:8000")).toBe(
      "http://localhost:8100",
    );
    expect(assistantBaseUrl({}, "http://localhost:8000")).toBe("http://localhost:8000");
    expect(assistantBaseUrl({ VITE_ASSISTANT_BASE_URL: "" }, "http://localhost:8000")).toBe("http://localhost:8000");
  });
});
