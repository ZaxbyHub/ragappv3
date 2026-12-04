// frontend/src/tests/markdown_component_identity_stability.test.tsx
/**
 * Issue #1223 (follow-up from PR #1214): MarkdownMessage passed an inline
 * `components` object to react-markdown, so every render gave the
 * span/code/pre renderer functions fresh identities. react-markdown (v10,
 * hast-util-to-jsx-runtime) uses each component function as the React
 * ELEMENT TYPE, so every MarkdownMessage re-render — including every
 * streamed content frame — unmounted and remounted the pre/code subtrees:
 * MermaidDiagram re-ran its dynamic import + mermaid.render and flashed the
 * "Rendering diagram…" loading state, and CodeBlock local state (the
 * CopyButton copied feedback) reset.
 *
 * These tests pin the stable-identity contract: the component overrides
 * keep their identities across MarkdownMessage re-renders (streamed content
 * growth, fresh `citedSources` array identities as AssistantMessage produces
 * per frame), so the mermaid / code / citation-chip subtrees update IN PLACE
 * and their DOM nodes and local state survive.
 *
 * Discrimination note: the React Compiler is enabled for this frontend, and
 * on the pre-fix tree it memoized the inline `pre` override on `canvas`
 * alone, so a re-render that keeps `canvas` stable never remounted a code
 * block or diagram there. Every pre-subtree test below therefore re-renders
 * with a FRESH `canvas` object (`makeCanvas()`), which is what made the
 * pre-fix `pre` override change identity; without it those tests pass on
 * the pre-fix tree and guard nothing.
 *
 * The "changed inputs" block pins the other side of the context design: a
 * changed per-message input (sources, callbacks, canvas, isStreaming) must
 * reach the in-place consumers, i.e. the context value is never stale.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import React from "react";
import type { Source } from "@/lib/api";

// =============================================================================
// MOCK mermaid — intercepts the dynamic import so diagram rendering is
// deterministic and the number of real draw attempts is observable via
// mockMermaid.render call count.
// =============================================================================

interface MermaidRenderResult {
  svg: string;
}

const mockMermaid = {
  initialize: vi.fn(),
  render: vi.fn<[string, string], Promise<MermaidRenderResult>>(),
};

vi.mock("mermaid", () => ({
  default: mockMermaid,
}));

// Plain-text highlighter mock — keeps CodeBlock deterministic in jsdom (the
// real shiki stack never loads here).
vi.mock("@/lib/highlighter", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/highlighter")>();
  return {
    ...actual,
    loadHighlighter: vi.fn(
      async () => async (code: string) => actual.renderPlainCodeHtml(code)
    ),
  };
});

const clipboardWriteText = vi.fn().mockResolvedValue(undefined);
Object.defineProperty(navigator, "clipboard", {
  configurable: true,
  value: { writeText: clipboardWriteText },
});

const SOURCES: Source[] = [
  { id: "s1", filename: "a.pdf", source_label: "S1" },
];

// A fresh canvas object per call — the identity change that remounted the
// pre-fix `pre` subtree (see the discrimination note above).
const makeCanvas = (onOpen: (code: string, language: string) => void = () => {}) => ({
  sessionId: "session-1",
  messageId: "msg-1",
  onOpen,
});

beforeEach(() => {
  vi.clearAllMocks();
  clipboardWriteText.mockClear();
  mockMermaid.initialize.mockResolvedValue(undefined);
  mockMermaid.render.mockResolvedValue({
    svg: '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>',
  });
});

// =============================================================================
// TESTS — issue #1223: stable component identities across re-renders
// =============================================================================

describe("issue #1223: react-markdown component identities stay stable across MarkdownMessage re-renders", () => {
  // Explicit budget: this is the first test in the file, so it pays the cold
  // MarkdownMessage + mocked-mermaid dynamic imports; the 5s default is tight
  // on a loaded host.
  it("mermaid block keeps one mount across a streamed content re-render", { timeout: 30_000 }, async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const mermaidBlock = "```mermaid\ngraph TD\n  A[Start] --> B[End]\n```";

    const { rerender } = render(
      <MarkdownMessage
        content={mermaidBlock}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        canvas={makeCanvas()}
      />
    );

    // First mount: exactly one draw attempt.
    const firstDiagram = await screen.findByTestId("mermaid-diagram");
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);
    expect(mockMermaid.initialize).toHaveBeenCalledTimes(1);

    // Streaming frame: prose appended AFTER the unchanged fenced block, with
    // a fresh canvas object (AssistantMessage builds it inline).
    rerender(
      <MarkdownMessage
        content={mermaidBlock + "\n\nWhile streaming, more prose arrives."}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        canvas={makeCanvas()}
      />
    );

    // In-place update: the SAME DOM node (no unmount), and the dynamic
    // import + mermaid.render chain did not re-run (no loading-state flash).
    const diagramAfter = await screen.findByTestId("mermaid-diagram");
    expect(diagramAfter).toBe(firstDiagram);
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);
    expect(mockMermaid.initialize).toHaveBeenCalledTimes(1);
  });

  it("mermaid block keeps one mount when citedSources arrives with a fresh array identity", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const mermaidBlock = "```mermaid\ngraph LR\n  A --> B\n```";

    // AssistantMessage re-derives citedSources per streamed frame, so the
    // prop identity changes even when the contents do not.
    const { rerender } = render(
      <MarkdownMessage
        content={mermaidBlock}
        sources={SOURCES}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        citedSources={[SOURCES[0]]}
        canvas={makeCanvas()}
      />
    );

    const firstDiagram = await screen.findByTestId("mermaid-diagram");
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);

    rerender(
      <MarkdownMessage
        content={mermaidBlock + "\n\nPer [S1], more streamed prose."}
        sources={SOURCES}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        citedSources={[SOURCES[0]]}
        canvas={makeCanvas()}
      />
    );

    const diagramAfter = await screen.findByTestId("mermaid-diagram");
    expect(diagramAfter).toBe(firstDiagram);
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);
  });

  it("citation chip keeps one mount when citedSources identity changes mid-stream", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");

    const { rerender } = render(
      <MarkdownMessage
        content="Per [S1], revenue grew."
        sources={SOURCES}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        citedSources={[SOURCES[0]]}
        messageId="msg-1"
      />
    );

    const firstChip = await waitFor(() => {
      const chip = document.body.querySelector('[data-citation-chip-message="msg-1"]');
      expect(chip).not.toBeNull();
      return chip as HTMLElement;
    });

    rerender(
      <MarkdownMessage
        content="Per [S1], revenue grew. And kept growing."
        sources={SOURCES}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        // Fresh array identity, same contents — the streaming shape.
        citedSources={[SOURCES[0]]}
        messageId="msg-1"
      />
    );

    const chipAfter = document.body.querySelector('[data-citation-chip-message="msg-1"]');
    expect(chipAfter).toBe(firstChip);
    // The chip still renders its citation label.
    expect(chipAfter).toHaveTextContent("S1");
  });

  it("code block keeps local state (copy feedback) across a streamed content re-render", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const codeBlock = "```ts\nconst answer = 42;\n```";

    const { rerender } = render(
      <MarkdownMessage
        content={codeBlock}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        canvas={makeCanvas()}
      />
    );

    const copyButton = await screen.findByRole("button", {
      name: "Copy code to clipboard",
    });
    await userEvent.setup().click(copyButton);
    await waitFor(() => {
      expect(copyButton).toHaveAttribute("aria-label", "Copied to clipboard");
    });

    // Streaming frame: prose appended after the unchanged fenced block, with
    // a fresh canvas object.
    rerender(
      <MarkdownMessage
        content={codeBlock + "\n\nStreaming continues."}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
        canvas={makeCanvas()}
      />
    );

    // CopyButton's copied state must survive — a remount would reset the
    // feedback to "Copy code to clipboard" until the 3s timeout.
    const buttonAfter = screen.getByRole("button", {
      name: "Copied to clipboard",
    });
    expect(buttonAfter).toBeInTheDocument();
    expect(document.body).toHaveTextContent("const answer = 42");
  });

  it("mermaid block keeps one mount when the canvas prop identity changes", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const mermaidBlock = "```mermaid\ngraph TD\n  A[Start] --> B[End]\n```";

    // The canvas prop is an inline object in AssistantMessage; its identity
    // legitimately changes (e.g. the canvas capability appears mid-stream
    // once session/message ids resolve). The renderer identities must not
    // depend on ANY per-message input's identity.
    const { rerender } = render(
      <MarkdownMessage content={mermaidBlock} canvas={makeCanvas()} />
    );

    const firstDiagram = await screen.findByTestId("mermaid-diagram");
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);

    rerender(
      <MarkdownMessage
        content={mermaidBlock + "\n\nStreaming continues."}
        canvas={makeCanvas()}
      />
    );

    const diagramAfter = await screen.findByTestId("mermaid-diagram");
    expect(diagramAfter).toBe(firstDiagram);
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);
  });
});

// =============================================================================
// TESTS — changed per-message inputs reach the in-place consumers (stale-
// closure guard for MarkdownRendererContext): the renderers never remount, so
// a stale context value would leave them rendering / calling OLD inputs.
// =============================================================================

describe("issue #1223: changed MarkdownMessage inputs reach the stable renderers", () => {
  it("a source arriving with a new onCitationClick renders the chip and calls the NEW callback", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const oldOnCitationClick = vi.fn();
    const newOnCitationClick = vi.fn();

    const { rerender } = render(
      <MarkdownMessage
        content="Per [S1], revenue grew."
        sources={[]}
        onCitationClick={oldOnCitationClick}
      />
    );

    // No source yet (completed-message fallback): literal bracket text.
    expect(screen.queryByRole("button", { name: "Source S1: a.pdf" })).toBeNull();
    expect(document.body).toHaveTextContent("[S1]");

    rerender(
      <MarkdownMessage
        content="Per [S1], revenue grew."
        sources={SOURCES}
        onCitationClick={newOnCitationClick}
      />
    );

    const chip = await screen.findByRole("button", { name: "Source S1: a.pdf" });
    expect(document.body).not.toHaveTextContent("[S1]");
    fireEvent.click(chip);
    expect(newOnCitationClick).toHaveBeenCalledTimes(1);
    expect(newOnCitationClick).toHaveBeenCalledWith(SOURCES[0]);
    expect(oldOnCitationClick).not.toHaveBeenCalled();
  });

  it("canvas appearing (and then changing) renders Open in canvas and calls the CURRENT onOpen", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const codeBlock = "```ts\nconst answer = 42;\n```";
    const firstOnOpen = vi.fn();
    const secondOnOpen = vi.fn();

    const { rerender } = render(<MarkdownMessage content={codeBlock} />);

    await screen.findByRole("button", { name: "Copy code to clipboard" });
    expect(screen.queryByTestId("codeblock-open-in-canvas")).toBeNull();

    // Canvas capability appears mid-stream.
    rerender(<MarkdownMessage content={codeBlock} canvas={makeCanvas(firstOnOpen)} />);

    fireEvent.click(await screen.findByTestId("codeblock-open-in-canvas"));
    expect(firstOnOpen).toHaveBeenCalledTimes(1);
    // Canvas receives the raw fenced text (trailing newline kept) and language.
    expect(firstOnOpen).toHaveBeenCalledWith("const answer = 42;\n", "ts");

    // A new canvas object with a different handler replaces it.
    rerender(<MarkdownMessage content={codeBlock} canvas={makeCanvas(secondOnOpen)} />);

    fireEvent.click(screen.getByTestId("codeblock-open-in-canvas"));
    expect(secondOnOpen).toHaveBeenCalledTimes(1);
    expect(secondOnOpen).toHaveBeenCalledWith("const answer = 42;\n", "ts");
    expect(firstOnOpen).toHaveBeenCalledTimes(1);
  });

  it("isStreaming true -> false turns the pending citation chip into the [S1] fallback", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");

    const { container, rerender } = render(
      <MarkdownMessage content="Per [S1], revenue grew." sources={[]} isStreaming />
    );

    const pending = container.querySelector('[data-citation-pending="S1"]');
    expect(pending).not.toBeNull();
    expect(pending).toHaveAttribute("aria-label", "Citation S1 (loading)");
    expect(container).not.toHaveTextContent("[S1]");

    // Stream completes with the source still unresolved.
    rerender(
      <MarkdownMessage content="Per [S1], revenue grew." sources={[]} isStreaming={false} />
    );

    expect(container.querySelector("[data-citation-pending]")).toBeNull();
    expect(container).toHaveTextContent("Per [S1], revenue grew.");
  });
});
