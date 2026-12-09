// frontend/src/pages/DocumentsPage.issue1160.test.tsx
//
// Issue #1160 AC1 (DISCRIMINATING): when the user confirms a document
// delete, nothing may say the document is deleted until the server has
// confirmed it. Exercised for a DELAYED delete (the request is held open), a
// REJECTED delete (the row must come back and the failure must be reported)
// and a COMPLETED delete (success is reported only after the server answers).
// At base the confirm itself toasts "Document deleted" before any request.
//
// Harness: the DocumentsPage.issue1166.test.tsx mocks (k766 lineage).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render as rtlRender, fireEvent, act, waitFor, screen, within } from '@testing-library/react';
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
import { toast } from 'sonner';
import { deleteDocument, getDocumentStats, listDocuments } from '@/lib/api';
import type { Document } from '@/lib/api';

const A = {
  id: '101',
  filename: 'contract.pdf',
  size: 1000,
  created_at: '2026-01-01',
  metadata: { status: 'indexed', chunk_count: 3 },
} as unknown as Document;

/** Every user-facing toast text so far (title + description). */
function toastTexts(): string[] {
  const fns = [toast, toast.success, toast.error, toast.info, toast.warning] as unknown as Array<{
    mock: { calls: unknown[][] };
  }>;
  return fns.flatMap((fn) =>
    fn.mock.calls.flatMap(([title, options]) => [
      typeof title === 'string' ? title : '',
      typeof (options as { description?: unknown } | undefined)?.description === 'string'
        ? ((options as { description: string }).description)
        : '',
    ])
  );
}

/** An affirmative "deleted" claim ("was not deleted" is not one). */
const DELETED_CLAIM = /(?<!not )\bdeleted\b/i;

function claimsDeleted(): string[] {
  return toastTexts().filter((text) => DELETED_CLAIM.test(text));
}

function rowLink() {
  return screen.queryByRole('link', { name: 'contract.pdf' });
}

