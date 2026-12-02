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

  // Review F-003 / F-006 (PR #1263): one case per marker type and carve-out
  // of the render-only streaming cleanup. Each streaming case asserts the
  // rendered DOM, so removing the strip, a carve-out or the code-span and
  // escape masking fails it.
  const streaming = (content: string) =>
    render(<MarkdownMessage content={content} sources={[]} isStreaming />).container;

  it("strips a dangling `__` opener", () => {
    const container = streaming("Done. Next is __bold");
    expect(container.textContent).not.toContain("__");
    expect(container.textContent).toContain("Next is bold");
  });

  it("strips a dangling single `*` opener", () => {
    const container = streaming("Done. Next is *ital");
    expect(container.textContent).not.toContain("*");
    expect(container.textContent).toContain("Next is ital");
  });

  it("closes a dangling backtick so the trailing text stays inline code", () => {
    const container = streaming("Run `npm install --save");
    const code = container.querySelector("code");
    expect(code?.textContent).toBe("npm install --save");
    expect(container.textContent).not.toContain("`");
  });

  it("an unmatched backtick never turns the intended code text into a live link", () => {
    const container = streaming("see `https://example.com/x");
    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector("code")?.textContent).toBe("https://example.com/x");
  });

  it("removes a lone trailing backtick", () => {
    const container = streaming("Run the command `");
    expect(container.textContent).not.toContain("`");
    expect(container.querySelector("code")).toBeNull();
  });

  it("does not count markers inside a completed inline code span", () => {
    const container = streaming("Use `a*b` and **bo");
    expect(container.querySelector("code")?.textContent).toBe("a*b");
    expect(container.textContent).not.toContain("**");
    expect(container.textContent).toContain("and bo");
  });

  it("does not count an escaped asterisk", () => {
    const container = streaming("Price is 5 \\* 3 and *ital");
    expect(container.textContent).toContain("Price is 5 * 3 and ital");
  });

  it("keeps a leading `* ` list marker (rendered as a list item)", () => {
    const container = streaming("* first item");
    const item = container.querySelector("li");
    expect(item, "the `* ` marker must survive as a list item").not.toBeNull();
    expect(item?.textContent).toContain("first item");
  });

  it("leaves the last line alone inside an open code fence", () => {
    const container = streaming("```js\nconst x = a * b; `y");
    expect(container.textContent).toContain("const x = a * b; `y");
  });

  it("a completed message keeps its literal text (the stored content is never modified)", () => {
    const content = "Use **bo and `x and __y";
    const { container, rerender } = render(
      <MarkdownMessage content={content} sources={[]} isStreaming />
    );
    expect(container.textContent).not.toContain("**");
    rerender(<MarkdownMessage content={content} sources={[]} />);
    expect(container.textContent).toContain("Use **bo and `x and __y");
  });
});
