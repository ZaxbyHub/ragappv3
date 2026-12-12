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

  it("a stale load response does not replace a baseline set by a later save (F-003)", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const requestSnapshot = { ...s().formData };
    const loadedSnapshot = { ...s().loadedFormData };
    // A save completes while the GET is still in flight.
    s().updateFormField("retrieval_top_k", 99);
    s().initializeFormAfterSave(
      { ...mockSettings, retrieval_top_k: 99 } as SettingsResponse,
      { ...s().formData },
    );
    expect(s().loadedFormData.retrieval_top_k).toBe(99);
    // The stale GET resolves with the pre-save server state: the store must
    // reject it AND report the rejection so callers skip their own update
    // (Stage B R1 — the settings object must not take the stale payload).
    const applied = s().initializeFormAfterLoad(
      mockSettings,
      requestSnapshot,
      loadedSnapshot,
    );
    expect(applied).toBe(false);
    expect(s().loadedFormData.retrieval_top_k).toBe(99);
    expect(s().formData.retrieval_top_k).toBe(99);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(false);
  });

  it("a draft discarded while the load is in flight adopts the fresh server value (F-003)", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const baseline = s().formData.retrieval_top_k;
    s().updateFormField("retrieval_top_k", 55);
    const requestSnapshot = { ...s().formData };
    const loadedSnapshot = { ...s().loadedFormData };
    s().discard();
    expect(s().formData.retrieval_top_k).toBe(baseline);
    const fresh = { ...mockSettings, retrieval_top_k: 77 } as SettingsResponse;
    s().initializeFormAfterLoad(fresh, requestSnapshot, loadedSnapshot);
    expect(s().formData.retrieval_top_k).toBe(77);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(false);
  });

  it("an edit made while the load is in flight still survives", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const requestSnapshot = { ...s().formData };
    const loadedSnapshot = { ...s().loadedFormData };
    s().updateFormField("retrieval_top_k", 66);
    s().initializeFormAfterLoad(mockSettings, requestSnapshot, loadedSnapshot);
    expect(s().formData.retrieval_top_k).toBe(66);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(true);
  });

  it("retained invalid values keep their validation error after a load (F-007)", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const requestSnapshot = { ...s().formData };
    const loadedSnapshot = { ...s().loadedFormData };
    s().updateFormField("chunk_size_chars", 0);
    const applied = s().initializeFormAfterLoad(
      mockSettings,
      requestSnapshot,
      loadedSnapshot,
    );
    expect(applied).toBe(true);
    expect(s().formData.chunk_size_chars).toBe(0);
    expect(s().errors.chunk_size_chars).toBeTruthy();
  });

  it("a retained size edit re-validates the unchanged overlap field (Stage B R2)", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const requestSnapshot = { ...s().formData };
    const loadedSnapshot = { ...s().loadedFormData };
    // Overlap itself is untouched (equals the server value), but its
    // validator reads chunk size — a retained invalid size must surface
    // the dependent overlap error too.
    s().updateFormField("chunk_size_chars", 0);
    s().initializeFormAfterLoad(mockSettings, requestSnapshot, loadedSnapshot);
    expect(s().formData.chunk_overlap_chars).toBe(
      mockSettings.chunk_overlap_chars,
    );
    expect(s().errors.chunk_overlap_chars).toBeTruthy();
  });

  it("unsaved edits persist across a remount load (FB-001 recorded design)", () => {
    // Leaving settings with unsaved changes keeps them in the module-level
    // store; reopening keeps them dirty over fresher server data until the
    // user saves or discards. Pinned as the reviewed disposition of FB-001.
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    s().updateFormField("retrieval_top_k", 55);
    const requestSnapshot = { ...s().formData };
    const loadedSnapshot = { ...s().loadedFormData };
    const fresh = { ...mockSettings, retrieval_top_k: 77 } as SettingsResponse;
    s().initializeFormAfterLoad(fresh, requestSnapshot, loadedSnapshot);
    expect(s().formData.retrieval_top_k).toBe(55);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(true);
  });
});
