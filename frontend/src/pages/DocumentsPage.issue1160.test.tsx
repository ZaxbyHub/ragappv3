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
