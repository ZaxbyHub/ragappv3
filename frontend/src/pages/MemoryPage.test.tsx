import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor, act } from '@testing-library/react';
import '@testing-library/jest-dom';
import MemoryPage from '@/pages/MemoryPage';
import { MemoryRouter } from 'react-router-dom';
import type { ReactNode } from 'react';

// Hoisted mock functions
const mockFetchVaults = vi.hoisted(() => vi.fn());
const mockSetActiveVault = vi.hoisted(() => vi.fn());
const mockUseMemorySearch = vi.hoisted(() => vi.fn());
const mockUseMemoryCrud = vi.hoisted(() => vi.fn());
const mockUpdateMemory = vi.hoisted(() => vi.fn());
const mockPromoteMemoryToWiki = vi.hoisted(() => vi.fn());
const mockGetMemoryWikiStatus = vi.hoisted(() => vi.fn());
const mockBatchMemoryWikiStatus = vi.hoisted(() => vi.fn());

// Mock useVaultStore
vi.mock('@/stores/useVaultStore', () => ({
  useVaultStore: Object.assign(vi.fn((selector) => {
    const state = {
      activeVaultId: null,
      vaults: [],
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
      activeVaultId: null,
      vaults: [],
      fetchVaults: mockFetchVaults,
      setActiveVault: mockSetActiveVault,
    })),
    subscribe: vi.fn(() => () => {}),
  }),
}));

// Mock useMemorySearch
vi.mock('@/hooks/useMemorySearch', () => ({
  useMemorySearch: mockUseMemorySearch,
}));

// Mock useMemoryCrud — the HOOK only; the metadata helpers stay REAL
// (#745 AC12: the edit-prefill path must run the product's own
// getCategoryFromMetadata/getTagsFromMetadata/getSourceFromMetadata so the
// asserted payload reflects the real prefill + trim + explicit-null flow).
vi.mock('@/hooks/useMemoryCrud', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useMemoryCrud')>();
  return {
    ...actual,
    useMemoryCrud: mockUseMemoryCrud,
  };
});

