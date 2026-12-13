import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import MemoryPage from '@/pages/MemoryPage';
import { toast } from 'sonner';

// Hoisted mock functions
const mockFetchVaults = vi.hoisted(() => vi.fn());
const mockSetActiveVault = vi.hoisted(() => vi.fn());
const mockUseMemorySearch = vi.hoisted(() => vi.fn());
const mockUseMemoryCrud = vi.hoisted(() => vi.fn());
const mockUpdateMemory = vi.hoisted(() => vi.fn());
const mockPromoteMemoryToWiki = vi.hoisted(() => vi.fn());
const mockBatchMemoryWikiStatus = vi.hoisted(() => vi.fn());
const mockGetCategoryFromMetadata = vi.hoisted(() => vi.fn());

// Mock useVaultStore — active vault selected so MemoryPageContent renders.
vi.mock('@/stores/useVaultStore', () => ({
  useVaultStore: Object.assign(vi.fn((selector) => {
    const state = {
      activeVaultId: 1,
      vaults: [{ id: 1, name: 'My Vault' }],
      loading: false,
      error: null,
      fetchVaults: mockFetchVaults,
      setActiveVault: mockSetActiveVault,
    };
    if (typeof selector === 'function') {
      return selector(state);
    }
    return state;
  }), {
    getState: vi.fn(() => ({
      activeVaultId: 1,
      vaults: [{ id: 1, name: 'My Vault' }],
      fetchVaults: mockFetchVaults,
      setActiveVault: mockSetActiveVault,
    })),
  }),
}));

// Mock useMemorySearch
vi.mock('@/hooks/useMemorySearch', () => ({
  useMemorySearch: mockUseMemorySearch,
}));

// Mock useMemoryCrud
vi.mock('@/hooks/useMemoryCrud', () => ({
  useMemoryCrud: mockUseMemoryCrud,
  getCategoryFromMetadata: mockGetCategoryFromMetadata,
  getTagsFromMetadata: vi.fn(() => []),
  getSourceFromMetadata: vi.fn(() => ''),
  MAX_MEMORY_CONTENT_LENGTH: 10000,
}));

// Mock @/lib/api
vi.mock('@/lib/api', () => ({
  updateMemory: mockUpdateMemory,
  promoteMemoryToWiki: mockPromoteMemoryToWiki,
  getMemoryWikiStatus: vi.fn(),
  batchMemoryWikiStatus: mockBatchMemoryWikiStatus,
}));

// Mock sonner toast
vi.mock('sonner', () => ({
  toast: {
    success: vi.fn(),
    error: vi.fn(),
  },
}));

