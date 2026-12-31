import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import SearchPage from "./SearchPage";

const apiMocks = vi.hoisted(() => ({ unifiedSearch: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  unifiedSearch: (...args: unknown[]) => apiMocks.unifiedSearch(...args),
}));

vi.mock("@/components/vault/VaultSelector", () => ({ VaultSelector: () => null }));

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-probe">{location.pathname + location.search}</div>;
}

describe("SearchPage type filters (issue #1258)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMocks.unifiedSearch.mockResolvedValue({ results: [] });
  });

  it("type filters live on the search page", async () => {
    render(
      <MemoryRouter initialEntries={["/search?q=visa"]}>
        <Routes>
          <Route
            path="/search"
            element={
              <>
                <SearchPage />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    );

    const documentFilter = await screen.findByRole("checkbox", {
      name: "Search document results",
    });
    const wikiFilter = screen.getByRole("checkbox", { name: "Search wiki results" });
    const kmsFilter = screen.getByRole("checkbox", { name: "Search kms results" });
    const chatFilter = screen.getByRole("checkbox", { name: "Search chat results" });
    expect(documentFilter).toBeChecked();
    expect(wikiFilter).toBeChecked();
    expect(kmsFilter).toBeChecked();
    expect(chatFilter).toBeChecked();

    fireEvent.click(chatFilter);
    expect(chatFilter).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() => {
      expect(screen.getByTestId("location-probe").textContent ?? "").toBe(
        "/search?q=visa&types=document%2Cwiki%2Ckms",
      );
    });
  });
});