// Mock @/lib/api
vi.mock('@/lib/api', () => ({
  updateMemory: mockUpdateMemory,
  promoteMemoryToWiki: mockPromoteMemoryToWiki,
  getMemoryWikiStatus: mockGetMemoryWikiStatus,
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

// Action-aware EmptyState mock (issue #781): the real component accepts
// `action?: ReactNode | EmptyStateAction` and renders ReactNode actions
// as-is — the null-vault branch now passes <VaultGate /> through it.
vi.mock('@/components/EmptyState', () => ({
  EmptyState: ({
    title,
    description,
    action,
  }: {
    title: string;
    description?: string;
    action?: { label: string; onClick: () => void } | React.ReactNode;
  }) => {
    const isActionObject = (a: unknown): a is { label: string; onClick: () => void } =>
      typeof a === 'object' && a !== null && 'label' in a && 'onClick' in a;
    return (
      <div data-testid="empty-state" role="status">
        <p data-testid="empty-state-title">{title}</p>
        {description && <p data-testid="empty-state-description">{description}</p>}
        {action &&
          (isActionObject(action) ? (
            <button onClick={action.onClick}>{action.label}</button>
          ) : (
            action
          ))}
      </div>
    );
  },
}));

vi.mock('@/components/vault/VaultSelector', () => ({
  VaultSelector: () => <div data-testid="vault-selector">VaultSelector</div>,
}));

vi.mock('@/components/layout/PageTitleHeader', () => ({
  PageTitleHeader: ({
    title,
    actions,
  }: {
    title: string;
    actions?: ReactNode;
  }) => (
    <div data-testid="page-title">
      {title}
      {actions}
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

describe('MemoryPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockFetchVaults.mockReset();
    mockFetchVaults.mockResolvedValue(undefined);
    mockSetActiveVault.mockReset();
    mockUpdateMemory.mockReset();
    mockPromoteMemoryToWiki.mockReset();
    mockGetMemoryWikiStatus.mockReset();
    mockBatchMemoryWikiStatus.mockReset();
    mockBatchMemoryWikiStatus.mockResolvedValue({});

    // Default useMemorySearch return value
    mockUseMemorySearch.mockReturnValue({
      memories: [],
      searchQuery: '',
      setSearchQuery: vi.fn(),
      loading: false,
      handleSearch: vi.fn(),
    });

    // Default useMemoryCrud return value
    mockUseMemoryCrud.mockReturnValue({
      isAddDialogOpen: false,
      setIsAddDialogOpen: vi.fn(),
      newMemory: { content: '', category: '', tags: '', source: '' },
      setNewMemory: vi.fn(),
      isSubmitting: false,
      isDeleting: null,
      contentError: '',
      handleContentChange: vi.fn(),
      handleAddMemory: vi.fn(),
      handleKeyDown: vi.fn(),
      handleDeleteMemory: vi.fn(),
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });


  it("restores the linked wiki page from batch status after a fresh mount when the page has zero claims", async () => {
    const { useVaultStore } = await import("@/stores/useVaultStore");
    vi.mocked(useVaultStore).mockImplementation((selector: any) => {
      const state = {
        activeVaultId: 1,
        vaults: [{ id: 1, name: "My Vault" }],
        loading: false,
        error: null,
        fetchVaults: mockFetchVaults,
        setActiveVault: mockSetActiveVault,
        getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
      };
      return typeof selector === "function" ? selector(state) : state;
    });
    mockUseMemorySearch.mockReturnValue({
      memories: [{ id: "1", content: "Procedure memory", metadata: {} }],
      searchQuery: "",
      setSearchQuery: vi.fn(),
      loading: false,
      handleSearch: vi.fn(),
    });
    mockBatchMemoryWikiStatus.mockResolvedValue({
      "1": {
        memory_id: 1,
        wiki_status: "promoted",
        claims_count: 0,
        active_claims: 0,
        stale_claims: 0,
        linked_pages: [{ id: 42, slug: "procedure-page", title: "Procedure page", page_type: "procedure", status: "active" }],
        latest_job: null,
        job_count: 0,
      },
    });

    const renderPage = () => render(<MemoryRouter><MemoryPage /></MemoryRouter>);
    const firstMount = renderPage();
    const firstLink = await screen.findByRole("link", { name: "Procedure page" });
    expect(firstLink).toHaveAttribute("href", "/wiki?page=42");
    firstMount.unmount();

    // A fresh page instance re-fetches batch status; the association survives reload.
    const secondMount = renderPage();
    const reloadedLink = await screen.findByRole("link", { name: "Procedure page" });
    expect(reloadedLink).toHaveAttribute("href", "/wiki?page=42");
    expect(mockBatchMemoryWikiStatus).toHaveBeenCalledWith([1], 1);
    secondMount.unmount();
  });

  // Task 2.3: Verify EmptyState is rendered and NO API calls when activeVaultId is null
  describe('when activeVaultId is null', () => {
    it('renders EmptyState with correct title', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: null,
          vaults: [],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(screen.getByTestId('empty-state-title')).toBeInTheDocument();
        expect(screen.getByTestId('empty-state-title')).toHaveTextContent('Select a vault');
      });
    });

    it('renders EmptyState with correct description', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: null,
          vaults: [],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(screen.getByTestId('empty-state-description')).toHaveTextContent(
          'Choose a vault from the vault selector to view its memories.'
        );
      });
    });

    it('does NOT render MemoryPageContent when activeVaultId is null', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: null,
          vaults: [],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      // Issue #781: the null branch renders the vault-gate selector its copy
      // names (via VaultGate) — but MemoryPageContent itself still must not
      // mount, so its affordances stay absent.
      expect(screen.getByTestId('vault-selector')).toBeInTheDocument();
      expect(screen.queryByText('Add Memory')).not.toBeInTheDocument();
    });

    it('does NOT call useMemorySearch when activeVaultId is null', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: null,
          vaults: [],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemorySearch.mockClear();

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      // useMemorySearch should never be called because MemoryPageContent is not rendered
      expect(mockUseMemorySearch).not.toHaveBeenCalled();
    });

    it('does NOT call useMemoryCrud when activeVaultId is null', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: null,
          vaults: [],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemoryCrud.mockClear();

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      // useMemoryCrud should never be called because MemoryPageContent is not rendered
      expect(mockUseMemoryCrud).not.toHaveBeenCalled();
    });
  });

  // Task 2.3: Verify MemoryPageContent renders normally when a vault IS selected
  describe('when a vault is selected (activeVaultId is not null)', () => {
    it('renders MemoryPageContent with vault selector and add button', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 42,
          vaults: [{ id: 42, name: 'Test Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(screen.getByTestId('vault-selector')).toBeInTheDocument();
        expect(screen.getByText('Add Memory')).toBeInTheDocument();
      });
    });

    it('renders page title "Memory"', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 1,
          vaults: [{ id: 1, name: 'My Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(screen.getByTestId('page-title')).toHaveTextContent('Memory');
      });
    });

    it('renders EmptyState for no memories when memory list is empty', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 1,
          vaults: [{ id: 1, name: 'My Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemorySearch.mockReturnValue({
        memories: [],
        searchQuery: '',
        setSearchQuery: vi.fn(),
        loading: false,
        handleSearch: vi.fn(),
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(screen.getByText('No memories yet')).toBeInTheDocument();
      });
    });

    it('does NOT render the guard EmptyState when vault is selected', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 1,
          vaults: [{ id: 1, name: 'My Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemorySearch.mockReturnValue({
        memories: [],
        searchQuery: '',
        setSearchQuery: vi.fn(),
        loading: false,
        handleSearch: vi.fn(),
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        const selectVaultEmptyState = screen.queryByText('Select a vault');
        expect(selectVaultEmptyState).not.toBeInTheDocument();
      });
    });

    it('passes activeVaultId to useMemorySearch hook', async () => {
      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 77,
          vaults: [{ id: 77, name: 'Target Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemorySearch.mockClear();
      mockUseMemorySearch.mockReturnValue({
        memories: [],
        searchQuery: '',
        setSearchQuery: vi.fn(),
        loading: false,
        handleSearch: vi.fn(),
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(mockUseMemorySearch).toHaveBeenCalledWith(77);
      });
    });

    it('renders memory items when memories exist', async () => {
      const mockMemories = [
        { id: '1', content: 'Test memory content', metadata: {} },
        { id: '2', content: 'Another memory', metadata: {} },
      ];

      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 1,
          vaults: [{ id: 1, name: 'My Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemorySearch.mockReturnValue({
        memories: mockMemories,
        searchQuery: '',
        setSearchQuery: vi.fn(),
        loading: false,
        handleSearch: vi.fn(),
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      await waitFor(() => {
        expect(screen.getByText('Test memory content')).toBeInTheDocument();
        expect(screen.getByText('Another memory')).toBeInTheDocument();
      });
    });

    it('asserts the exact updateMemory payload through a real edit interaction', async () => {
      // #745 AC12 (T1-02-K-08): the edit flow must be exercised for real —
      // open the dialog on a seeded memory, mutate content (asserting the
      // trim), clear category, tags AND source (each as an explicit null —
      // the editTags.trim() || null fallback is exercised for real after
      // the PRR-002 feedback fix), save — and the exact payload passed to
      // updateMemory is asserted: id, trimmed content, the three cleared
      // fields as explicit nulls, and the optimistic-concurrency token
      // from the loaded row.
      const mockMemories = [
        {
          id: '42',
          content: 'Original memory content',
          metadata: { category: 'notes', tags: ['alpha'], source: 'manual' },
          updated_at: '2026-01-02T03:04:05.678Z',
        },
      ];

      const { useVaultStore } = await import('@/stores/useVaultStore');
      vi.mocked(useVaultStore).mockImplementation((selector: any) => {
        const state = {
          activeVaultId: 1,
          vaults: [{ id: 1, name: 'My Vault' }],
          loading: false,
          error: null,
          fetchVaults: mockFetchVaults,
          setActiveVault: mockSetActiveVault,
          getActiveVault: () => state.vaults.find((vault) => vault.id === state.activeVaultId),
        };
        if (typeof selector === 'function') {
          return selector(state);
        }
        return state;
      });

      mockUseMemorySearch.mockReturnValue({
        memories: mockMemories,
        searchQuery: '',
        setSearchQuery: vi.fn(),
        loading: false,
        handleSearch: vi.fn(),
      });

      await act(async () => {
        render(
        <MemoryRouter>
          <MemoryPage />
        </MemoryRouter>
      );
      });

      const editButton = await screen.findByLabelText('Edit memory');
      await act(async () => {
        fireEvent.click(editButton);
      });

      const contentBox = await screen.findByLabelText('Content *');
      const categoryBox = screen.getByLabelText('Category');
      const sourceBox = screen.getByLabelText('Source');
      const tagsBox = screen.getByLabelText('Tags (comma-separated)');

      // Prefill came from the seeded row.
      expect((contentBox as HTMLTextAreaElement).value).toBe('Original memory content');
      expect((categoryBox as HTMLInputElement).value).toBe('notes');

      await act(async () => {
        fireEvent.change(contentBox, { target: { value: '  Trimmed edited content  ' } });
        fireEvent.change(categoryBox, { target: { value: '' } });
        fireEvent.change(sourceBox, { target: { value: '  ' } });
        fireEvent.change(tagsBox, { target: { value: '  ' } });
      });

      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /Save Changes/i }));
      });

      await waitFor(() => {
        expect(mockUpdateMemory).toHaveBeenCalledTimes(1);
      });
      expect(mockUpdateMemory).toHaveBeenCalledWith('42', {
        content: 'Trimmed edited content',
        category: null,
        tags: null,
        source: null,
        expected_updated_at: '2026-01-02T03:04:05.678Z',
      });
    });
  });
});