// Mock UI components
vi.mock('@/components/ui/card', () => ({
  Card: ({ children }: { children: React.ReactNode }) => <div data-testid="card">{children}</div>,
  CardContent: ({ children }: { children: React.ReactNode }) => <div data-testid="card-content">{children}</div>,
  CardHeader: ({ children }: { children: React.ReactNode }) => <div data-testid="card-header">{children}</div>,
  CardTitle: ({ children }: { children: React.ReactNode }) => <h3>{children}</h3>,
  CardDescription: ({ children }: { children: React.ReactNode }) => <p>{children}</p>,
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

vi.mock('@/components/ui/skeleton', () => ({
  Skeleton: ({ className }: { className?: string }) => <div data-testid="skeleton" className={className} />,
}));

vi.mock('@/components/ui/dialog', () => ({
  Dialog: ({ open, children }: { open?: boolean; children: React.ReactNode }) => open ? <div data-testid="dialog">{children}</div> : null,
  DialogContent: ({ children }: { children: React.ReactNode }) => <div data-testid="dialog-content">{children}</div>,
  DialogHeader: ({ children }: { children: React.ReactNode }) => <div data-testid="dialog-header">{children}</div>,
  DialogTitle: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DialogDescription: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  DialogFooter: ({ children }: { children: React.ReactNode }) => <div data-testid="dialog-footer">{children}</div>,
}));

vi.mock('@/components/ui/textarea', () => ({
  Textarea: (props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) => <textarea {...props} />,
}));

vi.mock('@/components/ui/label', () => ({
  Label: ({ children, ...props }: React.LabelHTMLAttributes<HTMLLabelElement>) => <label {...props}>{children}</label>,
}));

vi.mock('@/components/EmptyState', () => ({
  EmptyState: ({ title, description }: { title: string; description?: string }) => (
    <div data-testid="empty-state" role="status">
      <p data-testid="empty-state-title">{title}</p>
      {description && <p data-testid="empty-state-description">{description}</p>}
    </div>
  ),
}));

vi.mock('@/components/vault/VaultSelector', () => ({
  VaultSelector: () => <div data-testid="vault-selector">VaultSelector</div>,
}));

vi.mock('@/components/layout/PageTitleHeader', () => ({
  PageTitleHeader: ({ title, description, actions, before, srOnly, id }: any) =>
    srOnly ? (
      <h1 id={id} className="sr-only">{title}</h1>
    ) : (
      <div data-testid="page-title">
        {before}
        <div>
          <h1 id={id}>{title}</h1>
          {description ?? null}
        </div>
        {actions ?? null}
      </div>
    ),
}));

// Lucide icons
vi.mock('lucide-react', () => ({
  Brain: () => <div data-testid="brain-icon">Brain</div>,
  Plus: () => <div data-testid="plus-icon">Plus</div>,
  Search: () => <div data-testid="search-icon">Search</div>,
  Trash2: () => <div data-testid="trash-icon">Trash2</div>,
  Pencil: () => <div data-testid="pencil-icon">Pencil</div>,
  Loader2: () => <div data-testid="loader-icon">Loader2</div>,
  BookOpen: () => <div data-testid="book-icon">BookOpen</div>,
}));


vi.mock('react-router-dom', () => ({
  Link: ({ to, children, ...props }: any) => <a href={to} {...props}>{children}</a>,
}));

describe('MemoryPage wiki promotion feedback', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockFetchVaults.mockResolvedValue(undefined);
    mockSetActiveVault.mockReset();
    mockUpdateMemory.mockResolvedValue({ id: '1' });
    mockPromoteMemoryToWiki.mockReset();
    mockBatchMemoryWikiStatus.mockReset();
    mockBatchMemoryWikiStatus.mockResolvedValue({});
    mockGetCategoryFromMetadata.mockReturnValue('work');
    mockUseMemorySearch.mockReturnValue({
      memories: [{ id: '1', content: 'promotion target', metadata: { category: 'work' } }],
      searchQuery: '', setSearchQuery: vi.fn(), loading: false, handleSearch: vi.fn(),
    });
    mockUseMemoryCrud.mockReturnValue({
      isAddDialogOpen: false, setIsAddDialogOpen: vi.fn(),
      newMemory: { content: '', category: '', tags: '', source: '' }, setNewMemory: vi.fn(),
      isSubmitting: false, isDeleting: null, contentError: '', handleContentChange: vi.fn(),
      handleAddMemory: vi.fn(), handleKeyDown: vi.fn(), handleDeleteMemory: vi.fn(),
    });
  });

  it('refreshes status after a duplicate 409 and shows the existing linked page and readable error', async () => {
    mockPromoteMemoryToWiki.mockRejectedValue(Object.assign(new Error('Memory has already been promoted'), { status: 409 }));
    mockBatchMemoryWikiStatus
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({
        '1': { memory_id: 1, wiki_status: 'promoted', promotion_needs_review: false,
          claims_count: 1, active_claims: 1, stale_claims: 0,
          linked_pages: [{ id: 27, slug: 'existing-page', title: 'Existing Wiki page', page_type: 'topic', status: 'published' }],
          latest_job: null, job_count: 1 },
      });

    render(<MemoryPage />);
    fireEvent.click(screen.getByRole('button', { name: 'Promote to Wiki' }));

    await waitFor(() => expect(mockBatchMemoryWikiStatus).toHaveBeenCalledTimes(2));
    expect(toast.error).toHaveBeenCalledWith('Memory has already been promoted');
    expect(await screen.findByRole('link', { name: 'Existing Wiki page' })).toHaveAttribute('href', '/wiki?page=27');
  });

  it('explains a review-required promotion without exposing or inventing a page link', async () => {
    mockBatchMemoryWikiStatus.mockResolvedValue({
      '1': { memory_id: 1, wiki_status: 'not_promoted', promotion_needs_review: true,
        claims_count: 1, active_claims: 0, stale_claims: 0, linked_pages: [],
        latest_job: null, job_count: 0 },
    });
    render(<MemoryPage />);
    expect(await screen.findByText('An existing promotion needs administrator review before it can be linked.')).toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });
});
