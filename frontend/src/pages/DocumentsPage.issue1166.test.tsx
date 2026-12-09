// frontend/src/pages/DocumentsPage.issue1166.test.tsx
//
// Issue #1166 page-level acceptance checks (DISCRIMINATING unless noted):
// AC2 — removing a document updates the stat tiles without a reload, even
//       when the post-delete stats refetch fails.
// AC3 — activating a stat tile filters the table to exactly the documents
//       the tile counts (toggle buttons with aria-pressed, keyboard
//       operable); tile count == actual filtered row ids.
// AC4 — while no single vault is selected, the page says a vault must be
//       selected to upload or compile — not a write-access message.
//
// Harness mirrors DocumentsPage.k766.test.tsx (full "@/lib/api" mock, sonner
// mock, store/debounce mocks, UI-primitive stubs, react-virtual stub, the
// real ConfirmDialog), but renders the REAL DocumentStatsCards and
// UploadDropzone because they are the surfaces under test.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render as rtlRender, fireEvent, act, waitFor, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import '@testing-library/jest-dom';
import { MemoryRouter } from 'react-router-dom';

const render: typeof rtlRender = (ui, options) =>
  rtlRender(ui, { wrapper: MemoryRouter, ...options });

const { authState } = vi.hoisted(() => ({
  authState: {
    user: { id: 1, username: 'admin1', full_name: 'Admin One', role: 'admin', is_active: true },
  },
}));
vi.mock('@/stores/useAuthStore', () => ({
  useAuthStore: vi.fn(
    (selector?: (state: typeof authState) => unknown) =>
      selector ? selector(authState) : authState
  ),
}));

vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: vi.fn(({ count, estimateSize }) => {
    const size = estimateSize?.() ?? 72;
    return {
      getVirtualItems: () =>
        Array.from({ length: count }, (_, i) => ({ index: i, start: i * size, size, key: `doc-${i}` })),
      getTotalSize: () => count * size,
      measureElement: vi.fn(),
      scrollToIndex: vi.fn(),
      measure: vi.fn(),
    };
  }),
}));

vi.mock('@/lib/api', () => ({
  listDocuments: vi.fn().mockResolvedValue({ documents: [], total: 0 }),
  scanDocuments: vi.fn().mockResolvedValue({ added: 0, scanned: 0 }),
  deleteDocument: vi.fn().mockResolvedValue(undefined),
  deleteDocuments: vi.fn().mockResolvedValue({ deleted_count: 0, failed_ids: [] }),
  deleteAllDocumentsInVault: vi.fn().mockResolvedValue({ deleted_count: 0 }),
  getDocumentWikiStatus: vi.fn().mockResolvedValue({ wiki_status: 'not_compiled', pages_count: 0, claims_count: 0, lint_count: 0 }),
  getDocumentStatus: vi.fn(),
  getDocumentStatuses: vi.fn(),
  compileDocumentWiki: vi.fn().mockResolvedValue({ job_id: 1, status: 'queued' }),
  getDocumentStats: vi.fn().mockResolvedValue({ total_documents: 0, total_chunks: 0, total_size_bytes: 0, documents_by_status: {} }),
  listTags: vi.fn().mockResolvedValue([]),
  listFolders: vi.fn().mockResolvedValue([]),
  createFolder: vi.fn(),
  updateFolder: vi.fn(),
  deleteFolder: vi.fn(),
  downloadDocument: vi.fn(),
  assignTags: vi.fn(),
  createTag: vi.fn(),
  moveDocumentsToFolder: vi.fn(),
}));

vi.mock('sonner', () => {
  const toast = Object.assign(vi.fn(), {
    success: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
    warning: vi.fn(),
    dismiss: vi.fn(),
  });
  return { toast };
});

vi.mock('@/hooks/useDebounce', () => ({
  useDebounce: vi.fn((value: string) => [value, false]),
}));

vi.mock('@/stores/useVaultStore', () => ({
  useVaultStore: vi.fn(() => ({ activeVaultId: null, vaults: [] })),
}));

vi.mock('@/stores/useUploadStore', () => ({
  uploadNeedsMonitoring: () => false,
  useUploadStore: Object.assign(
    vi.fn(() => ({
      uploads: [],
      addUploads: vi.fn(),
      cancelUpload: vi.fn(),
      removeUpload: vi.fn(),
      clearCompleted: vi.fn(),
      retryUpload: vi.fn(),
    })),
    { getState: () => ({ uploads: [] }) }
  ),
}));

