// Acceptance checks for the Retrieval tab's controls.
//
// Trace 1167-1255-settings-ui: AC15 / #1255 AC13 and AC16 / #1255 AC14.
//
// 1. While hybrid search is off, the Hybrid Alpha controls are no-ops, but
//    they are rendered live: `RetrievalSettings.tsx` carries no `disabled`
//    token at all. The settings range inputs also carry no themed accent
//    class (`className="flex-1"`), unlike the repo's other range inputs.
//
// 2. The embedding prefix help text claims `(default: "Passage: ")` and
//    `(default: "Query: ")`, but the backend's `Settings()` defaults both
//    prefixes to the empty string.
//
// RED at base, GREEN after the fix.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { RAGSettings } from "@/components/settings/RAGSettings";
import { RetrievalSettings } from "@/components/settings/RetrievalSettings";
import { useSettingsStore } from "@/stores/useSettingsStore";
import type { SettingsFormData } from "@/stores/useSettingsStore";

function formDataWith(overrides: Partial<SettingsFormData>): SettingsFormData {
  return {
    ...useSettingsStore.getState().formData,
    ...overrides,
  } as SettingsFormData;
}

/** The Retrieval tab renders RAGSettings and RetrievalSettings together. */
function renderRetrievalTab(formData: SettingsFormData) {
  const onChange = vi.fn();
  render(
    <>
      <RAGSettings formData={formData} errors={{}} onChange={onChange} />
      <RetrievalSettings formData={formData} errors={{}} onChange={onChange} />
    </>,
  );
}

describe("Retrieval tab controls (AC15 / AC16)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
  });

  it("hybrid alpha is inert while hybrid search is off", () => {
    renderRetrievalTab(formDataWith({ hybrid_search_enabled: false }));

    // Both Hybrid Alpha controls (the number input and its range) are inert.
    const alphaControls = screen.getAllByLabelText("Hybrid Alpha");
    expect(alphaControls).toHaveLength(2);
    for (const control of alphaControls) {
      expect(control).toBeDisabled();
    }

    // Every settings range input carries the themed accent class.
    const ranges = Array.from(
      document.querySelectorAll<HTMLInputElement>('input[type="range"]'),
    );
    expect(ranges.length).toBeGreaterThan(0);
    for (const range of ranges) {
      expect(range.className).toContain("accent-primary");
    }
  });

  it("prefix help text matches the backend default", () => {
    renderRetrievalTab(formDataWith({}));

    // The backend default for both prefixes is the empty string, so the
    // help text must not claim "Passage: " / "Query: " as the default.
    const docHelp = screen.getByText(
      /Prefix added to document chunks before embedding/i,
    );
    expect(docHelp.textContent ?? "").not.toContain("Passage");

    const queryHelp = screen.getByText(
      /Prefix added to queries before embedding/i,
    );
    expect(queryHelp.textContent ?? "").not.toContain("Query:");
  });
});
