// Issue #1343: an assistant turn carrying a clarification marker shows a
// short notice listing the candidate names so the user can answer, and is
// not labelled as an ungrounded answer. Harness mirrors
// AssistantMessage.currency-warning.test.tsx.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { AssistantMessage } from "./AssistantMessage";
import { useChatShellStore } from "@/stores/useChatShellStore";
import type { Message } from "@/stores/useChatStore";

vi.mock("@/stores/useChatShellStore", () => ({
  useChatShellStore: vi.fn(),
}));

const createMessage = (overrides: Partial<Message> = {}): Message => ({
  id: "msg-clarify-1",
  role: "assistant",
  content: "Which person do you mean?",
  ...overrides,
});

beforeEach(() => {
  vi.clearAllMocks();
  (useChatShellStore as unknown as vi.Mock).mockReturnValue({
    openRightPane: vi.fn(),
    setSelectedEvidenceSource: vi.fn(),
    setSelectedEvidenceMessageId: vi.fn(),
    setEvidenceReturnFocusId: vi.fn(),
    setActiveRightTab: vi.fn(),
  });
});

describe("AssistantMessage clarification notice (issue #1343)", () => {
  it("lists each candidate name in the notice", () => {
    render(
      <AssistantMessage
        message={createMessage({
          clarification: {
            candidates: ["Alex Rowan", "Alex Moreno"],
            pending_question: "When did he approve the expense?",
            pending_question_hash: "abc123",
          },
        })}
      />
    );

    const notice = screen.getByRole("note", { name: "Clarification needed" });
    const items = within(notice).getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual(["Alex Rowan", "Alex Moreno"]);
    expect(screen.queryByTestId("answer-not-grounded")).not.toBeInTheDocument();
  });

  it("renders no notice without a marker", () => {
    render(<AssistantMessage message={createMessage()} />);

    expect(screen.queryByTestId("clarification-notice")).not.toBeInTheDocument();
    expect(screen.getByTestId("answer-not-grounded")).toBeInTheDocument();
  });
});
