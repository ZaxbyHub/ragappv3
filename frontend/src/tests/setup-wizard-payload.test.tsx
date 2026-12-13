// Acceptance check for the setup wizard's settings payload.
//
// Trace 1167-1255-settings-ui: AC9 / #1255 AC7.
//
// `ModelEndpointStep.finish()` guards the pair with `if (thinking.base_url ||
// thinking.model)` but then assigns BOTH keys unconditionally, so filling
// only the URL sends `chat_model: ""` (and vice versa; the same shape
// applies to the instant pair) — overwriting a configured value.
//
// RED at base, GREEN after the fix (each key is sent only when it has a
// value).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ModelEndpointStep from "@/components/setup/ModelEndpointStep";

const { mockGetSettings, mockProbeModelEndpoint, mockUpdateSettings } = vi.hoisted(
  () => ({
    mockGetSettings: vi.fn(),
    mockProbeModelEndpoint: vi.fn(),
    mockUpdateSettings: vi.fn(),
  }),
);

vi.mock("@/lib/api", () => ({
  getSettings: mockGetSettings,
  probeModelEndpoint: mockProbeModelEndpoint,
  updateSettings: mockUpdateSettings,
}));

// Radix Select cannot be driven in jsdom; the repo's setup-wizard harness
// pattern stands in with a plain context-backed mock.
vi.mock("@/components/ui/select", async () => {
  const React = await import("react");
  const SelectCtx = React.createContext<(v: string) => void>(() => {});

  function Select({
    onValueChange,
    children,
  }: {
    value?: string;
    onValueChange?: (v: string) => void;
    children?: React.ReactNode;
  }) {
    return React.createElement(
      SelectCtx.Provider,
      { value: onValueChange ?? (() => {}) },
      children,
    );
  }
  function SelectTrigger({
    children,
    ...rest
  }: React.ButtonHTMLAttributes<HTMLButtonElement> & { id?: string }) {
    return React.createElement("button", { type: "button", ...rest }, children);
  }
  function SelectValue() {
    return null;
  }
  function SelectContent({ children }: { children?: React.ReactNode }) {
    return React.createElement("div", null, children);
  }
  function SelectItem({
    value,
    children,
  }: {
    value: string;
    children: React.ReactNode;
  }) {
    const onValueChange = React.useContext(SelectCtx);
    return React.createElement(
      "button",
      { type: "button", onClick: () => onValueChange(value) },
      children,
    );
  }
  return {
    Select,
    SelectTrigger,
    SelectValue,
    SelectContent,
    SelectItem,
    SelectGroup: SelectContent,
    SelectLabel: SelectContent,
    SelectSeparator: () => null,
  };
});

/** The payload the wizard sent, or undefined when it sent none. */
function sentPayload(): Record<string, unknown> | undefined {
  const call = mockUpdateSettings.mock.calls[0];
  return call ? (call[0] as Record<string, unknown>) : undefined;
}

describe("setup wizard payload (AC9)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetSettings.mockResolvedValue({ llm_topology: "split" });
    mockProbeModelEndpoint.mockResolvedValue({ status: "ok", detail: "" });
    mockUpdateSettings.mockResolvedValue({});
  });

  it("omits empty endpoint fields from the payload", async () => {
    const user = userEvent.setup();

    // (a) Only the model name is filled.
    render(<ModelEndpointStep onFinish={vi.fn()} />);
    await user.type(screen.getByLabelText("Model name"), "qwen3:32b");
    await user.click(screen.getByRole("button", { name: "Save and continue" }));
    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    let payload = sentPayload();
    expect(payload?.chat_model).toBe("qwen3:32b");
    expect(payload).not.toHaveProperty("ollama_chat_url");
    cleanup();
    mockUpdateSettings.mockClear();

    // (b) Only the base URL is filled.
    render(<ModelEndpointStep onFinish={vi.fn()} />);
    await user.type(
      screen.getByLabelText("Base URL"),
      "http://localhost:11434",
    );
    await user.click(screen.getByRole("button", { name: "Save and continue" }));
    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    payload = sentPayload();
    expect(payload?.ollama_chat_url).toBe("http://localhost:11434");
    expect(payload).not.toHaveProperty("chat_model");
    cleanup();
    mockUpdateSettings.mockClear();

    // (c) Only the instant model name is filled.
    render(<ModelEndpointStep onFinish={vi.fn()} />);
    await user.type(
      screen.getByLabelText("Instant model name"),
      "minicpm5-2b",
    );
    await user.click(screen.getByRole("button", { name: "Save and continue" }));
    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    payload = sentPayload();
    expect(payload?.instant_chat_model).toBe("minicpm5-2b");
    expect(payload).not.toHaveProperty("instant_chat_url");
    cleanup();
    mockUpdateSettings.mockClear();

    // (d) Only the instant base URL is filled (PC-7: the fourth
    // partial-payload combination — the instant pair has the same
    // unconditional-assignment shape as the thinking pair).
    render(<ModelEndpointStep onFinish={vi.fn()} />);
    await user.type(
      screen.getByLabelText("Instant base URL"),
      "http://localhost:11435",
    );
    await user.click(screen.getByRole("button", { name: "Save and continue" }));
    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    payload = sentPayload();
    expect(payload?.instant_chat_url).toBe("http://localhost:11435");
    expect(payload).not.toHaveProperty("instant_chat_model");
    cleanup();
    mockUpdateSettings.mockClear();

    // (e) Only the thinking API key is filled (r2 TF-001: the key-only arm
    // added by this PR — the guard accepts api_key alone, so the payload
    // must carry exactly the key with no empty endpoint fields).
    render(<ModelEndpointStep onFinish={vi.fn()} />);
    await user.type(screen.getByLabelText("API key (optional)"), "sk-test-1");
    await user.click(screen.getByRole("button", { name: "Save and continue" }));
    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    payload = sentPayload();
    expect(payload).toEqual({ chat_api_key: "sk-test-1" });
    cleanup();
    mockUpdateSettings.mockClear();

    // (f) Only the instant API key is filled (r2 TF-001: the instant
    // key-only arm under split topology).
    render(<ModelEndpointStep onFinish={vi.fn()} />);
    await user.type(
      screen.getByLabelText("Instant API key (optional)"),
      "sk-test-2",
    );
    await user.click(screen.getByRole("button", { name: "Save and continue" }));
    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));

    payload = sentPayload();
    expect(payload).toEqual({ instant_api_key: "sk-test-2" });
    cleanup();
  });
});
