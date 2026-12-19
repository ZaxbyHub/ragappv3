/**
 * Models tab — chat-model topology (split vs unified hybrid), reasoning
 * controls, editorial lane, and provider residency sections.
 *
 * The harness drives the REAL settings store (same updateFormField the
 * SettingsPage wires in), so switching the topology re-renders the tab
 * from store state exactly as in production.
 */
import { beforeEach, describe, expect, it } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { ModelsTab } from "./ModelsTab";
import { useSettingsStore } from "@/stores/useSettingsStore";

function Harness() {
  const formData = useSettingsStore((s) => s.formData);
  const errors = useSettingsStore((s) => s.errors);
  const updateFormField = useSettingsStore((s) => s.updateFormField);
  return (
    <ModelsTab
      isAdmin
      formData={formData}
      errors={errors}
      onChange={updateFormField}
      effectiveSources={{ llm_topology: "kv" }}
    />
  );
}

beforeEach(() => {
  useSettingsStore.getState().resetState();
  useSettingsStore.getState().setFormData((prev) => ({
    ...prev,
    ollama_chat_url: "http://thinking.local",
    chat_model: "hybrid-model",
    instant_chat_url: "http://instant.local",
    instant_chat_model: "instant-model",
  }));
});

describe("ModelsTab chat setup (llm_topology)", () => {
  it("renders the topology selector with split selected by default", () => {
    render(<Harness />);

    const group = screen.getByRole("radiogroup", { name: "Chat setup" });
    expect(group).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: "Separate Thinking + Instant models" }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      screen.getByRole("radio", { name: "One hybrid model for both modes" }),
    ).toHaveAttribute("aria-checked", "false");

    // Split: every Instant endpoint control is present.
    expect(screen.getByLabelText("Instant chat service URL")).toHaveValue(
      "http://instant.local",
    );
    expect(screen.getByLabelText("Instant chat model")).toHaveValue(
      "instant-model",
    );
    expect(screen.getByLabelText("Instant API key")).toBeInTheDocument();
    expect(screen.getByLabelText("Instant reasoning control")).toBeInTheDocument();
    expect(
      screen.queryByText(/Instant mode uses the Thinking model with reasoning switched off/),
    ).not.toBeInTheDocument();
  });

  it("switching to unified hides the Instant URL/model/key/reasoning inputs and shows the note", () => {
    render(<Harness />);

    fireEvent.click(
      screen.getByRole("radio", { name: "One hybrid model for both modes" }),
    );

    expect(useSettingsStore.getState().formData.llm_topology).toBe("unified");
    expect(useSettingsStore.getState().dirtyFields().has("llm_topology")).toBe(true);
    expect(
      screen.getByRole("radio", { name: "One hybrid model for both modes" }),
    ).toHaveAttribute("aria-checked", "true");

    expect(screen.queryByLabelText("Instant chat service URL")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Instant chat model")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Instant API key")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Instant reasoning control")).not.toBeInTheDocument();

    // (The embedding-model reindex warning is also a role="note".)
    const notes = screen.getAllByRole("note");
    expect(
      notes.some((n) =>
        n.textContent?.includes(
          "Instant mode uses the Thinking model with reasoning switched off per request.",
        ),
      ),
    ).toBe(true);

    // Still-applicable Instant knobs stay visible in unified.
    expect(screen.getByLabelText("Max output tokens")).toHaveValue(4096);
    expect(
      screen.getByRole("checkbox", { name: "Enable thinking in Instant mode" }),
    ).toBeInTheDocument();
    // The Thinking pair (which now serves both modes) stays editable.
    expect(screen.getByLabelText("Thinking chat model")).toHaveValue("hybrid-model");
    expect(screen.getByLabelText("Thinking reasoning control")).toBeInTheDocument();

    // Switching back restores the Instant inputs with their values intact.
    fireEvent.click(
      screen.getByRole("radio", { name: "Separate Thinking + Instant models" }),
    );
    expect(useSettingsStore.getState().formData.llm_topology).toBe("split");
    expect(screen.getByLabelText("Instant chat model")).toHaveValue("instant-model");
  });

  it("renders the reasoning effort, editorial lane and provider residency controls", () => {
    render(<Harness />);

    // Radix Select triggers are label-bound and show the decoded defaults.
    expect(screen.getByLabelText("Thinking reasoning control")).toHaveTextContent(
      "Auto (by model family)",
    );
    expect(screen.getByLabelText("Thinking reasoning effort")).toHaveTextContent("High");
    expect(screen.getByLabelText("Editorial reasoning control")).toHaveTextContent(
      "enable_thinking",
    );

    fireEvent.change(screen.getByLabelText("Editorial chat service URL"), {
      target: { value: "http://editorial.local" },
    });
    fireEvent.change(screen.getByLabelText("Editorial chat model"), {
      target: { value: "editor-model" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Enable thinking in the editorial lane" }),
    );
    fireEvent.change(screen.getByLabelText("Ollama keep-alive"), {
      target: { value: "30m" },
    });
    fireEvent.change(screen.getByLabelText("Ollama context size (num_ctx)"), {
      target: { value: "8192" },
    });
    fireEvent.change(screen.getByLabelText("LM Studio TTL (seconds)"), {
      target: { value: "600" },
    });
    fireEvent.change(screen.getByLabelText("LM Studio context length"), {
      target: { value: "16384" },
    });

    const data = useSettingsStore.getState().formData;
    expect(data.editorial_chat_url).toBe("http://editorial.local");
    expect(data.editorial_chat_model).toBe("editor-model");
    expect(data.editorial_enable_thinking).toBe(true);
    expect(data.ollama_keep_alive).toBe("30m");
    expect(data.ollama_num_ctx).toBe(8192);
    expect(data.lm_studio_ttl).toBe(600);
    expect(data.lm_studio_context_length).toBe(16384);

    expect(
      screen.getByText(/LM Studio TTL\s+applies live/i),
    ).toBeInTheDocument();
  });

  it("shows the Omit label when reasoning effort is the empty string", () => {
    useSettingsStore.getState().setFormData((prev) => ({
      ...prev,
      thinking_reasoning_effort: "",
    }));
    render(<Harness />);
    expect(screen.getByLabelText("Thinking reasoning effort")).toHaveTextContent(
      "Omit (do not send)",
    );
  });

  it("surfaces the editorial URL validation error inline after a failed submit", () => {
    render(<Harness />);
    fireEvent.change(screen.getByLabelText("Editorial chat service URL"), {
      target: { value: "editorial.local" },
    });
    let ok = true;
    act(() => {
      ok = useSettingsStore.getState().validateForm();
    });
    expect(ok).toBe(false);
    expect(useSettingsStore.getState().errors.editorial_chat_url).toBe(
      "URL must start with http:// or https://",
    );
    // Re-render picks up the store errors.
    expect(
      screen.getByText("URL must start with http:// or https://"),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Editorial chat service URL")).toHaveAttribute(
      "aria-invalid",
      "true",
    );
  });
});
