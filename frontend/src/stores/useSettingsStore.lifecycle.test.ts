// Acceptance checks for the settings store's array-field lifecycle.
//
// Trace 1167-1255-settings-ui: AC4 / #1255 AC2 (equal-by-value arrays are
// not dirty, and initializeFormAfterSave compares arrays structurally) and
// AC6 / #1255 AC4 (initializeForm clears stale validation errors).
//
// Both assertions describe REQUIRED behavior that does not exist at the
// pre-fix base: `multimodal_allowed_model_origins` is a `string[]`, but the
// store compares it by reference (`!==`), so a rebuilt-but-equal array reads
// dirty forever; and `initializeForm` never resets `errors`, so a failed
// save's errors survive a later re-init and keep Save disabled.
//
// RED at base, GREEN after the fix.

import { beforeEach, describe, expect, it } from "vitest";
import { mockSettings } from "@/fixtures/settings";
import type { SettingsResponse } from "@/lib/api";
import { useSettingsStore } from "@/stores/useSettingsStore";

function settingsWithOrigins(origins: string[]): SettingsResponse {
  return {
    ...mockSettings,
    multimodal_allowed_model_origins: origins,
  } as SettingsResponse;
}

describe("settings store lifecycle (AC4 / AC6)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
  });

  it("array field equal by value is not dirty", () => {
    useSettingsStore.getState().initializeForm(settingsWithOrigins(["https://a.example"]));

    // A NEW array whose contents equal the loaded value — exactly what the
    // Origins field's per-keystroke onChange produces.
    useSettingsStore
      .getState()
      .updateFormField("multimodal_allowed_model_origins", ["https://a.example"]);

    expect(
      useSettingsStore.getState().dirtyFields().has("multimodal_allowed_model_origins"),
    ).toBe(false);
    expect(useSettingsStore.getState().hasChanges()).toBe(false);

    // initializeFormAfterSave must apply the SAME structural comparison: a
    // live array that is structurally equal to the submitted snapshot is not
    // an in-flight edit, so the server snapshot wins.
    const live = useSettingsStore.getState().formData;
    const submitSnapshot = {
      ...live,
      multimodal_allowed_model_origins: ["https://a.example"],
    };
    useSettingsStore
      .getState()
      .initializeFormAfterSave(
        settingsWithOrigins(["https://server.example"]),
        submitSnapshot,
      );
    expect(
      useSettingsStore.getState().formData.multimodal_allowed_model_origins,
    ).toEqual(["https://server.example"]);
  });

  it("initializeForm clears stale errors", () => {
    useSettingsStore.getState().setErrors({
      retrieval_window: "Retrieval window must be a non-negative integer",
    });
    expect(Object.keys(useSettingsStore.getState().errors)).toHaveLength(1);

    useSettingsStore.getState().initializeForm(mockSettings);

    expect(useSettingsStore.getState().errors).toEqual({});
  });
});