vi.mock('@/components/ui/card', () => ({
  Card: ({ children }: { children: React.ReactNode }) => <div data-testid="card">{children}</div>,
  CardContent: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  CardDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
  CardHeader: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  CardTitle: ({ children }: { children: React.ReactNode }) => <h3>{children}</h3>,
}));

vi.mock('@/components/ui/button', () => ({
  Button: ({ children, onClick, disabled, ...props }: { children: React.ReactNode; onClick?: () => void; disabled?: boolean }) => (
    <button onClick={onClick} disabled={disabled} {...props}>
      {children}
    </button>
  ),
}));

vi.mock('@/components/ui/input', () => ({
  Input: (props: React.InputHTMLAttributes<HTMLInputElement>) => <input {...props} />,
}));

vi.mock('@/components/ui/badge', () => ({
  Badge: ({ children }: { children: React.ReactNode }) => <span>{children}</span>,
}));

vi.mock('@/components/ui/progress', () => ({
  Progress: () => <div role="progressbar" />,
}));

vi.mock('@/components/ui/skeleton', () => ({
  Skeleton: () => <div data-testid="skeleton" />,
}));

vi.mock('@/components/ui/checkbox', () => ({
  Checkbox: ({ onCheckedChange, checked, ...props }: { onCheckedChange?: (checked: boolean) => void; checked?: boolean }) => (
    <input type="checkbox" onChange={(e) => onCheckedChange?.(e.target.checked)} checked={checked} {...props} />
  ),
}));

vi.mock('@/components/vault/VaultSelector', () => ({
  VaultSelector: () => <div data-testid="vault-selector" />,
}));

vi.mock('@/components/shared/StatusBadge', () => ({
  StatusBadge: ({ status }: { status: string }) => <span data-testid="status-badge">{status}</span>,
}));

vi.mock('@/components/shared/DocumentCard', () => ({
  DocumentCard: ({ document }: { document: { id: string; filename: string } }) => (
    <div data-testid="document-card">{document.filename}</div>
  ),
}));

vi.mock('@/components/EmptyState', () => ({
  EmptyState: ({ title, description }: { title: string; description?: string }) => (
    <div data-testid="empty-state">
      <h2>{title}</h2>
      {description && <p>{description}</p>}
    </div>
  ),
}));

vi.mock('@/lib/formatters', () => ({
  formatFileSize: (bytes: number) => `${bytes} bytes`,
  formatDate: (date: string) => date,
}));

vi.mock('@/components/documents/RejectedFilesBanner', () => ({
  RejectedFilesBanner: () => null,
}));

import DocumentsPage from '@/pages/DocumentsPage';
import { useVaultStore } from '@/stores/useVaultStore';
import { useDebounce } from '@/hooks/useDebounce';
import { deleteDocument, getDocumentStats, listDocuments } from '@/lib/api';
import type { Document, DocumentStatsResponse } from '@/lib/api';

function doc(id: string, status: string, chunks: number, size: number): Document {
  return {
    id,
    filename: `${id}.pdf`,
    size,
    created_at: '2026-01-01',
    metadata: { status, chunk_count: chunks },
  } as unknown as Document;
}

function setVault(activeVaultId: number | null, permission = 'admin') {
  vi.mocked(useVaultStore).mockReturnValue({
    activeVaultId,
    vaults: [{ id: 1, name: 'Vault 1', current_user_permission: permission }],
  } as ReturnType<typeof useVaultStore>);
}

/** The number a stat tile shows (its CardTitle beside its label). */
function tileValue(label: string): string {
  const description = screen.getByText(label, { selector: 'p' });
  return description.nextElementSibling?.textContent ?? '';
}

/** Ids of the rows the documents table actually renders. */
function tableRowIds(): string[] {
  return Array.from(document.querySelectorAll('table tbody tr a[href^="/documents/"]')).map(
    (a) => (a.getAttribute('href') ?? '').replace('/documents/', '')
  );
}

