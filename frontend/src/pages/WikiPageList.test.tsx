import { describe, it, expect, vi, beforeEach } from "vitest";
import { render as rtlRender, screen, fireEvent, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import { MemoryRouter } from "react-router-dom";

// Mock API module before importing the component.
vi.mock("@/lib/api", () => ({
  bulkWikiPageAction: vi.fn().mockResolvedValue({}),
}));

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

import { WikiPageList } from "./WikiPageList";
import { bulkWikiPageAction } from "@/lib/api";
import { toast } from "sonner";
import type { WikiPage } from "@/lib/api";

const render: typeof rtlRender = (ui, options) =>
  rtlRender(ui, { wrapper: MemoryRouter, ...options });

beforeEach(() => {
  vi.clearAllMocks();
});

const makePage = (overrides: Partial<WikiPage> = {}): WikiPage => ({
  id: 1,
  vault_id: 1,
  slug: "page-one",
  title: "Page One",
  page_type: "entity",
  markdown: "",
  summary: "First page summary",
  status: "draft",
  confidence: 0.9,
  created_by: null,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  last_compiled_at: null,
  claims: [],
  entities: [],
  lint_findings: [],
  ...overrides,
});

const defaultProps = () => ({
  pages: [
    makePage({ id: 1, title: "Page One", slug: "page-one" }),
    makePage({ id: 2, title: "Page Two", slug: "page-two", status: "verified" }),
  ],
  loading: false,
  onSelect: vi.fn(),
  onFilter: vi.fn(),
  onCreateClick: vi.fn(),
  vaultId: 7,
});

describe("WikiPageList", () => {
  it("renders a row for each page", () => {
    render(<WikiPageList {...defaultProps()} />);
    expect(screen.getByText("Page One")).toBeInTheDocument();
    expect(screen.getByText("Page Two")).toBeInTheDocument();
  });

  it("shows empty state when there are no pages and not loading", () => {
    render(<WikiPageList {...defaultProps()} pages={[]} />);
    expect(screen.getByText("No pages found")).toBeInTheDocument();
  });

  it("calls onSelect with the page id when a row is clicked", () => {
    const props = defaultProps();
    render(<WikiPageList {...props} />);
    fireEvent.click(screen.getByText("Page One"));
    expect(props.onSelect).toHaveBeenCalledWith(1);
  });

  it("selecting a row reveals the bulk action bar", () => {
    render(<WikiPageList {...defaultProps()} />);
    expect(screen.queryByText(/selected/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Select Page One"));
    expect(screen.getByText("1 selected")).toBeInTheDocument();
  });

  it("select-all checkbox selects every page", () => {
    render(<WikiPageList {...defaultProps()} />);
    fireEvent.click(screen.getByLabelText("Select all pages"));
    expect(screen.getByText("2 selected")).toBeInTheDocument();
  });

  // Issue #1160 AC3: the confirmation is the in-app dialog, not window.confirm.
  it("Delete confirmed in the dialog calls bulkWikiPageAction(vaultId, ids, 'delete')", async () => {
    render(<WikiPageList {...defaultProps()} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    fireEvent.click(screen.getByRole("button", { name: /delete/i }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(bulkWikiPageAction).toHaveBeenCalledWith(7, [1], "delete");
    });
    expect(window.confirm).not.toHaveBeenCalled();
  });

  it("Delete cancelled in the dialog does NOT call bulkWikiPageAction", async () => {
    render(<WikiPageList {...defaultProps()} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    fireEvent.click(screen.getByRole("button", { name: /delete/i }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(bulkWikiPageAction).not.toHaveBeenCalled();
  });

  it("Set Draft calls bulkWikiPageAction(vaultId, ids, 'update', { status: 'draft' })", async () => {
    render(<WikiPageList {...defaultProps()} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    fireEvent.click(screen.getByRole("button", { name: /set draft/i }));
    await waitFor(() => {
      expect(bulkWikiPageAction).toHaveBeenCalledWith(7, [1], "update", { status: "draft" });
    });
  });

  it("Archive calls bulkWikiPageAction with status 'archived'", async () => {
    render(<WikiPageList {...defaultProps()} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    fireEvent.click(screen.getByRole("button", { name: /archive/i }));
    await waitFor(() => {
      expect(bulkWikiPageAction).toHaveBeenCalledWith(7, [1], "update", { status: "archived" });
    });
  });

  it("Clear deselects all and hides the bulk bar", () => {
    render(<WikiPageList {...defaultProps()} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    expect(screen.getByText("1 selected")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /clear/i }));
    expect(screen.queryByText("1 selected")).not.toBeInTheDocument();
  });

  // NOTE: search/tabs/onFilter behavior moved out of WikiPageList (now a pure
  // list) and into WikiPage.tsx during the rebrand. The equivalent coverage —
  // search-button, Enter-key, and page-type tab driving fetchPages/listWikiPages
  // with the right query — was relocated to WikiPage.test.tsx ("Search and filter
  // toolbar" describe block), since this component no longer renders those
  // affordances or accepts onFilter.

  it("changing the pages prop clears the current selection", () => {
    const props = defaultProps();
    const { rerender } = render(<WikiPageList {...props} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    expect(screen.getByText("1 selected")).toBeInTheDocument();
    // rerender re-injects into the same MemoryRouter wrapper supplied by render().
    rerender(
      <WikiPageList {...props} pages={[makePage({ id: 3, title: "Page Three", slug: "page-three" })]} />
    );
    expect(screen.queryByText(/selected/)).not.toBeInTheDocument();
  });
});

// Review finding F4: a background refetch (new `pages` array) while the
// confirmation dialog is open must not turn the confirmed delete into a
// silent no-op — the dialog deletes exactly the pages selected when it
// opened, and pages that disappeared meanwhile are reported.
describe("WikiPageList bulk delete across a background refresh (review F4)", () => {
  it("a same-rows refetch while the dialog is open still deletes the confirmed pages", async () => {
    const props = defaultProps();
    const { rerender } = render(<WikiPageList {...props} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    fireEvent.click(screen.getByLabelText("Select Page Two"));
    fireEvent.click(screen.getByRole("button", { name: /delete/i }));
    await screen.findByRole("dialog");

    rerender(<WikiPageList {...props} pages={[...props.pages]} />);

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText(/Delete 2 selected page/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(bulkWikiPageAction).toHaveBeenCalledWith(7, [1, 2], "delete");
    });
    expect(toast.warning).not.toHaveBeenCalled();
  });

  it("reports selected pages that were already gone instead of hiding it", async () => {
    vi.mocked(bulkWikiPageAction).mockResolvedValueOnce({ action: "delete", deleted: 1 });
    const props = defaultProps();
    const { rerender } = render(<WikiPageList {...props} />);
    fireEvent.click(screen.getByLabelText("Select Page One"));
    fireEvent.click(screen.getByLabelText("Select Page Two"));
    fireEvent.click(screen.getByRole("button", { name: /delete/i }));
    await screen.findByRole("dialog");

    // Page Two vanished (deleted elsewhere) in the refetch.
    rerender(<WikiPageList {...props} pages={[props.pages[0]]} />);

    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(bulkWikiPageAction).toHaveBeenCalledWith(7, [1, 2], "delete");
    });
    await waitFor(() =>
      expect(toast.warning).toHaveBeenCalledWith(expect.stringMatching(/1 of 2 selected pages/i))
    );
  });
});
