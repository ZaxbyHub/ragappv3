/**
 * Issue #1254 AC4/AC5 (A4-11): before the first LLM health probe completes
 * (`lastCheckedAt === null`) the availability is UNKNOWN, not down, so the
 * mode radios stay usable; a FAILED probe keeps the fail-closed disable but
 * says the check failed instead of blaming a backend.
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

describe("Composer health-unknown mode radios (issue #1254 AC4/AC5)", () => {
  beforeEach(() => {
    getLlmModeHealthMock.mockReset();
    useChatModeStore.setState({ chatMode: null });
    useSettingsStore.setState({ settings: null });
    // Fresh store: no probe has ever completed.
    useLlmHealthStore.setState({
      thinking: false,
      instant: false,
      lastCheckedAt: null,
      checkFailed: false,
      refreshing: false,
    });
  });

  it("mode buttons stay enabled before the first health check resolves", async () => {
    // The first probe never settles during the test.
    getLlmModeHealthMock.mockReturnValue(new Promise(() => {}));
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());

    expect(useLlmHealthStore.getState().lastCheckedAt).toBeNull();
    const instant = screen.getByRole("radio", { name: "Instant" });
    const thinking = screen.getByRole("radio", { name: "Thinking" });
    expect(instant).not.toHaveAttribute("disabled");
    expect(thinking).not.toHaveAttribute("disabled");
    // No fallback on an unknown state: the default (Thinking) stays selected.
    expect(thinking).toHaveAttribute("aria-checked", "true");
  });

  it("a failed health check says so instead of blaming a backend", async () => {
    getLlmModeHealthMock.mockRejectedValue(new Error("network down"));
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);

    await waitFor(() =>
      expect(useLlmHealthStore.getState().lastCheckedAt).not.toBeNull()
    );
    expect(useLlmHealthStore.getState().checkFailed).toBe(true);

    const instant = screen.getByRole("radio", { name: "Instant" });
    const thinking = screen.getByRole("radio", { name: "Thinking" });
    await waitFor(() => expect(instant).toHaveAttribute("disabled"));
    expect(thinking).toHaveAttribute("disabled");
    expect(instant).toHaveAttribute(
      "title",
      "Mode availability unknown (health check failed)"
    );
    expect(thinking).toHaveAttribute(
      "title",
      "Mode availability unknown (health check failed)"
    );
  });

  // Review F-006 / L5-02 (PR #1263): a successful probe after a failed one
  // resets checkFailed, so the radios re-enable and lose the failure title.
  it("a successful probe after a failed one restores the normal titles", async () => {
    getLlmModeHealthMock.mockRejectedValueOnce(new Error("network down"));
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);
    const instant = screen.getByRole("radio", { name: "Instant" });
    const thinking = screen.getByRole("radio", { name: "Thinking" });
    await waitFor(() =>
      expect(instant).toHaveAttribute("title", "Mode availability unknown (health check failed)")
    );

    getLlmModeHealthMock.mockResolvedValue({ thinking: true, instant: true });
    await act(async () => {
      await useLlmHealthStore.getState().refresh();
    });

    expect(useLlmHealthStore.getState().checkFailed).toBe(false);
    expect(instant).not.toHaveAttribute("disabled");
    expect(thinking).not.toHaveAttribute("disabled");
    expect(instant).toHaveAttribute("title", "Instant — fast, lightweight model");
    expect(thinking).toHaveAttribute("title", "Thinking — full-quality model");
  });
});

