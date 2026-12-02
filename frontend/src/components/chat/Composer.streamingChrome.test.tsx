/**
 * Issue #1254 AC11 (U-13): while streaming, the textarea placeholder is the
 * only "Generating" signal (no second toolbar label), and Stop keeps Send's
 * footprint (the same h-8 / w-8 size tokens) so the toolbar never reflows.
 *
 * Harness: the real Composer with the real chat-mode, LLM-health and settings
 * stores (Composer.queued.test.tsx pattern).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { SettingsResponse } from "@/lib/api";

const { getLlmModeHealthMock } = vi.hoisted(() => ({
  getLlmModeHealthMock: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    getSettings: async () => ({ chat_message_max_chars: 20000 }),
    getLlmModeHealth: getLlmModeHealthMock,
  };
});

vi.mock("@/stores/useChatStore", () => ({
  useChatStore: vi.fn((selector?: (s: unknown) => unknown) => {
    const state = {
      input: "hello world",
      setInput: vi.fn(),
      setInputError: vi.fn(),
      inputError: null,
      activeChatId: null,
    };
    return typeof selector === "function" ? selector(state) : state;
  }),
}));

vi.mock("@/stores/useVaultStore", () => ({
  useVaultStore: Object.assign(
    vi.fn((selector?: (s: unknown) => unknown) => {
      const state = {
        activeVaultId: 1,
        vaults: [{ id: 1, name: "Test Vault", file_count: 1 }],
        getActiveVault: () => ({ id: 1, name: "Test Vault", file_count: 1 }),
      };
      return typeof selector === "function" ? selector(state) : state;
    }),
    { getState: () => ({ activeVaultId: 1 }) }
  ),
}));

vi.mock("react-dropzone", () => ({
  useDropzone: () => ({
    getRootProps: () => ({}),
    getInputProps: () => ({}),
    isDragActive: false,
    open: vi.fn(),
  }),
}));

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

import { Composer } from "./Composer";
import { useChatModeStore } from "@/stores/useChatModeStore";
import { useLlmHealthStore } from "@/stores/useLlmHealthStore";
import { useSettingsStore } from "@/stores/useSettingsStore";

function sizeTokens(element: HTMLElement): string[] {
  return element.className.split(/\s+/).filter((token) => token === "h-8" || token === "w-8");
}

describe("Composer streaming chrome (issue #1254 AC11)", () => {
  beforeEach(() => {
    getLlmModeHealthMock.mockReset();
    getLlmModeHealthMock.mockResolvedValue({ thinking: true, instant: true });
    useChatModeStore.setState({ chatMode: null });
    useLlmHealthStore.setState({
      thinking: true,
      instant: true,
      lastCheckedAt: Date.now(),
      checkFailed: false,
      refreshing: false,
    });
  });

  afterEach(() => {
    useSettingsStore.setState({ settings: null });
  });

  it("one Generating signal and a Stop button with the Send footprint", async () => {
    const { rerender } = render(
      <Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />
    );
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());
    const send = screen.getByRole("button", { name: "Send message" });
    const sendTokens = sizeTokens(send);
    expect(sendTokens.sort()).toEqual(["h-8", "w-8"]);

    rerender(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={true} />);

    // The placeholder is the single text signal...
    expect(screen.getByPlaceholderText("Generating...")).toBeInTheDocument();
    // ...and no rendered text node says "Generating".
    expect(screen.queryByText(/Generating/)).toBeNull();

    const stop = screen.getByRole("button", { name: "Stop generating" });
    expect(sizeTokens(stop).sort()).toEqual(sendTokens.sort());
    expect(stop.textContent?.trim()).toBe("");
  });

  // Review F-006 / L5-10 (PR #1263): the icon-only Stop button names its
  // keyboard equivalent in its tooltip (Design 9).
  it("the Stop button's tooltip reads 'Stop (Esc)'", async () => {
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={true} />);
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());
    const stop = screen.getByRole("button", { name: "Stop generating" });

    act(() => {
      stop.focus();
    });

    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Stop (Esc)");
  });
});