async function confirmDelete() {
  const link = await screen.findByRole('link', { name: 'contract.pdf' }, { timeout: 10_000 });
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

describe('Issue #1160 AC1 — a document delete is not reported before the server confirms it', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useVaultStore).mockReturnValue({
      activeVaultId: 1,
      vaults: [{ id: 1, name: 'Vault 1', current_user_permission: 'admin' }],
    } as ReturnType<typeof useVaultStore>);
    vi.mocked(listDocuments).mockResolvedValue({ documents: [A], total: 1 });
    vi.mocked(getDocumentStats).mockResolvedValue({
      total_documents: 1,
      total_chunks: 3,
      total_size_bytes: 1000,
      documents_by_status: { indexed: 1 },
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('delayed then completed: silent about success until the server answers, then reports it', { timeout: 30_000 }, async () => {
    let resolveDelete!: () => void;
    vi.mocked(deleteDocument).mockImplementation(
      () => new Promise<void>((resolve) => { resolveDelete = resolve; })
    );
    await act(async () => {
      render(<DocumentsPage />);
    });
    await confirmDelete();

    // Confirmed, request not yet sent (undo window): no success claim.
    expect(claimsDeleted()).toEqual([]);

    // The request goes out when the undo window closes — and is held open.
    await waitFor(() => expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101'), { timeout: 6_000 });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(claimsDeleted()).toEqual([]);

    // Server confirms: now (and only now) success is reported.
    vi.mocked(listDocuments).mockResolvedValue({ documents: [], total: 0 });
    await act(async () => {
      resolveDelete();
    });
    await waitFor(() => expect(claimsDeleted().length).toBeGreaterThan(0));
    expect(vi.mocked(toast.success)).toHaveBeenCalledWith(expect.stringMatching(DELETED_CLAIM), expect.anything());
    expect(vi.mocked(toast.error)).not.toHaveBeenCalled();
    expect(rowLink()).toBeNull();
  });

  it('rejected: never claims success, restores the row and reports the failure', { timeout: 30_000 }, async () => {
    vi.mocked(deleteDocument).mockRejectedValue(new Error('Request failed with status code 500'));
    await act(async () => {
      render(<DocumentsPage />);
    });
    await confirmDelete();
    expect(claimsDeleted()).toEqual([]);

    await waitFor(() => expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101'), { timeout: 6_000 });
    await waitFor(() => expect(vi.mocked(toast.error)).toHaveBeenCalled(), { timeout: 6_000 });
    expect(String(vi.mocked(toast.error).mock.calls[0][0])).toMatch(/failed to delete/i);
    // The row is back: the document still exists.
    await waitFor(() => expect(rowLink()).not.toBeNull());
    expect(claimsDeleted()).toEqual([]);
  });
});

// Review finding F1: a teardown flush (SPA unmount, before-logout) SENDS the
// DELETE during the undo window. Undo must then never be offered or silently
// "succeed": the toast is updated in place (no Undo action) to say the delete
// was sent, then completed; an Undo click racing the update says it was sent.
describe('Issue #1160 AC1 — a flushed delete never offers a silent Undo', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useVaultStore).mockReturnValue({
      activeVaultId: 1,
      vaults: [{ id: 1, name: 'Vault 1', current_user_permission: 'admin' }],
    } as ReturnType<typeof useVaultStore>);
    vi.mocked(listDocuments).mockResolvedValue({ documents: [A], total: 1 });
    vi.mocked(getDocumentStats).mockResolvedValue({
      total_documents: 1,
      total_chunks: 3,
      total_size_bytes: 1000,
      documents_by_status: { indexed: 1 },
    });
    vi.mocked(deleteDocument).mockResolvedValue(undefined);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  /** The undo-window toast call: [title, options] with its toast id. */
  function undoToast() {
    const call = vi.mocked(toast).mock.calls.find(
      ([, options]) => (options as { action?: unknown } | undefined)?.action != null
    );
    expect(call).toBeDefined();
    return call as unknown as [string, { id?: string | number; action: { onClick: () => void } }];
  }

  /** Every toast update addressed to `id` (any toast variant). */
  function updatesFor(id: unknown) {
    const fns = [toast, toast.success, toast.error, toast.info] as unknown as Array<{
      mock: { calls: unknown[][] };
    }>;
    return fns.flatMap((fn) =>
      fn.mock.calls.filter(([, options]) => (options as { id?: unknown } | undefined)?.id === id)
    ) as Array<[string, { description?: string; action?: unknown }]>;
  }

  for (const flush of ['unmount', 'before-logout'] as const) {
    it(`${flush} flush: the toast drops Undo, says the delete was sent, then that it completed`, { timeout: 30_000 }, async () => {
      let view!: ReturnType<typeof render>;
      await act(async () => {
        view = render(<DocumentsPage />);
      });
      // toast() returns the id sonner assigns; the page must address its
      // in-place updates by that id.
      vi.mocked(toast).mockReturnValue('t-1' as unknown as ReturnType<typeof toast>);
      await confirmDelete();
      const [, undoOptions] = undoToast();
      const toastId = 't-1';

      await act(async () => {
        if (flush === 'unmount') view.unmount();
        else fireEvent(window, new Event('ragapp:before-logout'));
        await new Promise((r) => setTimeout(r, 20));
      });
      expect(vi.mocked(deleteDocument)).toHaveBeenCalledTimes(1);

      const updates = updatesFor(toastId);
      // The toast was updated in place to a no-Undo "sent" state ...
      const sent = updates.find(([title, opts]) => /sent/i.test(`${title} ${opts.description ?? ''}`));
      expect(sent).toBeDefined();
      expect(sent![1].action).toBeUndefined();
      // ... and then to the server-confirmed outcome.
      expect(vi.mocked(toast.success)).toHaveBeenCalledWith(
        'Deleted "contract.pdf"',
        expect.objectContaining({ id: toastId })
      );

      // A racing Undo click must not pretend to undo: it says it was sent.
      vi.mocked(toast.dismiss).mockClear();
      await act(async () => {
        undoOptions.action.onClick();
      });
      expect(vi.mocked(toast.info)).toHaveBeenCalledWith(expect.stringMatching(/already sent/i));
      await act(async () => {
        await new Promise((r) => setTimeout(r, 3_300));
      });
      // Exactly one DELETE: neither Undo nor the old timer re-sent it.
      expect(vi.mocked(deleteDocument)).toHaveBeenCalledTimes(1);
    });
  }

  // Critic NEW-1: a pagehide flush marks the toast "sent" with no expiry; the
  // bfcache replay must settle that same toast, or it lingers forever.
  async function pagehideThenRestore() {
    await act(async () => {
      render(<DocumentsPage />);
    });
    vi.mocked(toast).mockReturnValue('t-1' as unknown as ReturnType<typeof toast>);
    await confirmDelete();
    await act(async () => {
      fireEvent(window, new Event('pagehide'));
    });
    expect(updatesFor('t-1').some(([, o]) => /sent/i.test(o.description ?? ''))).toBe(true);
    await act(async () => {
      const show = new Event('pageshow') as PageTransitionEvent;
      Object.defineProperty(show, 'persisted', { value: true });
      fireEvent(window, show);
      await new Promise((r) => setTimeout(r, 20));
    });
  }

  for (const outcome of ['ok', '404'] as const) {
    it(`pagehide then bfcache restore (${outcome}): the sent toast resolves to Deleted by id`, { timeout: 30_000 }, async () => {
      if (outcome === '404') {
        vi.mocked(deleteDocument).mockRejectedValue(Object.assign(new Error('gone'), { status: 404 }));
      }
      await pagehideThenRestore();
      expect(vi.mocked(deleteDocument)).toHaveBeenCalledWith('101');
      expect(vi.mocked(toast.success)).toHaveBeenCalledWith(
        'Deleted "contract.pdf"',
        expect.objectContaining({ id: 't-1', duration: 4000 })
      );
    });
  }

  it('pagehide then bfcache restore (failure): the sent toast is dismissed and the failure reported', { timeout: 30_000 }, async () => {
    vi.mocked(deleteDocument).mockRejectedValue(Object.assign(new Error('boom'), { status: 500 }));
    await pagehideThenRestore();
    expect(vi.mocked(toast.dismiss)).toHaveBeenCalledWith('t-1');
    expect(vi.mocked(toast.error)).toHaveBeenCalledWith(
      'Failed to delete document',
      expect.objectContaining({ id: 'delete-flush-failure' })
    );
  });
});
