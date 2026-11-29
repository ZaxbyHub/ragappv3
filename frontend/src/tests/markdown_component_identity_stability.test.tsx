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
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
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
  it("mermaid block keeps one mount across a streamed content re-render", async () => {
    const { MarkdownMessage } = await import("@/components/chat/MarkdownMessage");
    const mermaidBlock = "```mermaid\ngraph TD\n  A[Start] --> B[End]\n```";

    const { rerender } = render(
      <MarkdownMessage
        content={mermaidBlock}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
      />
    );

    // First mount: exactly one draw attempt.
    const firstDiagram = await screen.findByTestId("mermaid-diagram");
    expect(mockMermaid.render).toHaveBeenCalledTimes(1);
    expect(mockMermaid.initialize).toHaveBeenCalledTimes(1);

    // Streaming frame: prose appended AFTER the unchanged fenced block.
    rerender(
      <MarkdownMessage
        content={mermaidBlock + "\n\nWhile streaming, more prose arrives."}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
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
      />
    );

    const copyButton = await screen.findByRole("button", {
      name: "Copy code to clipboard",
    });
    await userEvent.setup().click(copyButton);
    await waitFor(() => {
      expect(copyButton).toHaveAttribute("aria-label", "Copied to clipboard");
    });

    // Streaming frame: prose appended after the unchanged fenced block.
    rerender(
      <MarkdownMessage
        content={codeBlock + "\n\nStreaming continues."}
        sources={[]}
        memories={[]}
        wikiRefs={[]}
        kmsRefs={[]}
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
    const makeCanvas = () => ({
      sessionId: "session-1",
      messageId: "msg-1",
      onOpen: () => {},
    });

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
