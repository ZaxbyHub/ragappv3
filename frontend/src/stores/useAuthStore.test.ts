import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

// Use vi.hoisted to make mock functions available at mock time
const { mockPostFn, mockGetFn, mockPatchFn, mockResetCsrfToken, mockEnsureCsrfToken, mockResetSubpathRefreshDiagnostic, mockResetCitationReport, mockBeginGeneralChatSignOut, mockFinishGeneralChatSignOut, mockActivateGeneralChatSession, mockGetIncompleteGeneralChatSignOut, mockHasIncompleteGeneralChatSignOut } = vi.hoisted(() => ({
  mockPostFn: vi.fn(),
  mockGetFn: vi.fn(),
  mockPatchFn: vi.fn(),
  mockResetCsrfToken: vi.fn(),
  mockEnsureCsrfToken: vi.fn().mockResolvedValue("mock-csrf-token"),
  mockResetSubpathRefreshDiagnostic: vi.fn(),
  mockResetCitationReport: vi.fn(),
  mockBeginGeneralChatSignOut: vi.fn(),
  mockFinishGeneralChatSignOut: vi.fn(),
  mockActivateGeneralChatSession: vi.fn(),
  mockGetIncompleteGeneralChatSignOut: vi.fn(),
  mockHasIncompleteGeneralChatSignOut: vi.fn(),
}));

const { mockJwtTokenHolder } = vi.hoisted(() => ({
  mockJwtTokenHolder: { value: null as string | null },
}));

// Mock axios before importing the store
vi.mock("axios", () => ({
  default: {
    create: vi.fn(() => ({
      get: mockGetFn,
      post: mockPostFn,
      patch: mockPatchFn,
      put: vi.fn(),
      delete: vi.fn(),
      interceptors: {
        request: { use: vi.fn((cb) => cb) },
        response: { use: vi.fn((cb) => cb) },
      },
    })),
  },
}));

// Mock @/lib/api
// Keep the direct core import used by useAuthStore synchronized with the public API mock.
vi.mock("@/lib/api/core", () => ({
  getJwtAccessToken: vi.fn(() => mockJwtTokenHolder.value),
  onJwtAccessTokenPublished: vi.fn(() => () => {}),
}));

vi.mock("@/lib/general-chat-signout", () => ({
  beginGeneralChatSignOut: mockBeginGeneralChatSignOut,
  finishGeneralChatSignOut: mockFinishGeneralChatSignOut,
  activateGeneralChatSession: mockActivateGeneralChatSession,
  getRecoverableGeneralChatSignOut: mockGetIncompleteGeneralChatSignOut,
  hasIncompleteGeneralChatSignOut: mockHasIncompleteGeneralChatSignOut,
}));

vi.mock("@/lib/api", () => ({
  API_BASE_URL: "/api",
  setJwtAccessToken: vi.fn((token: string | null) => {
    mockJwtTokenHolder.value = token;
  }),
  getJwtAccessToken: vi.fn(() => mockJwtTokenHolder.value),
  refreshAccessToken: vi.fn(),
  resetCsrfToken: mockResetCsrfToken,
  ensureCsrfToken: mockEnsureCsrfToken,
  ensureCsrfTokenPhysical: mockEnsureCsrfToken,
  resetSubpathRefreshDiagnostic: mockResetSubpathRefreshDiagnostic,
  attachCsrfInterceptor: vi.fn(),
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    interceptors: {
      request: { use: vi.fn() },
      response: { use: vi.fn() },
    },
  },
}));

// Issue #849 EXT-001: useAuthStore.logout resets the citation-report
// once-guard so a same-tab user switch records the next user's milestone.
vi.mock("@/lib/api/onboarding", () => ({
  resetCitationReport: mockResetCitationReport,
  getOnboardingMilestones: vi.fn(),
  markCitationOpened: vi.fn(),
  dismissChecklist: vi.fn(),
}));

// Mock @/stores/useVaultStore
const { mockFetchVaults } = vi.hoisted(() => ({
  mockFetchVaults: vi.fn(),
}));
vi.mock("@/stores/useVaultStore", () => ({
  useVaultStore: {
    getState: vi.fn(() => ({
      fetchVaults: mockFetchVaults,
    })),
  },
}));

// Import after mocks
import { useAuthStore, resetInitState } from "./useAuthStore";
import { setJwtAccessToken, getJwtAccessToken, refreshAccessToken } from "@/lib/api";

