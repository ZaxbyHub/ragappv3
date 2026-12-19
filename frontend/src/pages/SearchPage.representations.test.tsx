import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { UnifiedSearchResult } from "@/lib/api";
import SearchPage from "./SearchPage";

const apiMocks = vi.hoisted(() => ({ unifiedSearch: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  unifiedSearch: (...args: unknown[]) => apiMocks.unifiedSearch(...args),
}));

vi.mock("@/components/vault/VaultSelector", () => ({ VaultSelector: () => null }));

const result: UnifiedSearchResult = {
  type: "document",
  id: 17,
  title: "Primary document",
  snippet: "Primary excerpt",
  vault_id: 1,
  url_hint: "/documents/17",
  score: 0.9,
  representations: [
    {
      type: "kms",
      id: 42,
      title: "Related published article",
      snippet: "Representation excerpt",
      vault_id: 1,
      url_hint: "/kms/42",
      score: 0.8,
    },
  ],
};

describe("SearchPage representations", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMocks.unifiedSearch.mockResolvedValue({ results: [result] });
  });

  it("renders supplemental destinations with the primary link's focus styling", async () => {
    render(
      <MemoryRouter initialEntries={["/search?q=protocol"]}>
        <SearchPage />
      </MemoryRouter>
    );

    const primaryLink = await screen.findByRole("link", { name: "Primary document" });
    const representationLink = await screen.findByRole("link", {
      name: "Related published article",
    });

    expect(primaryLink).toHaveAttribute("href", "/documents/17");
    expect(representationLink).toHaveAttribute("href", "/kms/42");
    expect(screen.getByText("Representation excerpt")).toBeInTheDocument();

    for (const link of [primaryLink, representationLink]) {
      expect(link).toHaveClass(
        "focus-visible:outline-hidden",
        "focus-visible:ring-2",
        "focus-visible:ring-ring",
        "rounded-sm",
        "break-words"
      );
    }
  });
});
