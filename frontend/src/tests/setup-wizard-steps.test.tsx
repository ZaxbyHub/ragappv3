// Acceptance check for the setup wizard's step affordances.
//
// Trace 1167-1255-settings-ui: AC20 / #1255 AC18.
//
// `SetupPage.tsx` renders headings only — there is no "Step 1 of 2" /
// "Step 2 of 2" indicator — and the chat-setup choice in
// `ModelEndpointStep.tsx` is a native radio pair inside a
// fieldset/legend, not the themed `RadioGroup`.
//
// RED at base, GREEN after the fix.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BrowserRouter } from "react-router-dom";
import SetupPage from "@/pages/SetupPage";
import * as useAuthStoreModule from "@/stores/useAuthStore";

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

vi.mock("@/stores/useAuthStore", () => ({
  useAuthStore: vi.fn(),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: vi.fn(() => vi.fn()),
  };
});

// Radix Select cannot be driven in jsdom (the repo's setup-wizard harness
// pattern stands in with a plain context-backed mock).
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

function mockStore(
  register: ReturnType<typeof vi.fn> = vi.fn().mockResolvedValue({ success: true }),
) {
  vi.spyOn(useAuthStoreModule, "useAuthStore").mockReturnValue({
    register,
    needsSetup: true,
    isLoading: false,
  } as never);
}

describe("setup wizard steps (AC20)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetSettings.mockResolvedValue({ llm_topology: "split" });
    mockProbeModelEndpoint.mockResolvedValue({ status: "ok", detail: "" });
    mockUpdateSettings.mockResolvedValue({});
    mockStore();
  });

  it("shows the step indicator and themed topology radios", async () => {
    const user = userEvent.setup();
    render(
      <BrowserRouter>
        <SetupPage />
      </BrowserRouter>,
    );

    // Step 1 — the account step.
    expect(screen.getByText(/Step 1 of 2/)).toBeInTheDocument();

    await user.type(
      screen.getByPlaceholderText("Username (required)"),
      "adminuser",
    );
    await user.type(
      screen.getByPlaceholderText("Password (min 8 characters)"),
      "securepass123",
    );
    await user.type(
      screen.getByPlaceholderText("Confirm password"),
      "securepass123",
    );
    await user.click(
      screen.getByRole("button", { name: /Create Superadmin Account/i }),
    );

    // Step 2 — the chat-model step.
    await waitFor(() => {
      expect(screen.getByText(/Step 2 of 2/)).toBeInTheDocument();
    });

    // The topology choice is a themed RadioGroup named "Chat setup", with
    // the existing option names unchanged.
    const group = screen.getByRole("radiogroup", { name: "Chat setup" });
    expect(within(group).getAllByRole("radio")).toHaveLength(2);
    expect(
      within(group).getByRole("radio", {
        name: /Separate Thinking \+ Instant models/i,
      }),
    ).toBeInTheDocument();
    expect(
      within(group).getByRole("radio", {
        name: /One hybrid model for both modes/i,
      }),
    ).toBeInTheDocument();
  });
});
