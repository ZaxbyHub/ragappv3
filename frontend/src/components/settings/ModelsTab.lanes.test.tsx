// Acceptance checks for the Models tab's lane grouping.
//
// Trace 1167-1255-settings-ui: AC17 / #1255 AC15 and AC18 / #1255 AC16.
//
// At base the Models tab groups its controls by FIELD TYPE ("Chat setup",
// "Model endpoints", "Model names", …) and carries no lane landmarks at
// all: `ModelsTab.tsx` has zero `role="region"`. In unified topology there
// is no region naming the chat lane that serves both modes either.
//
// RED at base, GREEN after the fix.

import { beforeEach, describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ModelsTab } from "@/components/settings/ModelsTab";
import { useSettingsStore } from "@/stores/useSettingsStore";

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

/** A control of the lane, found by its field id or by its accessible name. */
function controlIn(region: HTMLElement, id: string, label: RegExp): HTMLElement {
  const byId = region.querySelector(`[id="${id}"]`);
  if (byId) return byId as HTMLElement;
  return within(region).getByLabelText(label);
}

describe("ModelsTab lane grouping (AC17 / AC18)", () => {
  beforeEach(() => {
    useSettingsStore.getState().resetState();
  });

  it("split topology groups each lane", () => {
    render(<Harness />);

    const embedding = screen.getByRole("region", { name: /^Embedding/i });
    expect(
      controlIn(embedding, "ollama_embedding_url", /Embedding service URL/i),
    ).toBeInTheDocument();
    expect(
      controlIn(embedding, "embedding_model", /Embedding model/i),
    ).toBeInTheDocument();

    const thinking = screen.getByRole("region", { name: /^Thinking/i });
    expect(
      controlIn(thinking, "ollama_chat_url", /Thinking chat service URL/i),
    ).toBeInTheDocument();
    expect(
      controlIn(thinking, "chat_model", /Thinking chat model/i),
    ).toBeInTheDocument();
    expect(
      controlIn(thinking, "settings-chat-api-key", /Thinking API key/i),
    ).toBeInTheDocument();

    const instant = screen.getByRole("region", { name: /^Instant/i });
    expect(
      controlIn(instant, "instant_chat_url", /Instant chat service URL/i),
    ).toBeInTheDocument();
    expect(
      controlIn(instant, "instant_chat_model", /Instant chat model/i),
    ).toBeInTheDocument();
    expect(
      controlIn(instant, "settings-instant-api-key", /Instant API key/i),
    ).toBeInTheDocument();

    const reranker = screen.getByRole("region", { name: /^Reranker/i });
    expect(
      controlIn(reranker, "reranker_url", /Reranker service URL|Reranker URL/i),
    ).toBeInTheDocument();
    expect(
      controlIn(reranker, "reranker_model", /Reranker model/i),
    ).toBeInTheDocument();
  });

  it("unified topology names one chat lane", () => {
    useSettingsStore.getState().setFormData((prev) => ({
      ...prev,
      llm_topology: "unified",
    }));
    render(<Harness />);

    const chat = screen.getByRole("region", {
      name: /serves Thinking and Instant/i,
    });
    expect(
      controlIn(chat, "chat_model", /Thinking chat model/i),
    ).toBeInTheDocument();

    // Unified topology has no separate Instant lane.
    expect(
      screen.queryByRole("region", { name: /^Instant/i }),
    ).not.toBeInTheDocument();
  });
});
