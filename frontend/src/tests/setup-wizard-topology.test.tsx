// frontend/src/tests/setup-wizard-topology.test.tsx
/**
 * SetupPage step 2 — chat setup (llm_topology) choice.
 *
 * "Separate Thinking + Instant models" (split, default) keeps the optional
 * instant endpoint section; "One hybrid model for both modes" (unified)
 * hides it, never sends instant_* fields, and persists
 * llm_topology="unified". Scaffolding copied from setup-wizard.test.tsx
 * (that file is a frozen spec and is not edited).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { BrowserRouter } from "react-router-dom";
import SetupPage from "@/pages/SetupPage";
import * as useAuthStoreModule from "@/stores/useAuthStore";

const { mockProbeModelEndpoint, mockUpdateSettings, mockGetSettings } = vi.hoisted(() => ({
  mockProbeModelEndpoint: vi.fn(),
  mockUpdateSettings: vi.fn(),
  mockGetSettings: vi.fn(),
}));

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

// Radix Select cannot be driven in jsdom (no pointer-capture /
// scrollIntoView). Stand in with a plain context-backed mock per the
// repo's testing gotchas doc (same factory as
// DraftAssignmentForm.test.tsx) so SelectItem clicks call onValueChange.
vi.mock("@/components/ui/select", async () => {
  const React = await import("react");
  const SelectCtx = React.createContext<(v: string) => void>(() => {});

  function Select({
    onValueChange,
    children,
  }: {
    value?: string;
    onValueChange?: (v: string) => void;
    disabled?: boolean;
    children?: React.ReactNode;
  }) {
    return React.createElement(
      SelectCtx.Provider,
      { value: onValueChange ?? (() => {}) },
      children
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
  function SelectItem({ value, children }: { value: string; children?: React.ReactNode }) {
    const onValueChange = React.useContext(SelectCtx);
    return React.createElement(
      "button",
      { type: "button", onClick: () => onValueChange(value) },
      children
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

const BASE_URL = "http://localhost:11434";
const MODEL = "wizard-model";

function mockStore(register: ReturnType<typeof vi.fn> = vi.fn().mockResolvedValue({ success: true })) {
  vi.spyOn(useAuthStoreModule, "useAuthStore").mockReturnValue({
    register,
    needsSetup: true,
    isLoading: false,
  } as any);
}

async function getNavigateMock() {
  const navigate = vi.fn();
  const { useNavigate } = await import("react-router-dom");
  vi.mocked(useNavigate).mockReturnValue(navigate);
  return navigate;
}

async function completeStepOne(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByPlaceholderText("Username (required)"), "adminuser");
  await user.type(screen.getByPlaceholderText("Password (min 8 characters)"), "securepass123");
  await user.type(screen.getByPlaceholderText("Confirm password"), "securepass123");
  await user.click(screen.getByRole("button", { name: /Create Superadmin Account/i }));
}

async function renderWizard() {
  const user = userEvent.setup();
  const navigate = await getNavigateMock();
  mockStore();
  render(
    <BrowserRouter>
      <SetupPage />
    </BrowserRouter>
  );
  await completeStepOne(user);
  expect(await screen.findByText("Configure Chat Models")).toBeInTheDocument();
  return { user, navigate };
}

async function fillThinkingEndpoint(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByLabelText("Base URL"), BASE_URL);
  await user.type(screen.getByLabelText("Model name"), MODEL);
}

describe("SetupPage step 2 - chat setup topology", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUpdateSettings.mockResolvedValue({});
    mockProbeModelEndpoint.mockReset();
    mockGetSettings.mockReset().mockResolvedValue({ llm_topology: "split" });
  });

  it("defaults to separate models and shows the instant section", async () => {
    await renderWizard();

    const group = screen.getByRole("group", { name: "Chat setup" });
    expect(group).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Separate Thinking + Instant models" })
    ).toBeChecked();
    expect(screen.getByText("Instant endpoint (optional)")).toBeInTheDocument();
    expect(screen.getByLabelText("Instant model name")).toBeInTheDocument();
  });

  it("unified hides the instant fields and persists llm_topology without instant_*", async () => {
    const { user, navigate } = await renderWizard();

    await fillThinkingEndpoint(user);
    // Instant values typed before switching must not leak into the payload.
    await user.type(screen.getByLabelText("Instant model name"), "stale-instant");
    await user.click(
      screen.getByRole("radio", { name: "One hybrid model for both modes" })
    );

    expect(screen.queryByText("Instant endpoint (optional)")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Instant base URL")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Instant model name")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Instant API key (optional)")).not.toBeInTheDocument();
    expect(
      screen.getByText(/Instant mode uses the model above with reasoning switched off/)
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Save and continue" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledTimes(1);
    });
    expect(mockUpdateSettings).toHaveBeenCalledWith({
      ollama_chat_url: BASE_URL,
      chat_model: MODEL,
      llm_topology: "unified",
    });
    await waitFor(() => {
      expect(navigate).toHaveBeenCalledWith("/");
    });
  });

  it("split save does not send llm_topology", async () => {
    const { user } = await renderWizard();

    await fillThinkingEndpoint(user);
    await user.click(screen.getByRole("button", { name: "Save and continue" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledTimes(1);
    });
    const payload = mockUpdateSettings.mock.calls[0][0] as Record<string, unknown>;
    expect(payload.llm_topology).toBeUndefined();
  });

  it("starts from the server's unified topology and does not re-send it", async () => {
    mockGetSettings.mockResolvedValue({ llm_topology: "unified" });
    const { user } = await renderWizard();

    expect(
      await screen.findByRole("radio", { name: "One hybrid model for both modes" })
    ).toBeChecked();
    expect(screen.queryByText("Instant endpoint (optional)")).not.toBeInTheDocument();

    await fillThinkingEndpoint(user);
    await user.click(screen.getByRole("button", { name: "Save and continue" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledTimes(1);
    });
    expect(mockUpdateSettings).toHaveBeenCalledWith({
      ollama_chat_url: BASE_URL,
      chat_model: MODEL,
    });
  });

  it("choosing split over a server unified topology sends split and the instant pair", async () => {
    mockGetSettings.mockResolvedValue({ llm_topology: "unified" });
    const { user } = await renderWizard();

    await screen.findByRole("radio", { name: "One hybrid model for both modes" });
    await waitFor(() =>
      expect(
        screen.getByRole("radio", { name: "One hybrid model for both modes" })
      ).toBeChecked()
    );
    await user.click(
      screen.getByRole("radio", { name: "Separate Thinking + Instant models" })
    );
    await fillThinkingEndpoint(user);
    await user.type(screen.getByLabelText("Instant base URL"), "http://localhost:1234");
    await user.type(screen.getByLabelText("Instant model name"), "lfm3-1.7b");
    await user.click(screen.getByRole("button", { name: "Save and continue" }));

    await waitFor(() => {
      expect(mockUpdateSettings).toHaveBeenCalledTimes(1);
    });
    expect(mockUpdateSettings).toHaveBeenCalledWith({
      ollama_chat_url: BASE_URL,
      chat_model: MODEL,
      llm_topology: "split",
      instant_chat_url: "http://localhost:1234",
      instant_chat_model: "lfm3-1.7b",
    });
  });
});
