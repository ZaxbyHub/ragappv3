// frontend/src/components/documents/DocumentTable.clearance.test.tsx
//
// Issue #1256 (U-01): the documents table publishes `--documents-clearance`
// (viewport bottom to the table card's top edge, +8px) so the fixed Activity
// tray anchors above it. jsdom has no layout, so the card's rect is stubbed;
// the real geometry is covered by e2e/ui-layout.geometry.spec.ts.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render } from "@testing-library/react";
import { DocumentTable } from "./DocumentTable";

const VAR = "--documents-clearance";
let cardTop = 600;
let cardHeight = 180;

function renderTable() {
  return render(
    <div data-testid="scroller" style={{ overflowY: "auto" }}>
      <DocumentTable
        documents={[]}
        selectedIds={new Set()}
        canOrganizeDocuments
        canMutateDocuments
        filenameColWidth={240}
        onResizeMouseDown={vi.fn()}
        onResizeKeyDown={vi.fn()}
        onResizeTouchStart={vi.fn()}
        onSelectAll={vi.fn()}
        onSelectOne={vi.fn()}
        wikiStatusMap={{}}
        compilingDocIds={new Set()}
        onCompileDocument={vi.fn()}
        onDownload={vi.fn()}
        onDelete={vi.fn()}
        sortBy="created_at"
        sortOrder="desc"
        onSort={vi.fn()}
      />
    </div>,
  );
}

describe("DocumentTable publishes the Activity tray clearance (issue #1256)", () => {
  beforeEach(() => {
    cardTop = 600;
    cardHeight = 180;
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 900 });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function (this: HTMLElement) {
        const isCard = this.classList.contains("md:block");
        const top = isCard ? cardTop : 0;
        const height = isCard ? cardHeight : 0;
        return {
          top,
          bottom: top + height,
          height,
          left: 0,
          right: 0,
          width: 0,
          x: 0,
          y: top,
          toJSON: () => ({}),
        } as DOMRect;
      },
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
    document.documentElement.style.removeProperty(VAR);
  });

  it("publishes the distance to the card's top edge and removes it on unmount", () => {
    const view = renderTable();
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("308px");
    view.unmount();
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("");
  });

  it("measures in unscrolled page coordinates, so scrolling never moves the anchor", () => {
    const view = renderTable();
    const scroller = view.getByTestId("scroller");
    // The page scrolled 200px: the card's viewport top moved up by as much.
    scroller.scrollTop = 200;
    cardTop = 400;
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("308px");
  });

  it("publishes nothing while the card is not rendered (below md)", () => {
    cardHeight = 0;
    renderTable();
    expect(document.documentElement.style.getPropertyValue(VAR)).toBe("");
  });
});
