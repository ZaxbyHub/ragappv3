import { describe, expect, it } from "vitest";
import { pickDirtyPayload } from "@/pages/SettingsPage";
import { useSettingsStore } from "@/stores/useSettingsStore";

describe("pickDirtyPayload array equality", () => {
  it("omits an equal-by-value array while including another dirty field", () => {
    const current = useSettingsStore.getState().formData;
    const loaded = { ...current };
    const formData = {
      ...current,
      retrieval_top_k: current.retrieval_top_k + 1,
      multimodal_allowed_model_origins: [
        ...current.multimodal_allowed_model_origins,
      ],
    };

    const payload = pickDirtyPayload(formData, loaded);

    expect(payload.retrieval_top_k).toBe(formData.retrieval_top_k);
    expect(payload).not.toHaveProperty("multimodal_allowed_model_origins");
  });
});
