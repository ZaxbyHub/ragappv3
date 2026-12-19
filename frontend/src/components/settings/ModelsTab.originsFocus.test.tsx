import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { ModelsTab } from "@/components/settings/ModelsTab";
import { useSettingsStore } from "@/stores/useSettingsStore";

function Harness() {
  const [origins, setOrigins] = useState<string[]>([]);
  const formData = {
    ...useSettingsStore.getState().formData,
    multimodal_allowed_model_origins: origins,
  };
  return (
    <ModelsTab
      formData={formData}
      errors={{}}
      onChange={(field, value) => {
        if (field === "multimodal_allowed_model_origins") {
          setOrigins(value as string[]);
        }
      }}
      effectiveSources={{}}
    />
  );
}

describe("ModelsTab origins draft focus ownership", () => {
  it("keeps focused text until blur, then normalizes from the form value", () => {
    render(<Harness />);
    const input = screen.getByLabelText("Allowed provider origins");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "https://a.example," } });
    expect(input).toHaveValue("https://a.example,");
    fireEvent.blur(input);
    expect(input).toHaveValue("https://a.example");
  });
});
