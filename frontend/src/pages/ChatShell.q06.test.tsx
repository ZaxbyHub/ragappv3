import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryRouter, MemoryRouter, Route, RouterProvider, Routes } from "react-router-dom";
import ChatShell from "./ChatShell";
import type { Source } from "@/lib/api";
import { useChatShellStore } from "@/stores/useChatShellStore";
import { useChatStore } from "@/stores/useChatStore";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    getSettings: async () => ({ chat_message_max_chars: 20000 }),
    getChatSession: async () => ({ messages: [] }),
  };
});

const sourceOne: Source = {
  id: "src-1",
  filename: "first-source.pdf",
  section: "First section",
  snippet: "First source excerpt",
};

const sourceTwo: Source = {
  id: "src-2",
  filename: "second-source.pdf",
  section: "Second section",
  snippet: "Second source excerpt",
};

function setViewport(width: number): void {
  vi.stubGlobal("innerWidth", width);
  vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
    matches: query.includes("min-width") && width >= Number(query.match(/\d+/)?.[0] ?? 0),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("ChatShell wide evidence auto-preview (#808 AC19-20)", () => {
  beforeEach(() => {
    setViewport(2560);
    useChatShellStore.setState({
      rightPaneOpen: true,
      rightPaneWidth: 768,
      rightPaneUserPreference: null,
      selectedEvidenceSource: null,
      selectedEvidenceMessageId: null,
      activeRightTab: "evidence",
    });
    useChatStore.getState().setMessages([
      {
        id: "assistant-1",
        role: "assistant",
        turnId: "turn-1",
        content: "Answer with two sources.",
        sources: [sourceOne, sourceTwo],
      },
    ]);
    useChatStore.setState({ activeChatId: "123", isStreaming: true, streamingMessageId: "assistant-1" });
  });

  it("selects the first source and opens its Preview when streaming ends", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatShell />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    );

    act(() => {
      useChatStore.getState().updateMessage("assistant-1", { status: "complete" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });

    await waitFor(() => {
      expect(useChatShellStore.getState().selectedEvidenceSource?.id).toBe("src-1");
      expect(useChatShellStore.getState().activeRightTab).toBe("preview");
      expect(useChatShellStore.getState().rightPaneOpen).toBe(true);
    });
  });

  it("observes a complete stream within one React batch", () => {
    useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatStore.setState({ isStreaming: true, streamingMessageId: "assistant-1" });
      useChatStore.getState().updateMessage("assistant-1", { status: "complete" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().selectedEvidenceSource?.id).toBe("src-1");
    expect(useChatShellStore.getState().activeRightTab).toBe("preview");
  });

  it("retains the first send when navigation binds its new session", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const router = createMemoryRouter(
      [{ path: "/chat/:sessionId?", element: <ChatShell /> }],
      { initialEntries: ["/chat"] },
    );
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    act(() => {
      useChatStore.setState({ activeChatId: "123" });
      useChatStore.getState().setMessages([{
        id: "assistant-1", role: "assistant", turnId: "turn-1",
        content: "Answer", sources: [sourceOne],
      }]);
      useChatStore.setState({ isStreaming: true, streamingMessageId: "assistant-1" });
    });
    await act(async () => { await router.navigate("/chat/123"); });
    act(() => {
      useChatStore.getState().updateMessage("assistant-1", { status: "complete" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().selectedEvidenceSource?.id).toBe("src-1");
    expect(useChatShellStore.getState().activeRightTab).toBe("preview");
  });

  it("preserves a source explicitly selected during streaming", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatShellStore.getState().setSelectedEvidenceSource(sourceTwo);
      useChatStore.getState().updateMessage("assistant-1", { status: "complete" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().selectedEvidenceSource?.id).toBe("src-2");
  });

  it("preserves a tab selected during streaming", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatShellStore.getState().setActiveRightTab("wiki");
      useChatStore.getState().updateMessage("assistant-1", { status: "complete" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().activeRightTab).toBe("wiki");
    expect(useChatShellStore.getState().selectedEvidenceSource).toBeNull();
  });

  it("preserves a streaming selection when the same turn is rekeyed", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatShellStore.getState().setSelectedEvidenceSource(sourceTwo);
      useChatStore.getState().setMessages([{
        id: "rekeyed-1", role: "assistant", turnId: "turn-1",
        content: "Streaming answer", sources: [sourceOne],
      }]);
      useChatStore.setState({ streamingMessageId: "rekeyed-1" });
    });
    act(() => {
      useChatStore.getState().updateMessage("rekeyed-1", { status: "complete" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().selectedEvidenceSource?.id).toBe("src-2");
  });

  it("does not select evidence from a cancelled or replaced session", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatStore.setState({ activeChatId: "different-session", isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().selectedEvidenceSource).toBeNull();
  });

  it("does not select evidence after an interrupted stream", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatStore.getState().updateMessage("assistant-1", { status: "interrupted" });
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    expect(useChatShellStore.getState().selectedEvidenceSource).toBeNull();
  });

  it("finds the completed turn after its temporary message id is replaced", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      useChatStore.getState().setMessages([{ id: "user-1", role: "user", turnId: "turn-1", content: "Question" }, {
        id: "saved-1", role: "assistant", turnId: "turn-1", status: "complete",
        content: "Saved answer", sources: [sourceOne],
      }]);
      useChatStore.setState({ isStreaming: false, streamingMessageId: null });
    });
    await waitFor(() => {
      expect(useChatShellStore.getState().selectedEvidenceMessageId).toBe("saved-1");
    });
  });

  it("clamps an open wide pane when the viewport narrows", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      setViewport(1024);
      window.dispatchEvent(new Event("resize"));
    });
    expect(useChatShellStore.getState().rightPaneWidth).toBeLessThanOrEqual(600);
  });

  it("applies the responsive default on a live transition to a wide viewport", () => {
    setViewport(1024);
    useChatShellStore.setState({ rightPaneOpen: false, rightPaneWidth: 400, rightPaneUserPreference: null });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { getByRole } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      setViewport(2560);
      window.dispatchEvent(new Event("resize"));
    });
    expect(useChatShellStore.getState().rightPaneOpen).toBe(true);
    expect(useChatShellStore.getState().rightPaneWidth).toBe(768);
    expect(getByRole("separator", { name: "Resize details panel" }).getAttribute("aria-valuemax")).toBe("1200");
  });

  it("keeps an explicit close when the viewport becomes wide", () => {
    setViewport(1024);
    useChatShellStore.setState({ rightPaneOpen: false, rightPaneUserPreference: false });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    act(() => {
      setViewport(2560);
      window.dispatchEvent(new Event("resize"));
    });
    expect(useChatShellStore.getState().rightPaneOpen).toBe(false);
  });

  it("updates the accessible resize limit with an explicitly open narrow pane", () => {
    setViewport(1024);
    useChatShellStore.setState({ rightPaneOpen: true, rightPaneWidth: 400, rightPaneUserPreference: true });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { getByRole } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={["/chat/123"]}>
          <Routes><Route path="/chat/:sessionId" element={<ChatShell />} /></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(getByRole("separator", { name: "Resize details panel" }).getAttribute("aria-valuemax")).toBe("600");
    act(() => {
      setViewport(2560);
      window.dispatchEvent(new Event("resize"));
    });
    expect(getByRole("separator", { name: "Resize details panel" }).getAttribute("aria-valuemax")).toBe("1200");
    expect(useChatShellStore.getState().rightPaneWidth).toBe(400);
  });
});
