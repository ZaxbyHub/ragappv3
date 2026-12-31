import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { MobileBottomNav } from "./MobileBottomNav";
import type { NavItemId } from "./navigationTypes";

const mockLogout = vi.hoisted(() => vi.fn());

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

// Mirrors the App shell's active-item derivation (navigationTypes: null for
// unmapped routes such as /search, issue #779).
function activeItemForPath(pathname: string): NavItemId | null {
  if (pathname.startsWith("/chat")) return "chat";
  if (pathname.startsWith("/documents")) return "documents";
  if (pathname.startsWith("/memory")) return "memory";
  return null;
}

function Harness() {
  const location = useLocation();
  return (
    <>
      <MobileBottomNav
        activeItem={activeItemForPath(location.pathname)}
        onItemSelect={() => {}}
      />
      <div data-testid="location-probe">{location.pathname}</div>
    </>
  );
}

describe("MobileBottomNav search entry (issue #1258)", () => {
  beforeEach(() => {
    mockLogout.mockResolvedValue(undefined);
    mockLogout.mockClear();
  });

  it("more drawer links to search without an active item", async () => {
    render(
      <MemoryRouter initialEntries={["/chat"]}>
        <Routes>
          <Route path="*" element={<Harness />} />
        </Routes>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByLabelText("More navigation options"));
    const searchLink = await screen.findByRole("link", { name: "Search" });
    expect(searchLink).toHaveAttribute("href", "/search");
    fireEvent.click(searchLink);

    await waitFor(() => {
      expect(screen.getByTestId("location-probe").textContent ?? "").toBe("/search");
    });
    // No primary tab is marked current on /search.
    expect(
      screen.queryAllByRole("button", { current: "page" }),
    ).toHaveLength(0);
  });
});