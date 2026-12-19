// Acceptance check for the Models tab's "Allowed provider origins" field.
//
// Trace 1167-1255-settings-ui: AC3 / #1255 AC1.
//
// The field owns a local draft string but re-derives it from the store value
// on every keystroke (`useEffect(() => setDraft(value.join(", ")), [value])`).
// Because each keystroke publishes a NEW array, the effect fires again and
// rewrites the draft from `join(", ")` — the trailing comma the user just
// typed disappears and the next character concatenates onto the last origin.
//
// RED at base, GREEN after the fix (the draft owns itself while focused).

import { beforeEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ModelsTab } from "@/components/settings/ModelsTab";
import { useSettingsStore } from "@/stores/useSettingsStore";

// The REAL store drives the tab, exactly as SettingsPage wires it.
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

describe("ModelsTab allowed provider origins (AC3)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
    useSettingsStore.getState().setFormData((prev) => ({
      ...prev,
      multimodal_allowed_model_origins: [],
    }));
  });

  it("accepts a second origin typed keystroke by keystroke", async () => {
    const user = userEvent.setup();
    render(<Harness />);

    const input = screen.getByLabelText(
      "Allowed provider origins",
    ) as HTMLInputElement;

    // First origin, then the separator comma — typed one keystroke at a time.
    await user.type(input, "https://a.example,");

    // The comma the user just typed must still be visible.
    expect(input.value).toBe("https://a.example,");

    // Second origin after the separator.
    await user.type(input, " https://b.example");
    expect(input.value).toBe("https://a.example, https://b.example");

    expect(
      useSettingsStore.getState().formData.multimodal_allowed_model_origins,
    ).toEqual(["https://a.example", "https://b.example"]);
  });
});
