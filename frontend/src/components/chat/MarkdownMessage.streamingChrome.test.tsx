/**
 * Issue #1254 (U-14): while an assistant message is streaming, an unresolved
 * document citation renders as a non-interactive pending chip instead of the
 * raw "[S1]" fallback, and a dangling emphasis opener on the last (still
 * arriving) line is not rendered literally. Render-only: the completed
 * message keeps the existing "[S1]" fallback.
 */
import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { MarkdownMessage } from "./MarkdownMessage";

const PARTIAL = "The interval is 500 hours [S1]. 2. **High-amb";

describe("MarkdownMessage streaming chrome (issue #1254)", () => {
  it("streaming render hides raw citation brackets and a dangling emphasis marker", () => {
    const { container } = render(
      <MarkdownMessage content={PARTIAL} sources={[]} isStreaming />
    );
    const text = container.textContent ?? "";
    expect(text).not.toContain("[S1]");
    expect(text).not.toContain("**");
    const pending = container.querySelectorAll('[data-citation-pending="S1"]');
    expect(pending).toHaveLength(1);
    expect(pending[0]).toHaveAttribute("aria-label", "Citation S1 (loading)");
    expect(pending[0].textContent).toBe("S1");
    // The partial words themselves still render.
    expect(text).toContain("High-amb");
  });

  it("a completed message keeps the bracket fallback for an unresolved label", () => {
    const { container } = render(
      <MarkdownMessage content="The interval is 500 hours [S1]." sources={[]} />
    );
    expect(container.textContent).toContain("[S1]");
    expect(container.querySelector("[data-citation-pending]")).toBeNull();
  });
});
