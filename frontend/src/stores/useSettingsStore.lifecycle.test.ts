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
import { pickDirtyPayload } from "@/pages/SettingsPage";
import { fieldEquals, useSettingsStore } from "@/stores/useSettingsStore";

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

  it("array field SAME LENGTH but different value is dirty, payload-bound, and survives re-init (r2 TINF-001)", () => {
    // The unequal direction: a comparator that only checked lengths would
    // pass every other array assertion in this file while silently dropping
    // a changed allowlist entry from dirty tracking, the PATCH payload and
    // the save/load keep loops.
    expect(fieldEquals(["https://a.example"], ["https://b.example"])).toBe(
      false,
    );
    expect(fieldEquals(["a"], ["b"])).toBe(false);
    expect(fieldEquals(["a"], ["a"])).toBe(true);

    useSettingsStore
      .getState()
      .initializeForm(settingsWithOrigins(["https://a.example"]));

    // Same length (1), different content — must read dirty.
    useSettingsStore
      .getState()
      .updateFormField("multimodal_allowed_model_origins", [
        "https://b.example",
      ]);
    expect(
      useSettingsStore.getState().dirtyFields().has("multimodal_allowed_model_origins"),
    ).toBe(true);
    expect(useSettingsStore.getState().hasChanges()).toBe(true);

    // And it must be present in the save payload.
    const payload = pickDirtyPayload(
      useSettingsStore.getState().formData,
      useSettingsStore.getState().loadedFormData,
    );
    expect(payload.multimodal_allowed_model_origins).toEqual([
      "https://b.example",
    ]);

    // initializeFormAfterSave: a same-length in-flight edit differs from
    // the submitted snapshot, so it must survive over the server value.
    const live = useSettingsStore.getState().formData;
    useSettingsStore
      .getState()
      .initializeFormAfterSave(
        settingsWithOrigins(["https://server.example"]),
        { ...live, multimodal_allowed_model_origins: ["https://a.example"] },
      );
    expect(
      useSettingsStore.getState().formData.multimodal_allowed_model_origins,
    ).toEqual(["https://b.example"]);

    // initializeFormAfterLoad: a same-length live edit differs from the
    // loaded baseline, so the keep loop must retain it.
    useSettingsStore.getState().resetState();
    useSettingsStore
      .getState()
      .initializeForm(settingsWithOrigins(["https://a.example"]));
    useSettingsStore
      .getState()
      .updateFormField("multimodal_allowed_model_origins", [
        "https://b.example",
      ]);
    const applied = useSettingsStore
      .getState()
      .initializeFormAfterLoad(
        settingsWithOrigins(["https://server.example"]),
        { ...useSettingsStore.getState().loadedFormData },
      );
    expect(applied).toBe(true);
    expect(
      useSettingsStore.getState().formData.multimodal_allowed_model_origins,
    ).toEqual(["https://b.example"]);
  });

  it("initializeFormAfterSave re-derives errors for a retained invalid edit (r2 CON-002)", () => {
    // Scenario: the user clicks Save with a valid form (validateForm passed,
    // errors empty, PUT in flight), then types an invalid value. The keep
    // loop retains it; the re-init must re-derive validation against the
    // MERGED form instead of wiping errors to {} — which left the form
    // invalid but showing no error with Save enabled until the next submit.
    useSettingsStore.getState().initializeForm(mockSettings);
    const submitted = { ...useSettingsStore.getState().formData }; // valid, captured at save click

    // edit while the save request is in flight
    useSettingsStore.getState().updateFormField("chunk_size_chars", 0);

    useSettingsStore
      .getState()
      .initializeFormAfterSave(mockSettings, submitted);

    // The retained invalid live value stays, AND its error is re-derived.
    expect(useSettingsStore.getState().formData.chunk_size_chars).toBe(0);
    expect(
      useSettingsStore.getState().errors.chunk_size_chars,
    ).toBeTruthy();

    // A clean form still re-derives to no errors (no false positives).
    useSettingsStore.getState().initializeForm(mockSettings);
    useSettingsStore
      .getState()
      .initializeFormAfterSave(mockSettings, {
        ...useSettingsStore.getState().formData,
      });
    expect(useSettingsStore.getState().errors).toEqual({});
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
    const applied = s().initializeFormAfterLoad(mockSettings, loadedSnapshot);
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
    const loadedSnapshot = { ...s().loadedFormData };
    s().discard();
    expect(s().formData.retrieval_top_k).toBe(baseline);
    const fresh = { ...mockSettings, retrieval_top_k: 77 } as SettingsResponse;
    s().initializeFormAfterLoad(fresh, loadedSnapshot);
    expect(s().formData.retrieval_top_k).toBe(77);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(false);
  });

  it("an edit made while the load is in flight still survives", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const loadedSnapshot = { ...s().loadedFormData };
    s().updateFormField("retrieval_top_k", 66);
    s().initializeFormAfterLoad(mockSettings, loadedSnapshot);
    expect(s().formData.retrieval_top_k).toBe(66);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(true);
  });

  it("retained invalid values keep their validation error after a load (F-007)", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const loadedSnapshot = { ...s().loadedFormData };
    s().updateFormField("chunk_size_chars", 0);
    const applied = s().initializeFormAfterLoad(mockSettings, loadedSnapshot);
    expect(applied).toBe(true);
    expect(s().formData.chunk_size_chars).toBe(0);
    expect(s().errors.chunk_size_chars).toBeTruthy();
  });

  it("a retained size edit re-validates the unchanged overlap field (Stage B R2)", () => {
    const s = () => useSettingsStore.getState();
    s().initializeForm(mockSettings);
    const loadedSnapshot = { ...s().loadedFormData };
    // Overlap itself is untouched (equals the server value), but its
    // validator reads chunk size — a retained invalid size must surface
    // the dependent overlap error too.
    s().updateFormField("chunk_size_chars", 0);
    s().initializeFormAfterLoad(mockSettings, loadedSnapshot);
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
    const loadedSnapshot = { ...s().loadedFormData };
    const fresh = { ...mockSettings, retrieval_top_k: 77 } as SettingsResponse;
    s().initializeFormAfterLoad(fresh, loadedSnapshot);
    expect(s().formData.retrieval_top_k).toBe(55);
    expect(s().dirtyFields().has("retrieval_top_k")).toBe(true);
  });
});
