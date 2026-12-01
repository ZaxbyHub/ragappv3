/**
 * Issue #1254 (U-22): the header vault trigger's count badge names its unit.
 * The visible text stays the bare number; `title` carries "<n> files" for
 * pointer users and an sr-only " files" puts the unit in the trigger's
 * accessible name, which still contains the visible text (WCAG 2.5.3).
 *
 * Real VaultSelector, real store and real Radix primitives under a
 * MemoryRouter; only the API barrel is stubbed so the mount-time fetch is
 * inert.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { Vault } from "@/lib/api";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  listAccessibleVaults: vi.fn(async () => ({ vaults: [] })),
}));

import { VaultSelector } from "./VaultSelector";
import { useVaultStore } from "@/stores/useVaultStore";

function makeVault(id: number, fileCount: number): Vault {
  return {
    id,
    name: `Vault ${id}`,
    description: "",
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    file_count: fileCount,
    indexed_file_count: fileCount,
    memory_count: 0,
    session_count: 0,
    org_id: null,
  } as Vault;
}

describe("VaultSelector file-count unit (issue #1254)", () => {
  afterEach(() => {
    useVaultStore.setState({ vaults: [], activeVaultId: null, loading: false, error: null });
  });

  it("the file-count badge names its unit", () => {
    useVaultStore.setState({
      vaults: [makeVault(1, 200), makeVault(2, 60)],
      activeVaultId: null,
      loading: false,
      error: null,
    });

    render(
      <MemoryRouter initialEntries={["/chat"]}>
        <VaultSelector />
      </MemoryRouter>
    );

    const trigger = screen.getByRole("button", { name: /all vaults/i });
    expect(trigger).toHaveAccessibleName(expect.stringContaining("260 files"));
    const badge = screen.getByTitle("260 files");
    expect(trigger).toContainElement(badge);
    // The visible text is still the bare count (the unit is sr-only).
    expect(badge.textContent).toBe("260 files");
    expect(badge.firstChild?.textContent).toBe("260");
    expect(badge.querySelector(".sr-only")?.textContent).toBe("files");
  });
});
