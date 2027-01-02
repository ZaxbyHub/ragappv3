import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { NavigationRail } from "./NavigationRail";
import { useThemeStore } from "@/stores/useThemeStore";
import type { NavItemId } from "./navigationTypes";

const mockLogout = vi.hoisted(() => vi.fn());

vi.mock("@/stores/useThemeStore", () => ({
  useThemeStore: vi.fn(() => ({
    theme: "dark",
    setTheme: vi.fn(),
  })),
  applyTheme: vi.fn(),
}));

vi.mock("@/stores/useAuthStore", () => ({
  useAuthStore: vi.fn(
    (selector: (s: { user: { role: string } | null; logout: () => Promise<void> }) => unknown) =>
      selector({ user: { role: "admin" }, logout: mockLogout }),
  ),
}));

vi.mock("@/hooks/useDraftRoomCapabilities", () => ({
  useDraftRoomCapabilities: vi.fn(),
  useDraftRoomVisible: vi.fn(() => false),
}));

vi.mock("@/hooks/useGeneralChatVisible", () => ({
  useGeneralChatVisible: vi.fn(() => true),
}));

const mockHealthStatus = {
  backend: true,
  embeddings: true,
  chat: true,
  loading: false,
  lastChecked: Date.now(),
};

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-probe">{location.pathname + location.search}</div>;
}

function renderRail() {
  return render(
    <MemoryRouter initialEntries={["/wiki"]}>
      <Routes>
        <Route
          path="*"
          element={
            <>
              <NavigationRail healthStatus={mockHealthStatus} />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

describe("NavigationRail search (issue #1258)", () => {
  beforeEach(() => {
    mockLogout.mockResolvedValue(undefined);
    mockLogout.mockClear();
    localStorage.removeItem("sidebar-expanded");
  });

  it("sidebar search is a single field without type filters", () => {
    renderRail();
    const searchboxes = screen.getAllByRole("searchbox", { name: "Search across everything" });
    expect(searchboxes).toHaveLength(1);
    const typeCheckboxes = screen
      .queryAllByRole("checkbox")
      .filter((el) => /^Search (documents|wiki|KMS|chat)$/i.test(el.getAttribute("aria-label") ?? ""));
    expect(typeCheckboxes).toHaveLength(0);
  });

  it("enter opens the search page", async () => {
    renderRail();
    const searchbox = screen.getByRole("searchbox", { name: "Search across everything" });
    fireEvent.change(searchbox, { target: { value: "visa" } });
    fireEvent.keyDown(searchbox, { key: "Enter" });
    await waitFor(() => {
      expect(screen.getByTestId("location-probe").textContent ?? "").toBe("/search?q=visa");
    });

    // Empty field: Enter opens /search with no params.
    const empty = screen.getByRole("searchbox", { name: "Search across everything" });
    fireEvent.change(empty, { target: { value: "" } });
    fireEvent.keyDown(empty, { key: "Enter" });
    await waitFor(() => {
      expect(screen.getByTestId("location-probe").textContent ?? "").toBe("/search");
    });
  });
});