describe("useAuthStore", () => {
  // Grab references to the mock functions for tests
  const mockPost = mockPostFn;
  const mockGet = mockGetFn;
  const mockPatch = mockPatchFn;

  const mockUser = {
    id: 1,
    username: "testuser",
    full_name: "Test User",
    role: "admin" as const,
    is_active: true,
  };

  beforeEach(() => {
    // Reset all mocks including implementations
    mockPost.mockReset();
    mockGet.mockReset();
    mockPatch.mockReset();
    mockResetCsrfToken.mockReset();
    mockBeginGeneralChatSignOut.mockReset();
    mockBeginGeneralChatSignOut.mockImplementation((_owner: unknown, userId: number) => ({
      eventId: "test-signout-event",
      userId,
      sessionEpoch: "test-session-epoch",
    }));
    mockFinishGeneralChatSignOut.mockReset();
    mockFinishGeneralChatSignOut.mockReturnValue(true);
    mockActivateGeneralChatSession.mockReset();
    mockGetIncompleteGeneralChatSignOut.mockReset();
    mockGetIncompleteGeneralChatSignOut.mockReturnValue(null);
    mockHasIncompleteGeneralChatSignOut.mockReset();
    mockHasIncompleteGeneralChatSignOut.mockReturnValue(false);
    mockEnsureCsrfToken.mockReset();
    mockEnsureCsrfToken.mockResolvedValue("mock-csrf-token");
    mockFetchVaults.mockReset();
    mockFetchVaults.mockResolvedValue(undefined);
    mockJwtTokenHolder.value = null;
    vi.mocked(refreshAccessToken).mockReset();

    // Reset module-level init guard state
    resetInitState();

    // Reset store state
    useAuthStore.setState({
      user: null,
      accessToken: null,
      isAuthenticated: false,
      isInitialized: false,
      initializationFailed: false,
      isLoading: false,
      needsSetup: false,
      authMode: "unknown",
    });

    // Reset localStorage mock
    const localStorageMock = {
      getItem: vi.fn().mockReturnValue(null),
      setItem: vi.fn(),
      removeItem: vi.fn(),
      clear: vi.fn(),
    };
    Object.defineProperty(window, "localStorage", { value: localStorageMock });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    // Reset module-level init guard state to prevent test pollution
    resetInitState();
  });

  describe("Initial State", () => {
    it("should have correct initial state values", () => {
      const state = useAuthStore.getState();
      expect(state.user).toBeNull();
      expect(state.accessToken).toBeNull();
      expect(state.isAuthenticated).toBe(false);
      expect(state.isLoading).toBe(false);
      expect(state.needsSetup).toBe(false);
      expect(state.authMode).toBe("unknown");
    });
  });

  describe("login", () => {
    it("should login successfully with user in response", async () => {
      const { login } = useAuthStore.getState();

      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt123",
          user: mockUser,
        },
      });

      await login("testuser", "password123");

      const state = useAuthStore.getState();
      expect(state.user).toEqual(mockUser);
      expect(state.accessToken).toBe("jwt123");
      expect(state.isAuthenticated).toBe(true);
      expect(state.authMode).toBe("jwt");
      expect(setJwtAccessToken).toHaveBeenCalledWith("jwt123");
      expect(mockActivateGeneralChatSession).toHaveBeenCalledWith(expect.anything(), mockUser.id);
      // Vault state is initialized to validate cached activeVaultId
      expect(mockFetchVaults).toHaveBeenCalledTimes(1);
    });

    it("should login successfully and fetch user if user not in response", async () => {
      const { login, fetchMe } = useAuthStore.getState();

      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt123",
        },
      });

      // Mock fetchMe response
      mockGet?.mockResolvedValueOnce({
        data: mockUser,
      });

      await login("testuser", "password123");

      const state = useAuthStore.getState();
      expect(state.user).toEqual(mockUser);
      expect(state.accessToken).toBe("jwt123");
      expect(state.isAuthenticated).toBe(true);
      expect(state.authMode).toBe("jwt");
      expect(setJwtAccessToken).toHaveBeenCalledWith("jwt123");
      // Vault state is initialized to validate cached activeVaultId
      expect(mockFetchVaults).toHaveBeenCalledTimes(1);
    });

    it("should throw error on login failure", async () => {
      const { login } = useAuthStore.getState();

      mockPost?.mockRejectedValueOnce({
        response: { status: 401, data: { detail: "Invalid credentials" } },
      });

      await expect(login("testuser", "wrongpassword")).rejects.toThrow();

      const state = useAuthStore.getState();
      expect(state.user).toBeNull();
      expect(state.accessToken).toBeNull();
      expect(state.isAuthenticated).toBe(false);
      expect(mockActivateGeneralChatSession).not.toHaveBeenCalled();
    });

    // Task 2.2: Verify fetchVaults is called on each login when guard is reset between calls
    it("should call fetchVaults on each login when guard is reset between calls", async () => {
      const { login } = useAuthStore.getState();

      // First successful login — sets _vaultsInitialized = true and calls fetchVaults
      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt-first",
          user: mockUser,
        },
      });

      await login("testuser", "password123");

      expect(mockFetchVaults).toHaveBeenCalledTimes(1);

      // Second login after guard reset — should call fetchVaults again
      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt-second",
          user: mockUser,
        },
      });

      await login("testuser2", "password456");

      // fetchVaults should be called twice (once per login)
      expect(mockFetchVaults).toHaveBeenCalledTimes(2);
    });

    it("should set isLoading during login", async () => {
      const { login } = useAuthStore.getState();
      
      let loadingDuringRequest = false;
      mockPost?.mockImplementationOnce(async () => {
        const state = useAuthStore.getState();
        loadingDuringRequest = state.isLoading;
        return {
          data: {
            access_token: "jwt123",
            user: mockUser,
          },
        };
      });

      await login("testuser", "password123");
      
      expect(loadingDuringRequest).toBe(true);
      expect(useAuthStore.getState().isLoading).toBe(false);
    });
  });

  describe("register", () => {
    it("should register successfully and auto-login", async () => {
      const { register } = useAuthStore.getState();
      
      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt123",
          user: mockUser,
        },
      });

      await register("newuser", "password123", "New User");

      const state = useAuthStore.getState();
      expect(state.user).toEqual(mockUser);
      expect(state.accessToken).toBe("jwt123");
      expect(state.isAuthenticated).toBe(true);
      expect(state.authMode).toBe("jwt");
      expect(setJwtAccessToken).toHaveBeenCalledWith("jwt123");
    });

    it("should handle register without full name", async () => {
      const { register } = useAuthStore.getState();

      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt123",
          user: mockUser,
        },
      });

      await register("anotheruser", "password123");

      const state = useAuthStore.getState();
      expect(state.accessToken).toBe("jwt123");
      expect(state.isAuthenticated).toBe(true);
    });

    // =============================================================================
    // C1 — register() calls resetCsrfToken and ensureCsrfToken (review council fix)
    // =============================================================================
    it("should call resetCsrfToken and ensureCsrfToken after successful registration", async () => {
      const { register } = useAuthStore.getState();

      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt789",
          user: {
            id: 2,
            username: "newuser2",
            full_name: "New User 2",
            role: "member",
            is_active: true,
          },
        },
      });

      await register("newuser2", "password123", "New User 2");

      // C1 fix: register() resets and re-fetches CSRF for the new session
      expect(mockResetCsrfToken).toHaveBeenCalledTimes(1);
      expect(mockEnsureCsrfToken).toHaveBeenCalledTimes(1);
    });
  });

  describe("logout", () => {
    it("should logout successfully and clear state", async () => {
      // First login to set up state
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });

      const { logout } = useAuthStore.getState();
      
      mockPost?.mockResolvedValueOnce({ data: {} });

      await logout();

      const state = useAuthStore.getState();
      expect(state.user).toBeNull();
      expect(state.accessToken).toBeNull();
      expect(state.isAuthenticated).toBe(false);
      expect(setJwtAccessToken).toHaveBeenCalledWith(null);
    });

    it("publishes the account sign-out before the request and reports only an explicit revocation confirmation", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });
      let publishedBeforeRequest = false;
      mockPost.mockImplementationOnce(async () => {
        publishedBeforeRequest = mockBeginGeneralChatSignOut.mock.calls.some(([, userId]) => userId === mockUser.id);
        return { data: { general_chat_revoked: true } };
      });

      const result = await useAuthStore.getState().logout();

      expect(publishedBeforeRequest).toBe(true);
      expect(mockPost).toHaveBeenCalledWith("/auth/refresh/logout", {}, expect.objectContaining({
        headers: { Authorization: "Bearer jwt123", "X-Logout-Owner": String(mockUser.id) },
      }));
      expect(mockBeginGeneralChatSignOut).toHaveBeenCalledWith(expect.anything(), mockUser.id);
      expect(mockFinishGeneralChatSignOut).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ userId: mockUser.id }), true);
      expect(result).toEqual({ generalChatRevoked: true });
      expect(useAuthStore.getState().user).toBeNull();
    });

    it("does not confirm sign-out when a newer ticket supersedes the server response", async () => {
      useAuthStore.setState({ user: mockUser, accessToken: "jwt123", isAuthenticated: true, authMode: "jwt" });
      mockPost.mockResolvedValueOnce({ data: { general_chat_revoked: true } });
      mockFinishGeneralChatSignOut.mockReturnValueOnce(false);

      await expect(useAuthStore.getState().logout()).resolves.toEqual({ generalChatRevoked: false });
      expect(mockFinishGeneralChatSignOut).toHaveBeenCalledWith(
        expect.anything(), expect.objectContaining({ userId: mockUser.id }), true,
      );
      expect(useAuthStore.getState().user).toBeNull();
    });

    it("coalesces rapid same-owner logout calls and permits a later retry after an incomplete result", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });
      let resolveFirstLogout!: (response: { data: unknown }) => void;
      mockPost.mockImplementationOnce(() => new Promise<{ data: unknown }>((resolve) => {
        resolveFirstLogout = resolve;
      }));

      let nested: ReturnType<typeof useAuthStore.getState>["logout"] | undefined;
      let reentrant: Promise<unknown> | undefined;
      const beforeLogout = vi.fn(() => {
        // A listener can synchronously request logout again before the
        // store reserves the transport's new owner.
        const again = nested;
        nested = undefined;
        if (again) reentrant = again();
      });
      nested = useAuthStore.getState().logout;
      window.addEventListener("ragapp:before-logout", beforeLogout);
      try {
        const first = useAuthStore.getState().logout();
        expect(beforeLogout).toHaveBeenCalledTimes(1);
        const second = useAuthStore.getState().logout();

        expect(second).toBe(first);
        expect(reentrant).toBe(first);
        expect(beforeLogout).toHaveBeenCalledTimes(1);
        await vi.waitFor(() => expect(mockPost).toHaveBeenCalledTimes(1));

        resolveFirstLogout({ data: { general_chat_revoked: false } });
        await expect(Promise.all([first, second])).resolves.toEqual([
          { generalChatRevoked: false },
          { generalChatRevoked: false },
        ]);
        expect(mockBeginGeneralChatSignOut).toHaveBeenCalledTimes(1);

        mockGetIncompleteGeneralChatSignOut.mockReturnValue({
          eventId: "incomplete-sign-out",
          userId: mockUser.id,
          sessionEpoch: "test-session-epoch",
          status: "incomplete",
        });
        mockPost.mockResolvedValueOnce({ data: { general_chat_revoked: true } });
        const retry = useAuthStore.getState().logout();

        expect(retry).not.toBe(first);
        expect(beforeLogout).toHaveBeenCalledTimes(2);
        await expect(retry).resolves.toEqual({ generalChatRevoked: true });
        expect(mockPost).toHaveBeenCalledTimes(2);
        expect(mockBeginGeneralChatSignOut).toHaveBeenCalledTimes(2);
      } finally {
        window.removeEventListener("ragapp:before-logout", beforeLogout);
      }
    });

    it.each([
      { name: "explicitly incomplete", data: { general_chat_revoked: false, message: "General Chat revocation could not be confirmed" } },
      { name: "missing confirmation", data: { message: "Logged out" } },
    ])("reports $name server revocation as incomplete and clears local auth", async ({ data }) => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });
      mockPost.mockResolvedValueOnce({ data });

      const result = await useAuthStore.getState().logout();

      expect(result).toEqual({ generalChatRevoked: false });
      expect(useAuthStore.getState().user).toBeNull();
      expect(useAuthStore.getState().isAuthenticated).toBe(false);
    });

    it("resets the settings store on logout (PRR-013/K-20: no admin payload survives the identity boundary)", async () => {
      // Seed the settings store the way PageShell's shell fill now does —
      // an admin-session GET /settings payload including admin-scoped fields.
      useSettingsStore.getState().setSettings({
        chat_configured: true,
        max_file_size_mb: 250,
        allowed_extensions: [".pdf"],
        ollama_chat_url: "http://admin-only.example",
      } as never);
      expect(useSettingsStore.getState().settings).not.toBeNull();

      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });
      mockPost?.mockResolvedValueOnce({ data: {} });
      const { logout } = useAuthStore.getState();
      await logout();

      // The identity boundary must FULLY reset the settings store: a member
      // session in this tab must not inherit the admin's payload, and the
      // shell's fill-only guard would keep it there if we only nulled
      // `settings` without resetting the store.
      expect(useSettingsStore.getState().settings).toBeNull();
    });

    it("should clear state even if logout request fails", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });

      const { logout } = useAuthStore.getState();

      mockPost?.mockRejectedValueOnce(new Error("Network error"));

      const notices = vi.spyOn(console, "error").mockImplementation(() => undefined);
      try {
        await expect(logout()).resolves.toEqual({ generalChatRevoked: false });
        expect(notices.mock.calls).toEqual([["Logout request failed", "transport"]]);
      } finally {
        notices.mockRestore();
      }

      const state = useAuthStore.getState();
      expect(state.user).toBeNull();
      expect(state.accessToken).toBeNull();
      expect(state.isAuthenticated).toBe(false);
    });

    it.each([
      ["ERR_NETWORK", "ERR_NETWORK"],
      ["ERR_CANCELED", "ERR_CANCELED"],
      ["ECONNABORTED", "ECONNABORTED"],
      ["ETIMEDOUT", "ETIMEDOUT"],
      ["private error text", "transport"],
    ])("limits the logout diagnostic for %s to a known code or category", async (code, reason) => {
      useAuthStore.setState({ user: mockUser, accessToken: "jwt123", isAuthenticated: true, authMode: "jwt" });
      mockPost.mockRejectedValueOnce({
        code, message: "private message", config: { headers: { Authorization: "private header" } },
      });
      const notices = vi.spyOn(console, "error").mockImplementation(() => undefined);
      try {
        await expect(useAuthStore.getState().logout()).resolves.toEqual({ generalChatRevoked: false });
        expect(notices.mock.calls).toEqual([["Logout request failed", reason]]);
        expect(useAuthStore.getState().accessToken).toBeNull();
      } finally {
        notices.mockRestore();
      }
    });
  });

  // =============================================================================
  it("reports the sign-out HTTP status without logging request or response details", async () => {
    useAuthStore.setState({ user: mockUser, accessToken: "jwt123", isAuthenticated: true, authMode: "jwt" });
    mockPost.mockRejectedValueOnce({
      response: { status: 503, data: "private body" }, config: { headers: { Authorization: "private header" } },
    });
    const notices = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      await expect(useAuthStore.getState().logout()).resolves.toEqual({ generalChatRevoked: false });
      expect(notices.mock.calls).toEqual([["Logout request failed", "HTTP 503"]]);
    } finally {
      notices.mockRestore();
    }
  });

  // Subpath refresh diagnostic lifecycle (PR #626 review round): session
  // boundaries start a new diagnostic burst.
  // =============================================================================
  describe("subpath refresh diagnostic lifecycle", () => {
    it("resets the subpath refresh diagnostic after a successful login", async () => {
      const { login } = useAuthStore.getState();

      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt-login",
          user: {
            id: 3,
            username: "diaguser",
            full_name: "Diag User",
            role: "member",
            is_active: true,
          },
        },
      });

      await login("diaguser", "password123");

      expect(mockResetSubpathRefreshDiagnostic).toHaveBeenCalled();
    });

    it("resets the subpath refresh diagnostic after a successful registration", async () => {
      const { register } = useAuthStore.getState();

      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "jwt-register",
          user: {
            id: 4,
            username: "diaguser2",
            full_name: "Diag User 2",
            role: "member",
            is_active: true,
          },
        },
      });

      await register("diaguser2", "password123", "Diag User 2");

      expect(mockResetSubpathRefreshDiagnostic).toHaveBeenCalled();
    });

    it("resets the subpath refresh diagnostic during logout cleanup even when the server logout fails", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });

      const { logout } = useAuthStore.getState();
      mockPost?.mockRejectedValueOnce(new Error("Network error"));

      await logout();

      expect(mockResetSubpathRefreshDiagnostic).toHaveBeenCalled();
    });

    it("resets the citation-report once-guard during logout cleanup, even when the server logout fails (issue #849 EXT-001)", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });

      const { logout } = useAuthStore.getState();
      mockPost?.mockRejectedValueOnce(new Error("Network error"));

      await logout();

      expect(mockResetCitationReport).toHaveBeenCalled();
    });

    it("resets the citation-report once-guard on a successful logout (issue #849 EXT-001)", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
        isAuthenticated: true,
        authMode: "jwt",
      });

      const { logout } = useAuthStore.getState();

      await logout();

      expect(mockResetCitationReport).toHaveBeenCalled();
    });
  });

  describe("refreshToken", () => {
    it("should refresh token successfully", async () => {
      useAuthStore.setState({
        accessToken: "old-jwt",
      });

      const { refreshToken } = useAuthStore.getState();
      
      vi.mocked(refreshAccessToken).mockResolvedValueOnce("new-jwt");

      const result = await refreshToken();

      expect(result).toBe("new-jwt");
      expect(useAuthStore.getState().accessToken).toBe("new-jwt");
      expect(setJwtAccessToken).toHaveBeenCalledWith("new-jwt");
    });

    it("should return null and clear auth on refresh failure", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "expired-jwt",
        isAuthenticated: true,
      });

      const { refreshToken } = useAuthStore.getState();
      
      vi.mocked(refreshAccessToken).mockResolvedValueOnce(null);

      const result = await refreshToken();

      expect(result).toBeNull();
      const state = useAuthStore.getState();
      expect(state.user).toBeNull();
      expect(state.accessToken).toBeNull();
      expect(state.isAuthenticated).toBe(false);
      expect(setJwtAccessToken).toHaveBeenCalledWith(null);
    });
  });

  describe("fetchMe", () => {
    it("should fetch user successfully", async () => {
      useAuthStore.setState({
        accessToken: "jwt123",
      });

      const { fetchMe } = useAuthStore.getState();
      
      mockGet?.mockResolvedValueOnce({
        data: mockUser,
      });

      await fetchMe();

      const state = useAuthStore.getState();
      expect(state.user).toEqual(mockUser);
      expect(state.isAuthenticated).toBe(true);
    });

    it("should use getJwtAccessToken when accessToken is null", async () => {
      useAuthStore.setState({
        accessToken: null,
      });

      const { fetchMe } = useAuthStore.getState();
      
      (getJwtAccessToken as ReturnType<typeof vi.fn>).mockReturnValueOnce("jwt-from-storage");
      
      mockGet?.mockResolvedValueOnce({
        data: mockUser,
      });

      await fetchMe();

      expect(getJwtAccessToken).toHaveBeenCalled();
      const state = useAuthStore.getState();
      expect(state.user).toEqual(mockUser);
    });

    it("should throw error when no token available", async () => {
      useAuthStore.setState({
        accessToken: null,
      });

      const { fetchMe } = useAuthStore.getState();
      
      (getJwtAccessToken as ReturnType<typeof vi.fn>).mockReturnValueOnce(null);

      await expect(fetchMe()).rejects.toThrow("No access token available");
    });
  });

  describe("checkSetupStatus", () => {
    it("should set needsSetup to true when server indicates setup is needed", async () => {
      const { checkSetupStatus } = useAuthStore.getState();
      
      mockGet?.mockResolvedValueOnce({
        data: { needs_setup: true },
      });

      await checkSetupStatus();

      expect(useAuthStore.getState().needsSetup).toBe(true);
    });

    it("should set single_admin auth mode when users are disabled", async () => {
      const { checkSetupStatus } = useAuthStore.getState();

      mockGet?.mockResolvedValueOnce({
        data: { needs_setup: false, users_enabled: false, auth_mode: "single_admin" },
      });

      await checkSetupStatus();

      expect(useAuthStore.getState().needsSetup).toBe(false);
      expect(useAuthStore.getState().authMode).toBe("single_admin");
    });

    it("should set needsSetup to false when server indicates setup is not needed", async () => {
      const { checkSetupStatus } = useAuthStore.getState();
      
      mockGet?.mockResolvedValueOnce({
        data: { needs_setup: false },
      });

      await checkSetupStatus();

      expect(useAuthStore.getState().needsSetup).toBe(false);
    });

    it("should preserve unknown setup state and reject on error", async () => {
      const { checkSetupStatus } = useAuthStore.getState();

      mockGet?.mockRejectedValueOnce(new Error("Network error"));

      await expect(checkSetupStatus()).rejects.toThrow("Network error");

      expect(useAuthStore.getState().needsSetup).toBeNull();
    });
  });

  describe("init", () => {
    it("should set JWT mode with existing token when /auth/me succeeds", async () => {
      useAuthStore.setState({
        accessToken: "existing-jwt",
      });

      const { init } = useAuthStore.getState();

      mockGet?.mockResolvedValueOnce({
        data: mockUser,
      });
      mockGet?.mockResolvedValueOnce({
        data: { needs_setup: false, auth_mode: "jwt" },
      });

      await init();

      const state = useAuthStore.getState();
      expect(state.authMode).toBe("jwt");
      expect(state.isAuthenticated).toBe(true);
      expect(state.user).toEqual(mockUser);
      expect(state.isInitialized).toBe(true);
      expect(state.isLoading).toBe(false);
      expect(state.needsSetup).toBe(false);
      // Vault state is initialized to validate cached activeVaultId
      expect(mockFetchVaults).toHaveBeenCalledTimes(1);
    });

    it("should call fetchVaults when refresh token succeeds in init", async () => {
      useAuthStore.setState({
        accessToken: null,
      });

      const { init } = useAuthStore.getState();

      // Mock refreshAccessToken to return a new token (called by refreshToken())
      vi.mocked(refreshAccessToken).mockResolvedValueOnce("refreshed-jwt");
      // Mock fetchMe after refresh (GET /auth/me via authClient)
      mockGetFn?.mockResolvedValueOnce({
        data: mockUser,
      });
      mockGetFn?.mockResolvedValueOnce({
        data: { needs_setup: false, auth_mode: "jwt" },
      });

      await init();

      const state = useAuthStore.getState();
      expect(state.authMode).toBe("jwt");
      expect(state.isAuthenticated).toBe(true);
      expect(state.user).toEqual(mockUser);
      expect(state.isInitialized).toBe(true);
      expect(state.isLoading).toBe(false);
      expect(state.needsSetup).toBe(false);
      // Vault state is initialized via refresh token branch
      expect(mockFetchVaults).toHaveBeenCalledTimes(1);
    });

    it("should default to jwt mode after failed refresh when no token exists", async () => {
      useAuthStore.setState({
        accessToken: null,
      });

      const { init } = useAuthStore.getState();

      // Mock refresh token failure (no httpOnly cookie)
      vi.mocked(refreshAccessToken).mockResolvedValueOnce(null);
      // Mock setup-status success
      mockGet?.mockResolvedValueOnce({
        data: { needs_setup: false },
      });

      await init();

      const state = useAuthStore.getState();
      // After auth consolidation (H-10), always defaults to jwt
      expect(state.authMode).toBe("jwt");
      expect(state.isAuthenticated).toBe(false);
    });

    it("should preserve unknown mode when no auth methods are available", async () => {
      useAuthStore.setState({
        accessToken: null,
      });

      const { init } = useAuthStore.getState();

      // Mock refresh token failure at the public boundary.
      vi.mocked(refreshAccessToken).mockResolvedValueOnce(null);
      // Mock setup-status failure.
      mockGet?.mockRejectedValueOnce(new Error("Network error"));

      await init();

      const state = useAuthStore.getState();
      expect(state.authMode).toBe("unknown");
      expect(state.isAuthenticated).toBe(false);
      expect(state.needsSetup).toBeNull();
      expect(state.isInitialized).toBe(false);
      expect(state.initializationFailed).toBe(true);
      expect(state.isLoading).toBe(false);
    });

    it("should use initial needsSetup value for authMode when no API key", async () => {
      // Set initial needsSetup to true (simulating already-known setup requirement)
      useAuthStore.setState({
        accessToken: null,
        needsSetup: true,
      });

      const { init } = useAuthStore.getState();
      
      // Mock checkSetupStatus success (this runs but result is ignored for authMode)
      mockGet?.mockResolvedValueOnce({
        data: { needs_setup: false },
      });
      // Mock localStorage returning null (no API key)
      Object.defineProperty(window, "localStorage", {
        value: {
          getItem: vi.fn().mockReturnValue(null),
          setItem: vi.fn(),
          removeItem: vi.fn(),
          clear: vi.fn(),
        },
        writable: true,
      });

      await init();

      // The source code captures state.needsSetup at the START of init()
      // So even though checkSetupStatus sets needsSetup=false, the authMode
      // decision uses the initial snapshot (needsSetup=true)
      const state = useAuthStore.getState();
      expect(state.authMode).toBe("jwt");
      // Note: needsSetup gets updated by checkSetupStatus to false
      expect(state.needsSetup).toBe(false);
      expect(state.isInitialized).toBe(true);
      expect(state.initializationFailed).toBe(false);
    });
  });

  describe("updateProfile", () => {
    it("should update profile successfully", async () => {
      useAuthStore.setState({
        user: mockUser,
        accessToken: "jwt123",
      });

      const { updateProfile } = useAuthStore.getState();
      
      const updatedUser = { ...mockUser, full_name: "Updated Name" };
      
      mockPostFn.mockResolvedValueOnce({
        data: updatedUser,
      });

      await updateProfile({ full_name: "Updated Name" });

      const state = useAuthStore.getState();
      expect(state.user).toEqual(updatedUser);
      // Superseded T2b assertion: the portal rejects the method-override
      // header, so /auth/me goes out as a plain POST with only Authorization.
      expect(mockPatch).not.toHaveBeenCalled();
      expect(mockPostFn).toHaveBeenCalledWith(
        "/auth/me",
        { full_name: "Updated Name" },
        expect.objectContaining({
          headers: { Authorization: "Bearer jwt123" },
        }),
      );
    });

    it("should throw error when no token available", async () => {
      useAuthStore.setState({
        accessToken: null,
      });

      const { updateProfile } = useAuthStore.getState();
      
      (getJwtAccessToken as ReturnType<typeof vi.fn>).mockReturnValueOnce(null);

      await expect(updateProfile({ full_name: "New Name" })).rejects.toThrow(
        "No access token available"
      );
    });

    it("should use token from getJwtAccessToken when accessToken is null", async () => {
      useAuthStore.setState({
        accessToken: null,
        user: mockUser,
      });

      const { updateProfile } = useAuthStore.getState();
      
      (getJwtAccessToken as ReturnType<typeof vi.fn>).mockReturnValueOnce("jwt-from-storage");
      
      const updatedUser = { ...mockUser, full_name: "New Name" };
      mockPostFn.mockResolvedValueOnce({
        data: updatedUser,
      });

      await updateProfile({ full_name: "New Name" });

      expect(getJwtAccessToken).toHaveBeenCalled();
      expect(mockPostFn).toHaveBeenCalledWith(
        "/auth/me",
        { full_name: "New Name" },
        expect.objectContaining({
          headers: { Authorization: "Bearer jwt-from-storage" },
        }),
      );
    });
  });

  describe("Token Persistence", () => {
    it("should persist accessToken in store state", async () => {
      const { login } = useAuthStore.getState();
      
      mockPost?.mockResolvedValueOnce({
        data: {
          access_token: "persistent-jwt",
          user: mockUser,
        },
      });

      await login("testuser", "password123");

      const state = useAuthStore.getState();
      expect(state.accessToken).toBe("persistent-jwt");
    });

    it("should call setJwtAccessToken when token changes", async () => {
      // The store subscribes to token changes
      useAuthStore.setState({ accessToken: "new-token" });

      expect(setJwtAccessToken).toHaveBeenCalledWith("new-token");
    });
  });

  describe("localStorage persistence (TEST-FE-001)", () => {
    // The store uses zustand persist() with name "auth-storage" and partializes
    // only { user, authMode, needsSetup } — accessToken is deliberately NOT
    // persisted (H-11 XSS-risk fix). The persist middleware captures its
    // storage at module-load time, so these tests verify the persistence
    // contract via the store's persist options (name + partialize) directly,
    // which is the exact surface that decides what reaches localStorage.

    it("persist store name is 'auth-storage'", () => {
      // zustand exposes persist config on the store under the persist key.
      const persistApi: any = (useAuthStore as any).persist;
      expect(persistApi).toBeDefined();
      // The options carry the storage name.
      const options = persistApi?.getOptions?.() ?? persistApi?.options;
      expect(options?.name).toBe("auth-storage");
    });

    it("partialize persists only user, authMode, needsSetup", () => {
      const persistApi: any = (useAuthStore as any).persist;
      const options = persistApi?.getOptions?.() ?? persistApi?.options;
      const partialize = options?.partialize;
      expect(typeof partialize).toBe("function");

      const fullState = {
        user: mockUser,
        authMode: "jwt",
        needsSetup: false,
        accessToken: "secret-jwt-should-not-persist",
        isAuthenticated: true,
        isLoading: false,
        isInitialized: true,
      };
      const persisted = partialize(fullState);

      // Must include the three persisted fields.
      expect(persisted).toEqual({
        user: mockUser,
        authMode: "jwt",
        needsSetup: false,
      });
      // Must NOT include accessToken or any other runtime-only field.
      expect(persisted).not.toHaveProperty("accessToken");
      expect(persisted).not.toHaveProperty("isAuthenticated");
    });

    it("partialize never includes accessToken regardless of store state", () => {
      const persistApi: any = (useAuthStore as any).persist;
      const options = persistApi?.getOptions?.() ?? persistApi?.options;
      const partialize = options?.partialize;

      // Even when accessToken is set, it must not appear in persisted output.
      const persisted = partialize({
        ...useAuthStore.getState(),
        accessToken: "super-secret-jwt",
      });
      expect(persisted).not.toHaveProperty("accessToken");
      // A token present in the live state must never reach the partialized blob.
      const serialized = JSON.stringify(persisted);
      expect(serialized).not.toContain("super-secret-jwt");
    });
  });

  describe("setAuthMode", () => {
    it("should set authMode to jwt", () => {
      const { setAuthMode } = useAuthStore.getState();
      setAuthMode("jwt");
      expect(useAuthStore.getState().authMode).toBe("jwt");
    });

    it("should set authMode to single_admin", () => {
      const { setAuthMode } = useAuthStore.getState();
      setAuthMode("single_admin");
      expect(useAuthStore.getState().authMode).toBe("single_admin");
    });

    // "apikey" mode removed — JWT is the only auth mode
  });

  describe("_setLoading", () => {
    it("should set isLoading to true", () => {
      const { _setLoading } = useAuthStore.getState();
      _setLoading(true);
      expect(useAuthStore.getState().isLoading).toBe(true);
    });

    it("should set isLoading to false", () => {
      useAuthStore.setState({ isLoading: true });
      const { _setLoading } = useAuthStore.getState();
      _setLoading(false);
      expect(useAuthStore.getState().isLoading).toBe(false);
    });
  });
});
import { useSettingsStore } from "@/stores/useSettingsStore";
