/**
 * Issue #1254 AC1 (A4-01): the composer's mode toggle follows the SERVER's
 * `default_chat_mode` (the settings store's `settings` slice, filled by
 * PageShell's /settings fetch), never the Settings page's `formData`, which on
 * /chat still holds its hard-coded initial value ("thinking").
 *
 * Harness: the real Composer with the real chat-mode, LLM-health and settings
 * stores (Composer.queued.test.tsx pattern); only the API barrel, chat store,
 * vault store, dropzone and toasts are stubbed.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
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

describe("Composer server default mode (issue #1254 AC1)", () => {
  beforeEach(() => {
    getLlmModeHealthMock.mockReset();
    getLlmModeHealthMock.mockResolvedValue({ thinking: true, instant: true });
    useChatModeStore.setState({ chatMode: null });
    useLlmHealthStore.setState({
      thinking: true,
      instant: true,
      lastCheckedAt: Date.now(),
      refreshing: false,
    });
  });

  afterEach(() => {
    useSettingsStore.setState({ settings: null });
  });

  it("highlights the server default_chat_mode without the Settings form loaded", async () => {
    useSettingsStore.setState({
      settings: { default_chat_mode: "instant" } as SettingsResponse,
    });
    // Precondition: the Settings form was never initialised on this page, so
    // it still carries its hard-coded initial value.
    expect(useSettingsStore.getState().formData.default_chat_mode).toBe("thinking");

    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);

    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());
    const instant = screen.getByRole("radio", { name: "Instant" });
    const thinking = screen.getByRole("radio", { name: "Thinking" });
    expect(instant).toHaveAttribute("aria-checked", "true");
    expect(thinking).toHaveAttribute("aria-checked", "false");
  });
});
