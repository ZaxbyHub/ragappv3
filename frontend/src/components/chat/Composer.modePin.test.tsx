/**
 * Issue #1254 AC3 (A4-10): a mode click pinned forever because both radios
 * wrote a pin and `clearChatMode` had no production caller. Clicking the
 * SERVER default mode now releases the pin (chatMode -> null); clicking the
 * other mode still pins it.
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

describe("Composer mode pin release (issue #1254 AC3)", () => {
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
    useSettingsStore.setState({
      settings: { default_chat_mode: "thinking" } as SettingsResponse,
    });
  });

  afterEach(() => {
    useSettingsStore.setState({ settings: null });
    useChatModeStore.setState({ chatMode: null });
  });

  it("clicking the server-default mode clears the pinned mode", async () => {
    useChatModeStore.setState({ chatMode: "instant" });
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());

    const instant = screen.getByRole("radio", { name: "Instant" });
    const thinking = screen.getByRole("radio", { name: "Thinking" });
    expect(instant).toHaveAttribute("aria-checked", "true");
    // The pinned, non-default mode says how to release the pin.
    expect(instant.getAttribute("title")).toMatch(
      / \(pinned - click Thinking to follow the server default\)$/
    );

    act(() => {
      fireEvent.click(thinking);
    });

    expect(useChatModeStore.getState().chatMode).toBeNull();
    expect(thinking).toHaveAttribute("aria-checked", "true");

    // The non-default mode still pins.
    act(() => {
      fireEvent.click(screen.getByRole("radio", { name: "Instant" }));
    });
    expect(useChatModeStore.getState().chatMode).toBe("instant");
  });

  it("a click before the server default loads pins the mode instead of releasing it", async () => {
    useSettingsStore.setState({ settings: null });
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());

    act(() => {
      fireEvent.click(screen.getByRole("radio", { name: "Thinking" }));
    });

    // The assumed "thinking" fallback must not count as the server default.
    expect(useChatModeStore.getState().chatMode).toBe("thinking");
  });

  // Review F-006 / L5-12 (PR #1263): with an "instant" server default the
  // release goes the other way, and the released titles carry no suffix.
  it("releases the pin when the server default is instant, and the titles drop the suffix", async () => {
    useSettingsStore.setState({
      settings: { default_chat_mode: "instant" } as SettingsResponse,
    });
    useChatModeStore.setState({ chatMode: "thinking" });
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());

    const instant = screen.getByRole("radio", { name: "Instant" });
    const thinking = screen.getByRole("radio", { name: "Thinking" });
    expect(thinking).toHaveAttribute("aria-checked", "true");
    expect(thinking).toHaveAttribute(
      "title",
      "Thinking — full-quality model (pinned - click Instant to follow the server default)"
    );

    act(() => {
      fireEvent.click(instant);
    });

    expect(useChatModeStore.getState().chatMode).toBeNull();
    expect(instant).toHaveAttribute("aria-checked", "true");
    expect(instant).toHaveAttribute("title", "Instant — fast, lightweight model");
    expect(thinking).toHaveAttribute("title", "Thinking — full-quality model");
  });

  // Review F-005 (PR #1263): before settings load a click always pins, so
  // the pinned title must not promise that clicking the other mode releases.
  it("before the server default loads, a pinned title promises no release", async () => {
    useSettingsStore.setState({ settings: null });
    useChatModeStore.setState({ chatMode: "instant" });
    render(<Composer onSend={vi.fn()} onStop={vi.fn()} isStreaming={false} />);
    await waitFor(() => expect(getLlmModeHealthMock).toHaveBeenCalled());

    const instant = screen.getByRole("radio", { name: "Instant" });
    expect(instant).toHaveAttribute("title", "Instant — fast, lightweight model (pinned)");
    expect(instant.getAttribute("title")).not.toMatch(/follow the server default/);

    // Once settings load, the release hint appears.
    act(() => {
      useSettingsStore.setState({
        settings: { default_chat_mode: "thinking" } as SettingsResponse,
      });
    });
    expect(instant.getAttribute("title")).toMatch(
      / \(pinned - click Thinking to follow the server default\)$/
    );
  });
});

