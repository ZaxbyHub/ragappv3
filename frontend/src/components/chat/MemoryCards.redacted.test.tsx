// frontend/src/components/chat/MemoryCards.redacted.test.tsx
// PR #1300: a personal memory the viewer did not author arrives redacted
// ({ redacted: true, content: "" }, id + label kept). The card and the inline
// [M#] chip show a "Personal memory (hidden)" placeholder, and labels stay
// mapped to their own entries (no positional fallback to a neighbour).
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryCards } from "./MemoryCards";
import { MarkdownMessage } from "./MarkdownMessage";
import type { UsedMemory } from "@/lib/api";

const MEMORIES: UsedMemory[] = [
  { id: "7", memory_label: "M1", content: "", scope: "personal", redacted: true },
  { id: "8", memory_label: "M2", content: "Maria Lopez is the BRAVO Deputy." },
];

describe("redacted personal memories (PR #1300)", () => {
  it("MemoryCards renders the hidden placeholder for a redacted entry", () => {
    render(<MemoryCards memories={MEMORIES} />);
    const redacted = screen.getByRole("article", { name: "Memory M1" });
    expect(redacted).toHaveTextContent("Personal memory (hidden)");
    expect(screen.getByRole("article", { name: "Memory M2" })).toHaveTextContent(
      "Maria Lopez is the BRAVO Deputy.",
    );
  });

  it("inline [M#] chips keep their own label mapping", () => {
    render(
      <MarkdownMessage
        content="Secret fact [M1]. Shared fact [M2]."
        memories={MEMORIES}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Memory M1: Personal memory (hidden)" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Memory M2: Maria Lopez is the BRAVO Deputy." }),
    ).toBeInTheDocument();
  });
});
