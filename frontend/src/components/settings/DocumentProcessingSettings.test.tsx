// Acceptance check for the Documents tab's chunk-overlap input.
//
// Trace 1167-1255-settings-ui: AC14 / #1255 AC12.
//
// The chunk-overlap input is rendered with `min={1}` while the store's
// validator only rejects values below 0 (`chunk_overlap_chars < 0`), so the
// UI refuses a value the backend and the validator accept.
//
// RED at base, GREEN after the fix.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { DocumentProcessingSettings } from "@/components/settings/DocumentProcessingSettings";
import { useSettingsStore } from "@/stores/useSettingsStore";

describe("DocumentProcessingSettings chunk overlap (AC14)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
  });

  it("chunk overlap accepts zero", () => {
    const onChange = vi.fn();
    render(
      <DocumentProcessingSettings
        formData={useSettingsStore.getState().formData}
        errors={{}}
        onChange={onChange}
      />,
    );

    // The input must accept 0 — the minimum the validator allows.
    const overlap = screen.getByLabelText("Chunk Overlap (characters)");
    expect(overlap).toHaveAttribute("min", "0");

    // ...and the store's validator accepts 0 as well.
    act(() => {
      useSettingsStore.getState().setFormData((prev) => ({
        ...prev,
        chunk_size_chars: 1000,
        chunk_overlap_chars: 0,
      }));
    });
    act(() => {
      useSettingsStore.getState().validateForm();
    });
    expect(
      useSettingsStore.getState().errors.chunk_overlap_chars,
    ).toBeUndefined();
  });
});
