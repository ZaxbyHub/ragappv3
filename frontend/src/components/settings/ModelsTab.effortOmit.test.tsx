/**
 * Choosing "Omit (do not send)" for the Thinking reasoning effort must store
 * the empty string — the backend's "omit reasoning_effort" value — not the
 * control-only sentinel Radix Select needs (it forbids empty item values).
 *
 * Radix Select cannot be opened in jsdom, so the primitive is mocked with a
 * context that forwards item clicks to onValueChange (pattern (a) in
 * .claude/skills/ci-compatibility-audit/references/frontend-testing-gotchas.md).
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { ModelsTab } from "./ModelsTab";
import { useSettingsStore } from "@/stores/useSettingsStore";

vi.mock("@/components/ui/select", async () => {
  const React = await import("react");
  const Ctx = React.createContext<(v: string) => void>(() => {});
  return {
    Select: ({
      onValueChange,
      children,
    }: {
      onValueChange: (v: string) => void;
      children: React.ReactNode;
    }) => React.createElement(Ctx.Provider, { value: onValueChange }, children),
    SelectTrigger: ({ children, id }: { children: React.ReactNode; id?: string }) =>
      React.createElement("div", { role: "group", "data-trigger": id }, children),
    SelectValue: () => null,
    SelectContent: ({ children }: { children: React.ReactNode }) =>
      React.createElement("div", null, children),
    SelectItem: ({ value, children }: { value: string; children: React.ReactNode }) => {
      const onValueChange = React.useContext(Ctx);
      return React.createElement(
        "button",
        { type: "button", onClick: () => onValueChange(value) },
        children,
      );
    },
  };
});

function Harness() {
  const formData = useSettingsStore((s) => s.formData);
  const errors = useSettingsStore((s) => s.errors);
  const updateFormField = useSettingsStore((s) => s.updateFormField);
  return (
    <ModelsTab
      formData={formData}
      errors={errors}
      onChange={updateFormField}
      effectiveSources={{}}
    />
  );
}

beforeEach(() => {
  useSettingsStore.getState().resetState();
});

describe("ModelsTab thinking reasoning effort", () => {
  it("stores the empty string when Omit is chosen", () => {
    expect(useSettingsStore.getState().formData.thinking_reasoning_effort).toBe("high");
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: "Omit (do not send)" }));
    const { formData, dirtyFields } = useSettingsStore.getState();
    expect(formData.thinking_reasoning_effort).toBe("");
    expect(dirtyFields().has("thinking_reasoning_effort")).toBe(true);
  });
});