async function confirmDeleteOf(filename: string) {
  const link = await screen.findByRole('link', { name: filename }, { timeout: 10_000 });
  const row = link.closest('tr') as HTMLElement;
  await act(async () => {
    fireEvent.click(within(row).getByLabelText('Delete document'));
  });
  const dialog = await screen.findByRole('dialog', {}, { timeout: 10_000 });
  await act(async () => {
    fireEvent.click(within(dialog).getByRole('button', { name: /delete/i }));
  });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull(), { timeout: 5_000 });
}

describe('Issue #1166 DocumentsPage acceptance checks', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setVault(1);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  describe('AC2 — removing a document updates the stat tiles without a reload', () => {
    const A = doc('101', 'indexed', 3, 1000);
    const B = doc('102', 'indexed', 5, 2000);
    const BEFORE: DocumentStatsResponse = {
      total_documents: 2,
      total_chunks: 8,
      total_size_bytes: 3000,
      documents_by_status: { indexed: 2 },
    };
    const AFTER: DocumentStatsResponse = {
      total_documents: 1,
      total_chunks: 5,
      total_size_bytes: 2000,
      documents_by_status: { indexed: 1 },
    };

    function serverDeletes(statsAfter: () => Promise<DocumentStatsResponse>) {
      let deleted = false;
      vi.mocked(deleteDocument).mockImplementation(async () => {
        deleted = true;
      });
      vi.mocked(listDocuments).mockImplementation(async () =>
        deleted ? { documents: [B], total: 1 } : { documents: [A, B], total: 2 }
      );
      vi.mocked(getDocumentStats).mockImplementation(async () =>
        deleted ? statsAfter() : BEFORE
      );
    }

    it('tiles reflect the confirmed delete after the stats refetch', { timeout: 30_000 }, async () => {
      // Regression floor (green at base): the confirmed delete refetches stats.
      serverDeletes(async () => AFTER);
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tileValue('Total Documents')).toBe('2'));
      await confirmDeleteOf('101.pdf');
      await waitFor(() => expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101'), { timeout: 6_000 });
      await waitFor(() => expect(tileValue('Total Documents')).toBe('1'), { timeout: 6_000 });
      expect(tileValue('Indexed')).toBe('1');
      expect(tableRowIds()).toEqual(['102']);
    });

    it('tiles reflect the confirmed delete even when the stats refetch fails', { timeout: 30_000 }, async () => {
      serverDeletes(async () => {
        throw new Error('stats unavailable');
      });
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tileValue('Total Documents')).toBe('2'));
      await confirmDeleteOf('101.pdf');
      await waitFor(() => expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101'), { timeout: 6_000 });
      await waitFor(() => expect(tableRowIds()).toEqual(['102']), { timeout: 6_000 });
      // Discriminating: at base the tiles keep counting the deleted document
      // until a reload (the only update path is the failed refetch).
      await waitFor(() => expect(tileValue('Total Documents')).toBe('1'), { timeout: 3_000 });
      expect(tileValue('Total Chunks')).toBe('5');
      expect(tileValue('Total Size')).toBe('2000 bytes');
      expect(tileValue('Indexed')).toBe('1');
    });

    // Review F-012: a poll tick can commit post-delete stats while the delete
    // request is still in flight; the optimistic patch applied after the
    // server confirms must not subtract the document a second time.
    it('a poll that commits post-delete stats during the delete is not double-subtracted', { timeout: 30_000 }, async () => {
      const P = doc('101', 'processing', 0, 1000);
      let deleted = false;
      let responded = false;
      let confirmDelete: () => void = () => undefined;
      vi.mocked(deleteDocument).mockImplementation(
        () =>
          new Promise<void>((resolve) => {
            // The server deletes at once, but its response is held back.
            deleted = true;
            confirmDelete = () => {
              responded = true;
              resolve();
            };
          })
      );
      vi.mocked(listDocuments).mockImplementation(async () =>
        deleted ? { documents: [B], total: 1 } : { documents: [P, B], total: 2 }
      );
      vi.mocked(getDocumentStats).mockImplementation(async () => {
        // After the confirmation every stats read fails, so the final tile
        // value is the optimistic patch's, not a refetch's.
        if (responded) throw new Error('stats unavailable');
        return deleted
          ? AFTER
          : { ...BEFORE, documents_by_status: { indexed: 1, processing: 1 } };
      });
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tileValue('Total Documents')).toBe('2'));
      await confirmDeleteOf('101.pdf');
      await waitFor(() => expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101'), { timeout: 6_000 });
      // Sentinel: the in-flight poll (armed by the processing row) already
      // committed the server's post-delete stats.
      await waitFor(() => expect(tileValue('Total Documents')).toBe('1'), { timeout: 8_000 });
      const statsCallsBefore = vi.mocked(getDocumentStats).mock.calls.length;
      await act(async () => {
        confirmDelete();
      });
      // The post-confirm refetch ran (and failed) — the patch has settled.
      await waitFor(
        () => expect(vi.mocked(getDocumentStats).mock.calls.length).toBeGreaterThan(statsCallsBefore),
        { timeout: 6_000 }
      );
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 50));
      });
      // Discriminating: before the fix the patch subtracted the document
      // from the already post-delete stats (Total Documents 0).
      expect(tileValue('Total Documents')).toBe('1');
      expect(tileValue('Total Size')).toBe('2000 bytes');
      expect(tileValue('Indexed')).toBe('1');
    });
  });

  describe('AC3 — a stat tile filters the table to exactly what it counts', () => {
    const DOCS = [doc('1', 'indexed', 2, 10), doc('2', 'error', 0, 20), doc('3', 'indexed', 4, 30), doc('4', 'processing', 0, 40)];
    const STATS: DocumentStatsResponse = {
      total_documents: 4,
      total_chunks: 6,
      total_size_bytes: 100,
      documents_by_status: { indexed: 2, error: 1, processing: 1 },
    };

    beforeEach(() => {
      // The list route filters by exact files.status and by search, as the
      // backend does (documents.py list_documents).
      vi.mocked(listDocuments).mockImplementation(async (options = {}) => {
        let rows = DOCS;
        if (options.status) rows = rows.filter((d) => d.metadata?.status === options.status);
        if (options.search) rows = rows.filter((d) => d.filename.includes(options.search as string));
        return { documents: rows, total: rows.length };
      });
      vi.mocked(getDocumentStats).mockResolvedValue(STATS);
    });

    it('the Indexed tile is a pressed toggle that shows exactly the indexed rows', { timeout: 30_000 }, async () => {
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      const indexedTile = screen.getByRole('button', { name: /^Indexed/ });
      const allTile = screen.getByRole('button', { name: /^Total Documents/ });
      expect(indexedTile).toHaveAttribute('aria-pressed', 'false');
      expect(allTile).toHaveAttribute('aria-pressed', 'true');

      await act(async () => {
        fireEvent.click(indexedTile);
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '3']));
      expect(indexedTile).toHaveAttribute('aria-pressed', 'true');
      expect(allTile).toHaveAttribute('aria-pressed', 'false');
      // Tile count == actual filtered row ids.
      expect(Number(tileValue('Indexed'))).toBe(tableRowIds().length);
      expect(vi.mocked(listDocuments)).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'indexed' }));

      await act(async () => {
        fireEvent.click(allTile);
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '2', '3', '4']));
      expect(Number(tileValue('Total Documents'))).toBe(tableRowIds().length);
      expect(allTile).toHaveAttribute('aria-pressed', 'true');
    });

    it('is keyboard operable and drops a search the tile count does not reflect', { timeout: 30_000 }, async () => {
      const user = userEvent.setup();
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      // Narrow the table with a search first: "3.pdf" matches one row.
      fireEvent.change(screen.getByPlaceholderText('Search documents and metadata...'), {
        target: { value: '3.pdf' },
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['3']));

      const indexedTile = screen.getByRole('button', { name: /^Indexed/ });
      indexedTile.focus();
      expect(indexedTile).toHaveFocus();
      await user.keyboard('{Enter}');
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '3']));
      expect(Number(tileValue('Indexed'))).toBe(tableRowIds().length);
      expect(screen.getByPlaceholderText('Search documents and metadata...')).toHaveValue('');
      expect(indexedTile).toHaveAttribute('aria-pressed', 'true');
    });
  });

  // Review F5 + maintainer extra X4: tiles stay truthful when other filters
  // narrow the table, a cleared search applies at once, a status filter
  // still picks up finishing ingests, and Processing / Failed tiles filter to
  // exactly what they count.
  describe('AC3 follow-up — tile state is exact (review F5, X4)', () => {
    const DOCS = [doc('1', 'indexed', 2, 10), doc('2', 'error', 0, 20), doc('3', 'indexed', 4, 30), doc('4', 'processing', 0, 40)];
    const STATS: DocumentStatsResponse = {
      total_documents: 4,
      total_chunks: 6,
      total_size_bytes: 100,
      documents_by_status: { indexed: 2, error: 1, processing: 1 },
    };
    let rowsNow: Document[];
    let statsNow: DocumentStatsResponse;

    beforeEach(() => {
      // Undo a lagging-debounce override from an earlier test.
      vi.mocked(useDebounce).mockImplementation(<T,>(value: T) => [value, false] as [T, boolean]);
      rowsNow = DOCS;
      statsNow = STATS;
      vi.mocked(listDocuments).mockImplementation(async (options = {}) => {
        let rows = rowsNow;
        if (options.status) rows = rows.filter((d) => d.metadata?.status === options.status);
        if (options.search) rows = rows.filter((d) => d.filename.includes(options.search as string));
        return { documents: rows, total: rows.length };
      });
      vi.mocked(getDocumentStats).mockImplementation(async () => statsNow);
    });

    const searchBox = () => screen.getByPlaceholderText('Search documents and metadata...');

    it('no tile claims to be pressed while a search narrows the table', { timeout: 30_000 }, async () => {
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      const allTile = screen.getByRole('button', { name: /^Total Documents/ });
      const indexedTile = screen.getByRole('button', { name: /^Indexed/ });
      expect(allTile).toHaveAttribute('aria-pressed', 'true');

      fireEvent.change(searchBox(), { target: { value: '3.pdf' } });
      await waitFor(() => expect(tableRowIds()).toEqual(['3']));
      // "Show all documents" is not what the table shows.
      expect(allTile).toHaveAttribute('aria-pressed', 'false');

      // Tile first, then a search: the tile no longer claims exactness and
      // the status filter is released with it (no hidden filter remains).
      await act(async () => {
        fireEvent.click(indexedTile);
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '3']));
      expect(indexedTile).toHaveAttribute('aria-pressed', 'true');
      fireEvent.change(searchBox(), { target: { value: '2.pdf' } });
      await waitFor(() => expect(tableRowIds()).toEqual(['2']));
      expect(indexedTile).toHaveAttribute('aria-pressed', 'false');
      expect(allTile).toHaveAttribute('aria-pressed', 'false');
      expect(vi.mocked(listDocuments)).toHaveBeenLastCalledWith(
        expect.not.objectContaining({ status: 'indexed' })
      );
    });

    it('activating a tile applies the cleared search immediately, not after the debounce', { timeout: 30_000 }, async () => {
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      fireEvent.change(searchBox(), { target: { value: '3.pdf' } });
      await waitFor(() => expect(tableRowIds()).toEqual(['3']));

      // From here the debounced value lags: it still holds the old search.
      vi.mocked(useDebounce).mockImplementation(() => ['3.pdf', true]);
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /^Indexed/ }));
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '3']));
      for (const [options] of vi.mocked(listDocuments).mock.calls.filter(
        ([options]) => options?.status === 'indexed'
      )) {
        expect(options?.search).toBeUndefined();
      }
    });

    it('with a status filter hiding in-flight rows, polling still picks up a finished ingest', { timeout: 30_000 }, async () => {
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /^Indexed/ }));
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '3']));

      // Document 4 finishes server-side; nothing in the filtered table is
      // processing, but the stats still count one in-flight document.
      rowsNow = [DOCS[0], DOCS[1], DOCS[2], doc('4', 'indexed', 1, 40)];
      const callsBefore = vi.mocked(listDocuments).mock.calls.length;
      await waitFor(() => expect(tableRowIds()).toEqual(['1', '3', '4']), { timeout: 8_000 });
      expect(vi.mocked(listDocuments).mock.calls.length).toBeGreaterThan(callsBefore);
      expect(vi.mocked(listDocuments)).toHaveBeenLastCalledWith(expect.objectContaining({ status: 'indexed' }));
    });

    it.each([
      ['Processing', 'processing', ['4']],
      ['Failed', 'error', ['2']],
    ])('the %s tile filters to exactly the rows it counts', { timeout: 30_000 }, async (label, status, ids) => {
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      const tile = screen.getByRole('button', { name: new RegExp(`^${label}`) });
      expect(tile).toHaveAttribute('aria-pressed', 'false');
      await act(async () => {
        fireEvent.click(tile);
      });
      await waitFor(() => expect(tableRowIds()).toEqual(ids));
      expect(tile).toHaveAttribute('aria-pressed', 'true');
      expect(Number(tileValue(label))).toBe(tableRowIds().length);
      expect(vi.mocked(listDocuments)).toHaveBeenLastCalledWith(expect.objectContaining({ status }));
      // Toggle off: back to every document.
      await act(async () => {
        fireEvent.click(tile);
      });
      await waitFor(() => expect(tableRowIds()).toHaveLength(4));
      expect(tile).toHaveAttribute('aria-pressed', 'false');
    });
  });

  // Review F6: the optimistic stats reconciliation uses the document's
  // status when the server confirms the delete, not the dialog-open snapshot.
  describe('AC2 follow-up — reconciliation uses the current status (review F6)', () => {
    it('a document that finished indexing while the dialog was open is removed from Indexed', { timeout: 30_000 }, async () => {
      let finished = false;
      let deleted = false;
      vi.mocked(deleteDocument).mockImplementation(async () => {
        deleted = true;
      });
      vi.mocked(listDocuments).mockImplementation(async () => {
        if (deleted) return { documents: [doc('102', 'indexed', 5, 2000)], total: 1 };
        return {
          documents: [doc('101', finished ? 'indexed' : 'processing', 3, 1000), doc('102', 'indexed', 5, 2000)],
          total: 2,
        };
      });
      vi.mocked(getDocumentStats).mockImplementation(async () => {
        if (deleted) throw new Error('stats unavailable');
        return {
          total_documents: 2,
          total_chunks: 8,
          total_size_bytes: 3000,
          documents_by_status: finished ? { indexed: 2 } : { indexed: 1, processing: 1 },
        };
      });
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tileValue('Processing')).toBe('1'));

      const link = await screen.findByRole('link', { name: '101.pdf' }, { timeout: 10_000 });
      await act(async () => {
        fireEvent.click(within(link.closest('tr') as HTMLElement).getByLabelText('Delete document'));
      });
      const dialog = await screen.findByRole('dialog', {}, { timeout: 10_000 });
      // While the dialog is open the ingest finishes and the poll sees it.
      finished = true;
      await waitFor(() => expect(tileValue('Indexed')).toBe('2'), { timeout: 8_000 });
      await act(async () => {
        fireEvent.click(within(dialog).getByRole('button', { name: /delete/i }));
      });
      await waitFor(() => expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101'), { timeout: 6_000 });
      await waitFor(() => expect(tileValue('Total Documents')).toBe('1'), { timeout: 6_000 });
      expect(tileValue('Indexed')).toBe('1');
    });
  });

  describe('AC4 — no single vault selected', () => {
    it('states that a vault must be selected to upload or compile, never a write-access message', { timeout: 30_000 }, async () => {
      setVault(null);
      // All-vaults view: the list still returns rows, so the compile
      // affordance renders too.
      vi.mocked(listDocuments).mockResolvedValue({ documents: [doc('7', 'indexed', 1, 10)], total: 1 });
      vi.mocked(getDocumentStats).mockResolvedValue({
        total_documents: 1,
        total_chunks: 1,
        total_size_bytes: 10,
        documents_by_status: { indexed: 1 },
      });
      await act(async () => {
        render(<DocumentsPage />);
      });
      await waitFor(() => expect(tableRowIds()).toEqual(['7']));

      expect(screen.getAllByText(/select a vault to upload or compile documents/i).length).toBeGreaterThan(0);
      const compile = screen.getByRole('button', { name: 'Compile' });
      expect(compile).toBeDisabled();
      expect(compile).toHaveAttribute('title', 'Select a vault to compile the wiki');

      const text = document.body.textContent ?? '';
      const titles = Array.from(document.querySelectorAll('[title]')).map((el) => el.getAttribute('title') ?? '');
      for (const surface of [text, ...titles]) {
        expect(surface).not.toMatch(/writable vault|write access/i);
      }
    });
  });
});
