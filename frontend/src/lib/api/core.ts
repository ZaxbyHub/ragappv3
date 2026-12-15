import { APP_BASENAME } from "@/lib/paths";
import axios, { AxiosRequestHeaders } from "axios";
import { appPath } from "../paths";
import { type AuthOwner, captureAuthPrincipalGeneration, captureAuthOwner, enqueueAuthTransport, getAuthTransportContext, getAuthTransportOwner, isCurrentAuthOwner, StaleAuthOwnerError } from "./auth-lifecycle";

export const API_BASE_URL = import.meta.env.VITE_API_URL || appPath("/api");
console.info("[KnowledgeVault] API_BASE_URL:", API_BASE_URL);

const IDEMPOTENT_METHODS = new Set(["get", "head", "options"]);
const TRANSIENT_STATUS_CODES = new Set([502, 503, 504]);
const TRANSIENT_RETRY_DELAYS_MS = [300, 900];
// Error Blobs larger than this are never buffered into a string for JSON decoding (PRR-021).
export const MAX_ERROR_BLOB_DECODE_BYTES = 64 * 1024;

export function isTransientRetryableRequest(method?: string, status?: number, hasResponse = true): boolean {
  if (!method || !IDEMPOTENT_METHODS.has(method.toLowerCase())) {
    return false;
  }
  return !hasResponse || (status !== undefined && TRANSIENT_STATUS_CODES.has(status));
}

export function transientRetryDelayMs(retryCount: number): number {
  return TRANSIENT_RETRY_DELAYS_MS[Math.min(retryCount, TRANSIENT_RETRY_DELAYS_MS.length - 1)];
}

function wait(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

const actualRequestOwners = new WeakMap<object, AuthOwner>();

function capturedRequestOwner(config: unknown): AuthOwner | null {
  if (!config || typeof config !== "object") return null;
  const signal = (config as { signal?: unknown }).signal;
  // Credential FIFO transports carry an explicit owner on their private signal.
  // That lease wins over the ordinary invocation snapshot.
  return getAuthTransportOwner(signal) ?? actualRequestOwners.get(config) ?? null;
}

function assertCurrentRequestOwner(config: unknown): AuthOwner | null {
  const owner = capturedRequestOwner(config);
  if (config && typeof config === "object") {
    getAuthTransportContext((config as { signal?: unknown }).signal)?.assertCurrent();
  }
  if (owner && !isCurrentAuthOwner(owner)) throw new StaleAuthOwnerError();
  return owner;
}

// Axios invokes runWhen synchronously on its newly merged request config,
// before it starts the asynchronous interceptor chain. Capture the owner there
// without modifying the config that the CSRF interceptor will receive.
function recordActualRequestOwner(config: unknown): void {
  if (config && typeof config === "object" && !actualRequestOwners.has(config)) {
    const signal = (config as { signal?: unknown }).signal;
    actualRequestOwners.set(config, getAuthTransportOwner(signal) ?? captureAuthOwner());
  }
}

// Module-level JWT token holder - persisted via useAuthStore persist middleware
export let _jwtAccessToken: string | null = null;
let jwtPublicationGeneration = 0;
const jwtBridgeListeners = new Set<(token: string | null) => void>();
const jwtAccessTokenListeners = new Set<(token: string | null) => void>();

export function setJwtAccessToken(token: string | null): void {
  // Store/core synchronization can reenter with the identical token. It is
  // already published, so repeating public callbacks would deliver stale work.
  if (_jwtAccessToken === token) return;
  const owner = captureAuthOwner();
  const generation = ++jwtPublicationGeneration;
  _jwtAccessToken = token;
  // The store bridge is deliberately first so public subscribers which issue
  // a request observe both the holder and store's authoritative token.
  for (const listener of [...jwtBridgeListeners, ...jwtAccessTokenListeners]) {
    listener(token);
    if (jwtPublicationGeneration !== generation || !isCurrentAuthOwner(owner)) break;
  }
}

export function onJwtAccessTokenPublished(listener: (token: string | null) => void, bridge = false): () => void {
  const listeners = bridge ? jwtBridgeListeners : jwtAccessTokenListeners;
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function getJwtAccessToken(): string | null {
  return _jwtAccessToken;
}

// Read CSRF token from the non-httpOnly cookie set by the server.
// Shadow-cookie defense: a stale same-name cookie with a broader Path (e.g.
// a leftover Path=/ cookie from a pre-subpath deployment) can coexist with
// the current scoped one. document.cookie collapses duplicates last-wins,
// so the read may surface the stale value. When multiple candidates exist,
// purge the broader-path shadows and re-read so the scoped cookie wins.
// T4c: Meridian-specific CSRF cookie name (matches CSRF_COOKIE_NAME in the
// backend). The request HEADER name stays "X-CSRF-Token" — only the cookie
// was renamed, so it cannot collide with another application's cookie on a
// shared host. The pre-rename "X-CSRF-Token" cookie is ignored, not deleted:
// deleting it could touch another application's cookie on a shared origin.
export const CSRF_COOKIE_NAME = "meridian-csrf-token";

export function getCsrfCookie(): string | null {
  const read = () => {
    const match = document.cookie
      .split('; ')
      .find(row => row.startsWith(`${CSRF_COOKIE_NAME}=`));
    // Use split with limit=2 so token values containing '=' (base64 padding) are preserved
    return match ? decodeURIComponent(match.split('=', 2)[1]) : null;
  };
  let token = read();
  if (document.cookie.split('; ').filter(row => row.startsWith(`${CSRF_COOKIE_NAME}=`)).length > 1) {
    // Duplicate same-name cookies: purge JS-addressable path-variants and
    // re-read (falls back to the pre-purge read if none survive). If the
    // purge removed the good cookie too, ensureCsrfToken's network fetch
    // re-establishes it on the next mutating request.
    purgeStaleCsrfCookies();
    token = read() ?? token;
  }
  return token;
}

// Shadow-cookie cleanup for the whole origin: removes stale
// meridian-csrf-token cookies at common paths so only the scoped one
// remains. Safe to call anytime; the next token fetch re-establishes the
// cookie if needed. Only ever touches Meridian's own cookie name (T4c).
export function purgeStaleCsrfCookies(): void {
  // The server sets the CSRF cookie at the app-root path (APP_BASENAME —
  // `/meridian` for a subpath deployment, `/` for a root deployment). That
  // path is authoritative: the server issues it, so deleting it cannot heal
  // anything, and in a root deployment it IS the legitimate cookie. Only
  // strictly broader paths (shadows like a pre-subpath `Path=/` leftover)
  // and unrelated app-local paths are safe to purge.
  const appRoot = APP_BASENAME ? APP_BASENAME.replace(/\/+$/, '') : '';
  const base = new URL(API_BASE_URL, location.origin).pathname.replace(/\/+$/, '');
  const candidates = ['/', base + '/', location.pathname.replace(/\/[^/]*$/, '') || '/'];
  for (const p of new Set(candidates)) {
    if (appRoot !== '' && (p === appRoot || p === appRoot + '/')) continue;
    document.cookie = `${CSRF_COOKIE_NAME}=; path=${p}; max-age=0`;
  }
}

// CSRF cache and deduplication.  Physical requests are owner-scoped: a later
// auth owner never inherits an earlier owner's unresolved token publication.
let _csrfToken: string | null = null;
let _csrfTokenOwnerId: number | null = null;
let _csrfTokenPrincipalGeneration: number | null = null;
let _csrfGeneration = 0;

interface CsrfAttempt {
  readonly owner: AuthOwner;
  readonly generation: number;
  readonly principalGeneration: number;
  readonly controller: AbortController;
  readonly physical: Promise<string>;
  readonly logical: Promise<string>;
  finishLogical: (error?: unknown, token?: string) => void;
  removeOwnerAbort: () => void;
  active: boolean;
}
const csrfAttempts = new Map<number, CsrfAttempt>();
const CSRF_FETCH_TIMEOUT_MS = 10_000;

export function resetCsrfToken(): void {
  _csrfGeneration += 1;
  _csrfToken = null;
  _csrfTokenOwnerId = null;
  _csrfTokenPrincipalGeneration = null;
}

export function getCsrfToken(): string | null {
  return _csrfTokenOwnerId === captureAuthOwner().id &&
    _csrfTokenPrincipalGeneration === captureAuthPrincipalGeneration() ? _csrfToken : null;
}

function csrfTimeoutError(cause?: unknown): Error {
  const error = new Error("csrf token fetch timed out");
  (error as Error & { cause?: unknown }).cause = cause;
  return error;
}

function getCsrfAttempt(owner: AuthOwner): CsrfAttempt {
  if (!isCurrentAuthOwner(owner)) throw new StaleAuthOwnerError();
  const principalGeneration = captureAuthPrincipalGeneration();
  const existing = csrfAttempts.get(owner.id);
  if (existing && existing.generation === _csrfGeneration && existing.principalGeneration === principalGeneration && existing.active) return existing;
  const generation = _csrfGeneration;
  const controller = new AbortController();
  let finishLogical!: (error?: unknown, token?: string) => void;
  const logical = new Promise<string>((resolve, reject) => {
    let settled = false;
    finishLogical = (error, token) => {
      if (settled) return;
      settled = true;
      if (error !== undefined) reject(error); else resolve(token as string);
    };
  });
  const onOwnerAbort = () => {
    if (!attempt.active) return;
    attempt.active = false;
    controller.abort();
    finishLogical(new StaleAuthOwnerError());
    if (csrfAttempts.get(owner.id) === attempt) csrfAttempts.delete(owner.id);
  };
  const removeOwnerAbort = () => owner.signal.removeEventListener("abort", onOwnerAbort);
  const attempt: CsrfAttempt = {
    owner,
    generation,
    principalGeneration,
    controller,
    physical: fetch(`${API_BASE_URL}/csrf-token`, { credentials: "include", signal: controller.signal })
      .then(async (resp) => {
        if (!resp.ok) throw new Error("Failed to fetch CSRF token");
        const data = await resp.json();
        if (!data.csrf_token || typeof data.csrf_token !== "string") throw new Error("CSRF token missing from response");
        return data.csrf_token as string;
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted && attempt.active) throw csrfTimeoutError(error);
        throw error;
      }),
    logical,
    finishLogical,
    removeOwnerAbort,
    active: true,
  };
  const physical = attempt.physical;
  owner.signal.addEventListener("abort", onOwnerAbort, { once: true });
  // Deadline is logical only.  Abort requests cooperation from fetch, but a
  // non-cooperative body remains a physical attempt until it actually settles.
  const deadline = setTimeout(() => {
    if (!attempt.active) return;
    attempt.active = false;
    controller.abort();
    finishLogical(csrfTimeoutError());
    if (csrfAttempts.get(owner.id) === attempt) csrfAttempts.delete(owner.id);
  }, CSRF_FETCH_TIMEOUT_MS);
  physical.then(
    (token) => {
      clearTimeout(deadline);
      removeOwnerAbort();
      const publishable = attempt.active && generation === _csrfGeneration && isCurrentAuthOwner(owner) && captureAuthPrincipalGeneration() === principalGeneration;
      attempt.active = false;
      if (publishable) {
        _csrfToken = token;
        _csrfTokenOwnerId = owner.id;
        _csrfTokenPrincipalGeneration = principalGeneration;
        finishLogical(undefined, token);
      } else {
        finishLogical(new StaleAuthOwnerError());
      }
    },
    (error) => {
      clearTimeout(deadline);
      removeOwnerAbort();
      attempt.active = false;
      finishLogical(error);
    },
  ).finally(() => {
    if (csrfAttempts.get(owner.id) === attempt) csrfAttempts.delete(owner.id);
  });
  // Both lifetimes are always observed. Queue-owned callers may await physical
  // while public callers use logical, so neither late branch can leak.
  void physical.catch(() => undefined);
  void logical.catch(() => undefined);
  csrfAttempts.set(owner.id, attempt);
  return attempt;
}

/** Public bounded CSRF acquisition used by interceptors and ordinary callers. */
export async function ensureCsrfToken(force: boolean = false, owner: AuthOwner = captureAuthOwner()): Promise<string> {
  if (_csrfToken && _csrfTokenOwnerId === owner.id && _csrfTokenPrincipalGeneration === captureAuthPrincipalGeneration() && isCurrentAuthOwner(owner) && !force) return _csrfToken;
  if (!force) {
    const cookieToken = getCsrfCookie();
    if (cookieToken && isCurrentAuthOwner(owner)) {
      _csrfToken = cookieToken;
      _csrfTokenOwnerId = owner.id;
      _csrfTokenPrincipalGeneration = captureAuthPrincipalGeneration();
      return cookieToken;
    }
  }
  return getCsrfAttempt(owner).logical;
}

/** Queue-owned auth transports await physical settlement so FIFO cannot advance early. */
export async function ensureCsrfTokenPhysical(force: boolean, owner: AuthOwner): Promise<string> {
  if (!isCurrentAuthOwner(owner)) throw new StaleAuthOwnerError();
  if (_csrfToken && _csrfTokenOwnerId === owner.id && _csrfTokenPrincipalGeneration === captureAuthPrincipalGeneration() && isCurrentAuthOwner(owner) && !force) return _csrfToken;
  if (!force) {
    const cookieToken = getCsrfCookie();
    if (cookieToken && isCurrentAuthOwner(owner)) return cookieToken;
  }
  return getCsrfAttempt(owner).physical;
}
export function attachCsrfInterceptor(instance: ReturnType<typeof axios.create>): void {
  // Axios evaluates runWhen synchronously on the merged request config before
  // building the asynchronous request chain. Record the owner there, then keep
  // this interceptor in that chain so its public registration remains the CSRF
  // interceptor and its asynchronous token refresh behavior is unchanged.
  instance.interceptors.request.use(async (config) => {
    const owner = assertCurrentRequestOwner(config);
    if (config.method && ["post", "put", "patch", "delete"].includes(config.method.toLowerCase())) {
      const transportOwner = getAuthTransportOwner(config.signal);
      const token = transportOwner
        ? await ensureCsrfTokenPhysical(false, transportOwner)
        : await ensureCsrfToken(false, owner ?? captureAuthOwner());
      assertCurrentRequestOwner(config);
      if (owner && (!isCurrentAuthOwner(owner) || (transportOwner === owner && config.signal?.aborted))) {
        throw new StaleAuthOwnerError();
      }
      if (token) {
        if (!config.headers) {
          config.headers = {} as AxiosRequestHeaders;
        }
        config.headers["X-CSRF-Token"] = token;
      }
      // T3: stamp a request id so a portal-replaced error body can be
      // recovered via GET /errors/lookup (the portal replaces both the
      // body and the headers of non-2xx responses). Reused if the caller
      // already set one (e.g. a retry of the same logical request).
      if (!config.headers) {
        config.headers = {} as AxiosRequestHeaders;
      }
      if (!config.headers[REQUEST_ID_HEADER]) {
        config.headers[REQUEST_ID_HEADER] = newRequestId();
      }
      return config;
    }
    return config;
  }, undefined, {
    runWhen: (config) => {
      recordActualRequestOwner(config);
      return true;
    },
  });

  // Response interceptor: on CSRF-specific 403, clear cached token and retry once
  instance.interceptors.response.use(
    (resp) => resp,
    async (error) => {
      if (error instanceof StaleAuthOwnerError) return Promise.reject(error);
      const config = error.config;
      const owner = assertCurrentRequestOwner(config);
      // Blob error bodies (responseType: "blob", e.g. the draft export
      // download) carry no .detail/.code — axios delivers the raw Blob. Decode
      // JSON blob bodies regardless of status and replace
      // error.response.data IN PLACE (mutating the shared axios error object)
      // so every downstream reader — the CSRF-403 detection here, this
      // module's message extraction, and Draft Room error parsing via
      // originalError.response.data — sees the real envelope
      // {detail, code, context} while the status is preserved. Non-JSON blobs
      // keep today's fallbacks (issue #516 API-003; the previous 403-only
      // decode is a subset of this). Blobs above MAX_ERROR_BLOB_DECODE_BYTES
      // are also left as-is: a huge error body must not be buffered into a
      // string wholesale, so its readers fall back to statusText / header-
      // based CSRF detection exactly as they did before the decode existed.
      if (
        typeof Blob !== "undefined" &&
        error.response?.data instanceof Blob &&
        error.response.data.size <= MAX_ERROR_BLOB_DECODE_BYTES
      ) {
        try {
          error.response.data = JSON.parse(await error.response.data.text());
        } catch {
          // non-JSON body — leave the Blob as-is
        }
        if (owner) assertCurrentRequestOwner(config);
      }
      // T4b: a 403 on a mutating request is treated as possibly-CSRF. The
      // portal strips response headers and replaces error bodies, so the
      // x-csrf-error header / detail classification this retry previously
      // keyed on is unavailable in production; a 403 means the request was
      // not executed, so exactly one token-refresh retry is safe (the
      // _csrfRetry guard caps it; non-403 failures are never retried here).
      if (
        shouldRefreshAndRetryAfter403(
          error.response?.status,
          config?.method,
          Boolean(config?._csrfRetry),
        ) &&
        config
      ) {
        resetCsrfToken(); // force refresh on next request
        purgeStaleCsrfCookies(); // drop shadow cookies before refetch
        config._csrfRetry = true;
        let newToken: string;
        try {
          const transportOwner = getAuthTransportOwner(config.signal);
          newToken = transportOwner
            ? await ensureCsrfTokenPhysical(true, transportOwner)
            : await ensureCsrfToken(true, owner ?? captureAuthOwner());
          assertCurrentRequestOwner(config);
          if (owner && (!isCurrentAuthOwner(owner) || (transportOwner === owner && config.signal?.aborted))) {
            return Promise.reject(new StaleAuthOwnerError());
          }
        } catch (retryError) {
          if (retryError instanceof StaleAuthOwnerError) return Promise.reject(retryError);
          // Token fetch failed (incl. the #774 deadline) — keep the caller's
          // original CSRF error instead of surfacing the fetch failure.
          return Promise.reject(error);
        }
        if (!config.headers) {
          config.headers = {};
        }
        config.headers["X-CSRF-Token"] = newToken;
        return instance(config);
      }
      return Promise.reject(error);
    }
  );
}

export function loginRedirectPath(): string {
  return appPath("/login");
}

export function redirectToLogin(): void {
  const loginPath = loginRedirectPath();
  if (window.location.pathname !== loginPath) {
    window.location.href = loginPath;
  }
}

// Singleton refresh promise — ensures only one /auth/refresh call is in flight
// at a time. Concurrent 401s share the same promise so the refresh cookie is
// not rotated twice (which would invalidate the second caller's session).
let _refreshInFlight: { owner: AuthOwner; principalGeneration: number; promise: Promise<string | null> } | null = null;

let _refreshMismatchDiagnosed = false;
function isAuthShapedRefreshRejection(response: Response): boolean {
  if (response.status === 401) return true;
  return response.status === 403 && response.headers.get("x-csrf-error") === "true";
}
function diagnoseSubpathRefreshFailure(): void {
  if (_refreshMismatchDiagnosed || !APP_BASENAME) return;
  _refreshMismatchDiagnosed = true;
  console.error(`[Auth] Silent token refresh was rejected while the app is served under "${APP_BASENAME}" (VITE_APP_BASENAME). If this is unexpected for an active session, verify APP_ROOT_PATH and VITE_APP_BASENAME are identical in .env (or the Compose environment). VITE_APP_BASENAME is baked into the frontend bundle, so rebuild the Docker image after changing it.`);
}
export function resetSubpathRefreshDiagnostic(): void { _refreshMismatchDiagnosed = false; }
const AUTH_REFRESH_TIMEOUT_MS = 10_000;

export function refreshAccessToken(owner: AuthOwner = captureAuthOwner()): Promise<string | null> {
  const principalGeneration = captureAuthPrincipalGeneration();
  if (_refreshInFlight?.owner === owner && _refreshInFlight.principalGeneration === principalGeneration) {
    return _refreshInFlight.promise;
  }
  // Principal authority may change without a new credential owner. A queued
  // refresh may not dispatch or publish for the replacement principal.
  const isScopeCurrent = () => captureAuthPrincipalGeneration() === principalGeneration;
  const promise = enqueueAuthTransport(owner, (context) => doRefresh(owner, context), AUTH_REFRESH_TIMEOUT_MS, isScopeCurrent);
  _refreshInFlight = { owner, principalGeneration, promise };
  const releaseCompletedRefresh = () => {
    if (_refreshInFlight?.promise === promise) _refreshInFlight = null;
  };
  // Register directly on the public promise so a resumed awaiter can start a
  // fresh refresh. The credential FIFO still owns physical transport cleanup.
  void promise.then(releaseCompletedRefresh, releaseCompletedRefresh);
  return promise;
}

async function doRefresh(owner: AuthOwner, context: { signal: AbortSignal; timedOut: boolean; assertCurrent(): void }): Promise<string | null> {
  let csrfToken: string | null = null;
  try { csrfToken = await ensureCsrfTokenPhysical(true, owner); } catch { /* genuine settled CSRF failure preserves the refresh fallback */ }
  // A stale queued refresh may finish CSRF bootstrap, but cannot start a late
  // refresh-cookie mutation after its logical authority was revoked.
  context.assertCurrent();
  const headers: Record<string, string> = {};
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}/auth/refresh`, { method: "POST", credentials: "include", headers, signal: context.signal });
  } catch (error) {
    if (context.timedOut) {
      const timeout = new Error("auth refresh timed out");
      (timeout as Error & { cause?: unknown }).cause = error;
      throw timeout;
    }
    throw error;
  }
  context.assertCurrent();
  if (!response.ok) {
    if (isAuthShapedRefreshRejection(response)) { diagnoseSubpathRefreshFailure(); return null; }
    if (response.status >= 500) throw new Error(`auth refresh failed with status ${response.status}`);
    return null;
  }
  try {
    const data = await response.json();
    context.assertCurrent();
    resetCsrfToken();
    const token = data?.access_token ?? null;
    setJwtAccessToken(token);
    context.assertCurrent();
    _refreshMismatchDiagnosed = false;
    return token;
  } catch (error) {
    if (context.timedOut) {
      const timeout = new Error("auth refresh timed out");
      (timeout as Error & { cause?: unknown }).cause = error;
      throw timeout;
    }
    if (error instanceof SyntaxError) return null;
    throw error;
  }
}

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 30000,
  headers: {
    "Content-Type": "application/json",
  },
});

// Attach JWT authentication token to all apiClient requests
apiClient.interceptors.request.use((config) => {
  assertCurrentRequestOwner(config);
  if (_jwtAccessToken) {
    config.headers.Authorization = `Bearer ${_jwtAccessToken}`;
  }
  return config;
});

// Attach CSRF protection for all mutating requests on apiClient
attachCsrfInterceptor(apiClient);

const MUTATING_METHODS = new Set(["post", "put", "patch", "delete"]);

/** * whether a failed request should refresh the CSRF token and retry once.
 *
 * A 403 on a mutating request is treated as possibly-CSRF: the portal in
 * front of this deployment strips response headers and replaces error
 * bodies, so the `x-csrf-error` header / "csrf"-in-detail classification
 * the retry previously keyed on never arrives in production — a stale
 * token on a long-open page produced two silent 403s where a reload fixed
 * it. A 403 means the request was not executed, so one retry is safe.
 *
 * Never retries: non-403 statuses, non-mutating methods (CSRF does not
 * apply to them), or a request that already retried (the `_csrfRetry`
 * cap — exactly one retry, never more).
 */
export function shouldRefreshAndRetryAfter403(
  status: number | undefined,
  method: string | undefined,
  alreadyRetried: boolean,
): boolean {
  if (status !== 403 || alreadyRetried) return false;
  return MUTATING_METHODS.has((method ?? "").toLowerCase());
}

/** Response header carrying the backend's machine-readable error code on every non-2xx. */
export const ERROR_CODE_HEADER = "x-meridian-error-code";

/** * request-id header stamped on every mutating request. The portal
 * replaces both the body and the headers of non-2xx responses, so when an
 * error body is not JSON the client recovers the recorded detail from
 * GET /errors/lookup using this id (see `lookupRecordedError`).
 */
export const REQUEST_ID_HEADER = "X-Meridian-Request-Id";

function newRequestId(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

async function lookupRecordedError(
  requestId: string,
): Promise<{ detail?: string; code?: string } | null> {
  try {
    const resp = await apiClient.get("/errors/lookup", {
      params: { request_id: requestId },
      headers: { [REQUEST_ID_HEADER]: requestId },
      // Recursion guard: if the lookup itself fails with a non-JSON body,
      // its error path must not start another lookup.
      _errorLookupDone: true,
    } as Parameters<typeof apiClient.get>[1]);
    const data = resp.data as { detail?: unknown; code?: unknown } | null;
    if (data && typeof data === "object") {
      return {
        detail: typeof data.detail === "string" ? data.detail : undefined,
        code: typeof data.code === "string" ? data.code : undefined,
      };
    }
    return null;
  } catch {
    return null;
  }
}

function readErrorCodeHeader(headers: unknown): string | null {
  if (!headers || typeof headers !== "object") return null;
  const h = headers as Record<string, unknown>;
  const raw = h[ERROR_CODE_HEADER] ?? h[ERROR_CODE_HEADER.toUpperCase()];
  if (typeof raw === "string" && raw) return raw;
  if (Array.isArray(raw) && typeof raw[0] === "string" && raw[0]) return raw[0];
  return null;
}

// Parse JWT token to extract expiry timestamp (exp claim)
export function getTokenExpiry(token: string): number | null {
  try {
    const parts = token.split('.');
    if (parts.length !== 3) return null;
    const payload = JSON.parse(atob(parts[1]));
    return payload.exp ? payload.exp * 1000 : null; // Convert to milliseconds
  } catch {
    return null;
  }
}

// Check if token is expired or close to expiring (within 1 minute)
export function isTokenNearExpiry(token: string, bufferMs: number = 60000): boolean {
  const expiry = getTokenExpiry(token);
  if (!expiry) return false;
  return Date.now() + bufferMs >= expiry;
}

// Normalize error responses
apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    // Preserve cancellation and ownership rejection identities for callers.
    if (error instanceof StaleAuthOwnerError || error.name === "AbortError" || error.code === "ERR_CANCELED") {
      return Promise.reject(error);
    }
    const owner = assertCurrentRequestOwner(error.config);

    // Handle 401 Unauthorized — attempt silent token refresh for expired JWTs
    if (error.response?.status === 401) {
      const detail = error.response?.data?.detail;
      const isTokenInvalid = typeof detail === "string" && (
        detail.includes("token_invalid") || detail.includes("user_inactive")
      );
      // True when the refresh failed for transport reasons (#774): the
      // session is kept, no logout/redirect, and the error skips the logout
      // below so control reaches the shared normalizer tail — callers get
      // the standard .message/.status/.originalError shape instead of a raw
      // AxiosError (PRR-011 / OOB F-006). No retry loop is possible: 401 is
      // not a transient status and non-idempotent methods never
      // transient-retry.
      let refreshTransportFailure = false;

      if (_jwtAccessToken && !isTokenInvalid) {
        // Token may be refreshable — retry with exponential backoff
        const retryCount = (error.config._retryCount || 0) as number;
        const maxRetries = 2;
        const delays = [1000, 2000]; // 1s, 2s

        if (retryCount < maxRetries) {
          error.config._retryCount = retryCount + 1;

          try {
            // Wait before retrying (exponential backoff)
            await new Promise((resolve) => setTimeout(resolve, delays[retryCount] || 2000));
            if (owner) assertCurrentRequestOwner(error.config);

            // A cookie-mutating request already owns the FIFO slot. Refresh
            // inside that same physical slot; enqueueing behind itself deadlocks.
            const transportContext = getAuthTransportContext(error.config.signal);
            const newToken = transportContext
              ? await doRefresh(owner ?? captureAuthOwner(), transportContext)
              : await refreshAccessToken(owner ?? captureAuthOwner());
            if (owner) assertCurrentRequestOwner(error.config);
            if (newToken) {
              error.config.headers.Authorization = `Bearer ${newToken}`;
              return apiClient(error.config);
            }
          } catch (refreshError) {
            if (refreshError instanceof StaleAuthOwnerError) return Promise.reject(refreshError);
            // Refresh transport failure (#774): refreshAccessToken only
            // rejects for transport-class failures; an auth-shaped rejection
            // resolves null and takes the logout below.
            refreshTransportFailure = true;
          }
        }
      }

      if (!refreshTransportFailure) {
        if (owner) assertCurrentRequestOwner(error.config);
        // Clear auth state and redirect to login
        _jwtAccessToken = null;
        redirectToLogin();
      }
    }

    const retryConfig = error.config;
    const retryCount = (retryConfig?._transientRetryCount || 0) as number;
    if (
      retryConfig &&
      retryCount < TRANSIENT_RETRY_DELAYS_MS.length &&
      isTransientRetryableRequest(
        retryConfig.method,
        error.response?.status,
        Boolean(error.response)
      )
    ) {
      retryConfig._transientRetryCount = retryCount + 1;
      await wait(transientRetryDelayMs(retryCount));
      if (owner) assertCurrentRequestOwner(retryConfig);
      return apiClient(retryConfig);
    }

    // Extract the most useful error message
    let message = "An unexpected error occurred";

    if (error.response) {
      // Server responded with an error status
      const data = error.response.data;
      const detail = data?.detail;
      if (Array.isArray(detail)) {
        // FastAPI request-validation failures (422) send `detail` as an
        // array of per-field error objects ({loc, msg, type}). Format each
        // entry as "<field>: <msg>" (field = last loc segment) joined by
        // "; " so consumers see which fields failed and why — the raw
        // array would coerce to "[object Object],..." in Error.message.
        const formatted = detail
          .map((entry: unknown) => {
            if (entry !== null && typeof entry === "object") {
              const { loc, msg } = entry as { loc?: unknown; msg?: unknown };
              const segments = Array.isArray(loc) ? loc : [];
              const field = segments.length
                ? String(segments[segments.length - 1])
                : "";
              const text =
                typeof msg === "string" ? msg : JSON.stringify(msg) ?? "";
              return field ? `${field}: ${text}` : text;
            }
            return String(entry);
          })
          .filter((part: string) => part.length > 0)
          .join("; ");
        message = formatted || data?.message || data?.error || error.response.statusText || message;
      } else {
        // Structured details can include a permission-safe message and opaque ids.
        // Surface only the message field instead of coercing the object.
        const detailMessage =
          typeof detail === "string"
            ? detail
            : detail !== null && typeof detail === "object" &&
                typeof (detail as { message?: unknown }).message === "string"
              ? (detail as { message: string }).message
              : undefined;
        const envelopeMessage =
          typeof data?.message === "string"
            ? data.message
            : typeof data?.error === "string"
              ? data.error
              : undefined;
        message = detailMessage || envelopeMessage || error.response.statusText || message;
      }
      // T3b: a body-replacing proxy serves its own HTML error page, so the
      // JSON contract (detail/message/error) is gone. Recover the recorded
      // outcome from GET /errors/lookup using the request id stamped on the
      // request (a fronting proxy strips the error-code header too), then fall
      // back to the header code, then to a status-based message — a failed
      // request must never be silent.
      const bodyIsJsonEnvelope =
        data !== null &&
        typeof data === "object" &&
        !(typeof Blob !== "undefined" && data instanceof Blob);
      if (!bodyIsJsonEnvelope) {
        const rawRequestId = error.config?.headers?.[REQUEST_ID_HEADER];
        const requestId =
          typeof rawRequestId === "string"
            ? rawRequestId
            : Array.isArray(rawRequestId)
              ? rawRequestId[0]
              : undefined;
        const looked =
          requestId && !error.config?._errorLookupDone
            ? await lookupRecordedError(requestId)
            : null;
        const code = readErrorCodeHeader(error.response.headers);
        message =
          looked?.detail ||
          (looked?.code ? `Request failed (${looked.code})` : "") ||
          (code ? `Request failed (${code})` : "") ||
          error.response.statusText ||
          `Request failed with status ${error.response.status}`;
      }
    } else if (error.request) {
      // Request was made but no response received
      message = "Unable to reach the server. Please check your connection.";
    } else {
      // Something else happened
      message = error.message || message;
    }

    // Create a normalized error with the extracted message
    const normalizedError = new Error(message);
    normalizedError.name = error.name || "APIError";
    // Preserve the original response for status code checking
    (normalizedError as any).status = error.response?.status;
    (normalizedError as any).originalError = error;
    
    return Promise.reject(normalizedError);
  }
);

export interface Tag {
  id: number;
  vault_id: number;
  name: string;
  color: string;
  created_at: string;
  updated_at: string;
  document_count: number;
}

/**
 * Structured parse diagnostics produced by the extraction pipeline
 * (issue #514 / PRODUCT-ENH-06). Reveals extraction omissions (low-content
 * pages, dropped tables) even when embedding succeeded.
 */
export interface ExtractionDiagnostics {
  pages_total: number;
  pages_with_text: number;
  low_content_pages: number[];
  ocr_used: boolean;
  tables_detected: number;
  captions_detected?: number;
  extraction_version: string;
}

export interface Document {
  id: string;
  filename: string;
  vault_id?: number | null;
  content_type?: string;
  size?: number;
  created_at?: string;
  processed_at?: string | null;
  error_message?: string | null;
  phase?: string | null;
  phase_message?: string | null;
  progress_percent?: number | null;
  processed_units?: number | null;
  total_units?: number | null;
  unit_label?: string | null;
  phase_started_at?: string | null;
  processing_started_at?: string | null;
  enrichment_status?: "pending" | "processing" | "complete" | "error" | string | null;
  enrichment_error?: string | null;
  /** Mirrors chunk_count/status; chunks_failed counts chunks dropped by embedding failures (Issue #221). */
  metadata?: Record<string, unknown> & { chunks_failed?: number };
  tags?: Tag[];
  folder_id?: number | null;
  /** Parse-quality diagnostics persisted on files.extraction_diagnostics (issue #514). Matches the backend wire field name. */
  extraction_diagnostics?: ExtractionDiagnostics | null;
  /** Detail route only (issue #1166 X3): the document's vault name. */
  vault_name?: string | null;
  /** Detail route only (issue #1166 X3): who uploaded it; null when not recorded. */
  uploaded_by?: { username: string; full_name: string } | null;
  /** Id of the same-vault document this one supersedes (issue #1343); null when none. */
  supersedes_file_id?: number | null;
}

export interface Folder {
  id: number;
  vault_id: number;
  parent_folder_id: number | null;
  name: string;
  description: string;
  created_at: string;
  updated_at: string;
  document_count: number;
}

export type DocumentSortBy = "created_at" | "file_name" | "file_size" | "status";
export type SortOrder = "asc" | "desc";

export interface ListDocumentsOptions {
  vaultId?: number;
  search?: string;
  status?: string;
  page?: number;
  perPage?: number;
  sortBy?: DocumentSortBy;
  sortOrder?: SortOrder;
  tagId?: number;
  folderId?: number;
}

export interface ListDocumentsResponse {
  documents: Document[];
  total: number;
}

export interface UploadDocumentResponse {
  id: string;
  filename: string;
  status: string;
}

/**
 * Phase-aware status payload returned by GET /documents/{id}/status.
 *
 * `status` stays in the canonical files.status enum
 * ("pending" | "processing" | "indexed" | "partial" | "error" | "cancelled"
 * — "partial" = completed with failed chunks, issue #513; "cancelled" =
 * user-cancelled ingest, issue #783). Async lifecycle detail
 * (queued / parsing / extracting_text / chunking / embedding / writing_index)
 * lives in `phase`. `wiki_status` is derived server-side from the latest
 * wiki_compile_jobs row for this file (or "pending" when the processor has
 * signalled intent but the job row hasn't appeared yet).
 */
export interface DocumentStatusResponse {
  id: number;
  filename: string;
  status: string;
  chunk_count: number;
  error_message?: string | null;
  processed_at?: string | null;
  /** Granular pipeline phase. May be null for very old rows / fresh installs. */
  phase?: string | null;
  phase_message?: string | null;
  progress_percent?: number | null;
  processed_units?: number | null;
  total_units?: number | null;
  unit_label?: string | null;
  phase_started_at?: string | null;
  processing_started_at?: string | null;
  /** Server-computed seconds since processing_started_at; null when not started. */
  elapsed_seconds?: number | null;
  /** "pending" | "running" | "completed" | "failed" | "cancelled" | null */
  wiki_status?: string | null;
  wiki_phase?: string | null;
  wiki_job_id?: number | null;
  enrichment_status?: "pending" | "processing" | "complete" | "error" | string | null;
  enrichment_error?: string | null;
  /** Parse-quality diagnostics persisted on files.extraction_diagnostics (issue #514). Matches the backend wire field name. */
  extraction_diagnostics?: ExtractionDiagnostics | null;
}

/**
 * One per-id entry of a batched status response. Carries its own `id` so the
 * client can key results and tolerate out-of-order entries. Fields beyond
 * `id` mirror `DocumentStatusResponse` and are optional so per-id error
 * entries (unknown ids) can omit them.
 */
export type DocumentStatusEntry = Partial<DocumentStatusResponse> & {
  id: number;
  /** Per-id failure text (e.g. the requested id is unknown to this vault). */
  error?: string | null;
};

/**
 * Batched status payload returned by GET /documents/status?ids=...
 * (issue #514 / FU-008). One entry per requested id; per-id failures arrive
 * as entries/errors, never as a whole-request failure.
 */
export interface DocumentStatusesResponse {
  results: DocumentStatusEntry[];
  /** Per-id failure entries — same shape as a `results` error entry. */
  errors?: DocumentStatusEntry[];
}

export interface DocumentStatsResponse {
  total_documents: number;
  total_chunks: number;
  total_size_bytes: number;
  documents_by_status: Record<string, number>;
}

export interface ScanDocumentsResponse {
  scanned: number;
  added: number;
  errors: string[];
}

/**
 * Pending clarification marker (issue #1343): the assistant asked which of
 * several people the question meant instead of answering. Stored with the
 * assistant turn and echoed back on that history item with the next request
 * so the server can render the user's selected name into the pending question.
 */
export interface ChatClarification {
  candidates: string[];
  pending_question: string;
  pending_question_hash: string;
}

export interface ChatMessage {
  role: "user" | "assistant" | "system";
  content: string;
  /** Echo of the stored assistant turn's clarification marker (issue #1343). */
  clarification?: ChatClarification;
}

export interface Source {
  id: string;
  file_id?: string;
  filename: string;
  section?: string;
  source_label?: string;
  evidence_type?: "primary" | "supporting";
  page_number?: number | null;
  snippet?: string;
  score?: number;
  // Verified producer contract (issue #36, extended by #1070): the chat
  // pipeline's GLOBAL score_type is "distance" or "rerank", and a source may
  // additionally carry its OWN score_type when its score diverges from the
  // global typing — currently only "fts", the per-source kind for a real
  // LanceDB BM25 `_score` on the no-`_distance` path (higher-is-better,
  // uncalibrated: relevance labels are suppressed for it), and "positional",
  // the per-source kind for retrieval-window neighbours included by
  // position (labels suppressed, issue #1150). The memory channel
  // carries its own score_type vocabulary (rrf/fts/dense) under
  // UsedMemory/WikiReference.
  score_type?: "distance" | "rerank" | "fts" | "positional";
  /**
   * Multi-modal artifact presentation (issue #462). These are first-class safe
   * fields: they NEVER carry paths, bytes, or base64 — artifact bytes are fetched
   * by opaque `artifact_id` via GET /api/documents/artifacts/{id}/raw.
   */
  modality?: string;
  artifact_id?: string;
  asset_id?: string;
  bbox?: { x0: number; y0: number; x1: number; y1: number } | null;
  vision_status?:
    | "used"
    | "proxy_only"
    | "policy_blocked"
    | "asset_missing"
    | "provider_unavailable"
    | "empty_response";
  description?: string;
  metadata?: Record<string, unknown>;
}

export interface ChunkContextResponse {
  id: string;
  file_id: string;
  filename: string;
  chunk_index: number | string;
  chunk_text: string;
  context_text: string;
  context_source: "parent_window" | "raw_text" | "chunk" | string;
  /** Issue #718: neighbor window fields — optional because older sessions'
   *  persisted context payloads predate the window. */
  matched_text?: string;
  before?: string[];
  after?: string[];
}

/**
 * A memory the assistant referenced when generating a response.
 * Distinct from document sources: memories use the [M#] label space and
 * represent durable user context (preferences, prior facts) rather than
 * retrieved documents.
 */
export interface UsedMemory {
  id: string;
  /** Stable label like "M1", "M2" — matches the [M#] cited in answer text. */
  memory_label: string;
  content: string;
  category?: string | null;
  tags?: string | null;
  source?: string | null;
  vault_id?: number | null;
  score?: number | null;
  score_type?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  /** "personal" | "vault" | "global" (issue #1168). */
  scope?: string | null;
  created_by?: number | null;
  /**
   * PR #1300: another user's personal memory — the server keeps only its id
   * and label (so [M#] still maps to the right entry) and blanks content.
   */
  redacted?: boolean;
}

export interface CitationValidationDebug {
  valid: string[];
  invalid: string[];
  uncited_factual_warning: boolean;
  has_evidence: boolean;
}

/**
 * A wiki knowledge entry cited as [W#] in an assistant response.
 * Mirrors WikiEvidence.to_dict() from the backend.
 */
export interface WikiReference {
  /** Stable label like "W1", "W2" — matches the [W#] cited in answer text. */
  wiki_label: string;
  page_id: number | null;
  claim_id: number | null;
  title: string;
  slug: string | null;
  page_type: string | null;
  claim_text: string | null;
  excerpt: string | null;
  confidence: number;
  /** Combined status: claim_status takes precedence over page_status. */
  status: string | null;
  page_status: string | null;
  claim_status: string | null;
  score: number;
  score_type: string | null;
  source_count: number;
  provenance_summary: string;
}

/**
 * A user-curated knowledge base entry cited as [K#] in an assistant response.
 * Mirrors KMSEvidence.to_dict() from the backend.
 */
export interface KMSReference {
  /** Stable label like "K1", "K2" — matches the [K#] cited in answer text. */
  kms_label: string;
  entry_id: number;
  slug: string | null;
  title: string;
  summary: string | null;
  excerpt: string | null;
  tags: string[];
  status: string | null;
  source_type: string | null;
  file_id: number | null;
  score: number;
  score_type: string | null;
}

/**
 * Retrieval metadata filter (issue #510 AC-16). Sent as ``metadata_filter``
 * on the chat stream request; only non-empty fields are serialized.
 */
export interface ChatMetadataFilter {
  /** Inclusive lower date bound, ISO yyyy-mm-dd. */
  date_from?: string;
  /** Inclusive upper date bound, ISO yyyy-mm-dd. */
  date_to?: string;
  tags?: string[];
  author?: string;
}

/**
 * Citation-mode enforcement outcome from the done event (issue #510 UI-004).
 * Emitted only when the request ran with citation_mode "required".
 */
export interface CitationEnforcement {
  mode: string;
  status: "satisfied" | "missing_citations";
  detail?: string;
}

export interface ChatStreamCallbacks {
  onMessage: (chunk: string) => void;
  /** Called once when auth ownership retires this stream. */
  onRetired?: () => void;
  onSources?: (sources: Source[]) => void;
  onMemories?: (memories: UsedMemory[]) => void;
  onWiki?: (wikiRefs: WikiReference[]) => void;
  onKMS?: (kmsRefs: KMSReference[]) => void;
  onPublishedKmsInContext?: (included: boolean) => void;
  onCitationValidation?: (validation: CitationValidationDebug) => void;
  /**
   * Canonical, citation-repaired content sent on the `done` event when the
   * backend stripped invalid citations. Fires before onComplete so the message
   * content can be reconciled before it is persisted.
   */
  onFinalContent?: (content: string) => void;
  /** Citation confidence scores from the done event (FR-004). */
  onCitationConfidence?: (confidence: Record<string, number>) => void;
  /** Unverifiable claims flagged by the citation validator from the done event (FR-004). */
  onUnverifiableClaims?: (claims: string[]) => void;
  /** Currency/supersession warnings from the done event (issue #510 AC-17). */
  onCurrencyWarnings?: (warnings: string[]) => void;
  /** Citation-mode enforcement outcome from the done event (issue #510 UI-004). */
  onCitationEnforcement?: (enforcement: CitationEnforcement) => void;
  /** Pending clarification marker from the done event (issue #1343). */
  onClarification?: (clarification: ChatClarification) => void;
  /** Resolved chat mode reported by the backend at the start of the stream. */
  onMode?: (mode: "instant" | "thinking") => void;
  /** Pipeline stage event (Searching / Reading / Drafting) before content streams. */
  onStage?: (stage: string) => void;
  /**
   * Retrieved-but-not-yet-cited evidence candidates from the versioned
   * "evidence" SSE event (issue #508). Fires mid-stream, before content.
   */
  onEvidenceCandidates?: (candidates: Source[]) => void;
  /**
   * Provider reasoning deltas from the additive "reasoning_delta" SSE event
   * (issue #554). Fires mid-stream, typically before the answer content.
   * Optional so older consumers treat the new event type as inert.
   */
  onReasoning?: (chunk: string) => void;
  /**
   * Reasoning accounting from the done event's llm_metrics (issue #554):
   * the provider-side reasoning span and token estimate, when the backend
   * reports them. Fires just before onComplete.
   */
  onReasoningMetrics?: (metrics: {
    durationMs?: number;
    tokensEstimate?: number;
  }) => void;
  /**
   * Reason the provider stopped generating, from the done event's
   * llm_metrics.finish_reason (issue #573 AC2): "length" marks a response
   * truncated at max_tokens and surfaces the Continue action. Fired only
   * when the backend reports a non-empty reason, just before onComplete.
   */
  onFinishReason?: (reason: string) => void;
  onError?: (error: Error) => void;
  onComplete?: () => void;
}

export interface ChatHistoryItem {
  id: string;
  title: string;
  lastActive: string;
  messageCount: number;
  messages: Array<{ id: string; role: string; content: string; sources?: Source[] }>;
}

export interface ChatSession {
  id: number;
  vault_id: number;
  title: string | null;
  created_at: string;
  updated_at: string;
  message_count?: number;
  forked_from_session_id?: number | null;
  fork_message_index?: number | null;
}

export interface ChatSessionMessage {
  id: number;
  role: string;
  content: string;
  sources: Source[] | null;
  /** Memories used to generate this assistant message. May be null on legacy rows. */
  memories?: UsedMemory[] | null;
  /** Wiki evidence cited as [W#] in this assistant message. Null on legacy rows. */
  wiki_refs?: WikiReference[] | null;
  /** KMS evidence cited as [K#] in this assistant message. Null on legacy rows. */
  kms_refs?: KMSReference[] | null;
  /** Server-recorded presence of published KMS evidence in the answer context. */
  published_kms_in_context?: boolean | null;
  created_at: string;
  feedback?: "up" | "down" | null;
  /** Chat mode used to generate this assistant message. Null on user rows / legacy data. */
  mode?: "instant" | "thinking" | null;
  /** Durable per-session message order (issue #507). Null on rows saved before the column existed. */
  seq?: number | null;
  /** Client-generated UUID linking a turn's user+assistant rows. Null on legacy rows. */
  turn_id?: string | null;
  /** Assistant terminal state. Null on legacy rows renders as complete.
   * "pending" (issue #553) marks a turn the server pre-wrote but never
   * finalized (in-flight from another client, or a crash before stream end). */
  status?: "pending" | "complete" | "partial" | "interrupted" | "failed" | null;
  /** Citation confidence scores persisted with the answer (DEEP-D-01). */
  citation_confidence?: Record<string, number> | null;
  /** Unverifiable claims persisted with the answer (DEEP-D-01). */
  unverifiable_claims?: string[] | null;
  /** Supersession/currency advisories persisted with the answer (issue #510). */
  currency_warnings?: string[] | null;
  /** Required-citations enforcement status persisted with the answer (issue #510). */
  citation_enforcement?: CitationEnforcement | null;
  /** Pending clarification marker persisted with the answer (issue #1343). */
  clarification?: ChatClarification | null;
}

export interface ChatSessionDetail extends ChatSession {
  messages: ChatSessionMessage[];
}

export interface CreateSessionRequest {
  title?: string;
  vault_id: number;
}

export interface AddMessageRequest {
  role: string;
  content: string;
  sources?: Source[];
  memories?: UsedMemory[];
  wiki_refs?: WikiReference[];
  kms_refs?: KMSReference[];
  mode?: "instant" | "thinking";
  /** Durable turn linkage (issue #507): shared by a turn's user+assistant rows. */
  turn_id?: string;
  /** Assistant terminal state persisted with the row. */
  status?: "complete" | "partial" | "interrupted" | "failed";
  /** Citation confidence scores persisted with the answer (DEEP-D-01). */
  citation_confidence?: Record<string, number>;
  /** Unverifiable claims persisted with the answer (DEEP-D-01). */
  unverifiable_claims?: string[];
  /** Supersession/currency advisories persisted with the answer (issue #510). */
  currency_warnings?: string[];
  /** Required-citations enforcement status persisted with the answer (issue #510). */
  citation_enforcement?: CitationEnforcement;
  /** Pending clarification marker persisted with the answer (issue #1343). */
  clarification?: ChatClarification;
}

export async function listDocuments(options: ListDocumentsOptions = {}): Promise<ListDocumentsResponse> {
  const { vaultId, search, status, page, perPage, sortBy, sortOrder, tagId, folderId } = options;
  const params: Record<string, unknown> = {};
  if (vaultId != null) params.vault_id = vaultId;
  if (search && search.trim()) params.search = search.trim();
  if (status && status.trim()) params.status = status.trim();
  if (page != null) params.page = page;
  if (perPage != null) params.per_page = perPage;
  if (sortBy) params.sort_by = sortBy;
  if (sortOrder) params.sort_order = sortOrder;
  if (tagId != null) params.tag_id = tagId;
  if (folderId != null) params.folder_id = folderId;
  const response = await apiClient.get<ListDocumentsResponse>("/documents", { params });
  return response.data;
}

export async function getDocument(fileId: string | number): Promise<Document> {
  const response = await apiClient.get<Document>(`/documents/${fileId}`);
  return response.data;
}

/**
 * Cancel a running or queued document ingest (issue #783's endpoint,
 * `POST /documents/{file_id}/cancel`). The server returns 200 with the
 * terminal status; 409 when the ingest already finished (nothing to cancel).
 */
export async function cancelDocumentIngest(
  fileId: string | number
): Promise<{ file_id: number; status: string }> {
  const response = await apiClient.post<{ file_id: number; status: string }>(
    `/documents/${encodeURIComponent(fileId)}/cancel`,
    null
  );
  return response.data;
}

// listReindexJobs (GET /documents/reindex/jobs) and its ReindexJobSummary
// row type were removed in #1157: the Activity tray now reads reindex rows
// through the vault-scoped GET /activity/jobs aggregate (server-side admin
// scoping), which orphaned the client. The backend route remains; re-add a
// client here on the next consumer (MaintenanceSettings or an admin surface).

/** Response from `POST /documents/reindex` (all-vault when `vault_id` is null). */
export interface ReindexTriggerResponse {
  job_id: number;
  status: string;
  vault_id: number | null;
}

/**
 * Trigger an embedding reindex job — the in-app recovery path for an
 * embedding-mismatch 503 (issue #833). Sends an empty JSON body so the
 * all-vault shape is explicit: a vault-scoped reindex would restore
 * readiness over a mixed index, so the Maintenance trigger is always
 * all-vault.
 */
export async function triggerDocumentReindex(): Promise<ReindexTriggerResponse> {
  const response = await apiClient.post<ReindexTriggerResponse>(
    "/documents/reindex",
    {}
  );
  return response.data;
}

export async function uploadDocument(
  file: File,
  onProgress?: (progress: number) => void,
  vaultId?: number,
  batchId?: string
): Promise<UploadDocumentResponse> {
  const formData = new FormData();
  formData.append("file", file);
  if (batchId) formData.append("batch_id", batchId);

  const response = await apiClient.post<UploadDocumentResponse>(
    "/documents",
    formData,
    {
      timeout: 0, // disable timeout for file uploads — large files can take minutes
      headers: { "Content-Type": "" },
      ...(vaultId != null && { params: { vault_id: vaultId } }),
      onUploadProgress: (progressEvent) => {
        if (onProgress) {
          if (progressEvent.total) {
            const progress = Math.round(
              (progressEvent.loaded * 100) / progressEvent.total
            );
            onProgress(progress);
          } else {
            // Total unknown - report 0 for indeterminate progress
            onProgress(0);
          }
        }
      },
    }
  );
  return response.data;
}

export async function scanDocuments(): Promise<ScanDocumentsResponse> {
  // No vault scoping: POST /documents/scan is a global-admin route that scans
  // every vault's upload directory (issue #767) — a vault_id parameter would
  // be silently ignored by the route.
  const response = await apiClient.post<ScanDocumentsResponse>(
    "/documents/scan",
    undefined
  );
  return response.data;
}

export async function getDocumentStatus(
  fileId: string | number
): Promise<DocumentStatusResponse> {
  const response = await apiClient.get<DocumentStatusResponse>(
    `/documents/${fileId}/status`
  );
  return response.data;
}

/**
 * Server-side per-request bound for the batched status route
 * (BATCHED_STATUS_MAX_IDS in backend/app/api/routes/documents.py): requests
 * above 100 ids are rejected with 400, so the client pages larger id sets
 * through multiple requests and merges the envelopes.
 */
export const BATCHED_STATUS_MAX_IDS = 100;

/**
 * Batched document status (issue #514 / FU-008): one logical call for N ids
 * via GET /documents/status?ids=<id>,<id>,... Entries carry their own id so
 * out-of-order responses still converge per document. Ids are joined into a
 * comma list (the endpoint's documented wire form; axios would serialize an
 * array as repeated params otherwise).
 *
 * Id sets larger than the server's 100-id request cap are split into
 * multiple concurrent requests and their results/errors merged — a queue
 * bigger than one request (a >100-file bulk upload) must keep monitoring
 * instead of failing the whole poll with 400.
 */
export async function getDocumentStatuses(
  ids: Array<string | number>,
  vaultId?: number
): Promise<DocumentStatusesResponse> {
  const slices: Array<Array<string | number>> = [];
  for (let i = 0; i < ids.length; i += BATCHED_STATUS_MAX_IDS) {
    slices.push(ids.slice(i, i + BATCHED_STATUS_MAX_IDS));
  }
  const responses = await Promise.all(
    slices.map(async (slice) => {
      const response = await apiClient.get<DocumentStatusesResponse>(
        "/documents/status",
        {
          params: {
            ids: slice.map(String).join(","),
            ...(vaultId != null && { vault_id: vaultId }),
          },
        }
      );
      const data = response.data;
      // The batched route serializes the entries under `results`; `documents`
      // is the alternate envelope key the API may emit.
      const results =
        data.results ?? (data as { documents?: DocumentStatusEntry[] }).documents ?? [];
      return { ...data, results };
    })
  );
  return {
    results: responses.flatMap((r) => r.results),
    errors: responses.some((r) => r.errors?.length)
      ? responses.flatMap((r) => r.errors ?? [])
      : undefined,
  };
}

export async function getDocumentRawBlob(
  fileId: string | number,
  signal?: AbortSignal
): Promise<Blob> {
  const response = await apiClient.get<Blob>(
    `/documents/${fileId}/raw`,
    {
      responseType: "blob",
      signal,
    }
  );
  return response.data;
}

/** Fetch a safe raster artifact asset by opaque id (issue #462). */
export async function getArtifactRawBlob(
  artifactId: string,
  signal?: AbortSignal
): Promise<Blob> {
  const response = await apiClient.get<Blob>(
    `/documents/artifacts/${artifactId}/raw`,
    {
      responseType: "blob",
      signal,
    }
  );
  return response.data;
}

/**
 * Record which same-vault document this one supersedes, or clear it with
 * null (issue #1343). Vault admin only; returns the updated document.
 */
export async function setDocumentSupersedes(
  fileId: string | number,
  supersedesFileId: number | null
): Promise<Document> {
  const response = await apiClient.put<Document>(`/documents/${fileId}/supersedes`, {
    supersedes_file_id: supersedesFileId,
  });
  return response.data;
}

export async function deleteDocument(fileId: string): Promise<void> {
  await apiClient.delete(`/documents/${fileId}`);
}

/**
 * Best-effort keepalive DELETE for a pagehide flush of a confirmed document
 * delete (#766). Mirrors addChatMessagesBatchKeepalive: keepalive requests
 * cannot wait for CSRF-token discovery, so the cached token or the readable
 * CSRF cookie is used; when neither exists NOTHING is sent and the caller
 * must fall back to the normal deleteDocument path (never after a request
 * was issued). Returns true when a keepalive fetch was attempted, false when
 * no CSRF credential was available. Never throws; hard termination remains
 * outside the guarantee.
 */
export function deleteDocumentKeepalive(fileId: string): boolean {
  const csrfToken = getCsrfToken() ?? getCsrfCookie();
  if (!csrfToken) return false;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    "X-CSRF-Token": csrfToken,
  };
  if (_jwtAccessToken) headers.Authorization = "Bearer " + _jwtAccessToken;
  const url = API_BASE_URL + "/documents/" + fileId;
  void fetch(url, {
    method: "DELETE",
    credentials: "include",
    headers,
    keepalive: true,
  })
    .then((response) => {
      // Outcome is logged, never silently dropped (review round 1 PRR-006):
      // a non-2xx means the confirmed delete did not land; DocumentsPage's
      // bfcache pageshow replay completes the intent when the page returns.
      if (!response.ok) {
        logApiFailure(
          "Keepalive document delete did not succeed:",
          new Error(`keepalive DELETE returned HTTP ${response.status}`),
          `${response.status} /documents/${fileId}`
        );
      }
    })
    .catch((error: unknown) => {
      logApiFailure("Keepalive document delete did not reach the server:", error);
    });
  return true;
}

/**
 * HTTP status of a caught API error, in either error shape this repo's API
 * client produces: the response interceptor's normalized Error (top-level
 * `status`, the original axios error under `originalError`) or a raw
 * AxiosError (`.response.status`). Tier order matches `logApiFailure`:
 * `status` → `response.status` → `originalError.response.status`.
 *
 * Shared-helper census (issue #1078) — readers routed through this helper:
 * sessions.ts `addChatMessagesBatch` (404 fallback), TranscriptPane.tsx
 * (both stale-view 409 arms), useSendMessage.ts (session-create 403),
 * draftRoom.ts `parseDraftRoomError`. Convention sites that still carry a
 * local copy of the walk: useJobStatus.ts `httpStatusOf`,
 * useHealthCheck.ts `httpStatusOf`, ActivityTray.tsx `errorStatus`,
 * canvas.ts `getCanvasErrorStatus` (two-tier).
 */
export function httpStatusOf(err: unknown): number | undefined {
  const candidate = err as
    | {
        status?: unknown;
        response?: { status?: unknown };
        originalError?: { response?: { status?: unknown } };
      }
    | null
    | undefined;
  if (typeof candidate?.status === "number") return candidate.status;
  const viaResponse = candidate?.response?.status;
  if (typeof viaResponse === "number") return viaResponse;
  const viaOriginal = candidate?.originalError?.response?.status;
  if (typeof viaOriginal === "number") return viaOriginal;
  return undefined;
}

/**
 * Sanitized API-failure logging for the documents surfaces (#766): logs the
 * error's message plus response status and request URL — never the raw error
 * object or its config, whose toJSON() serialization would carry the
 * Authorization header to the browser console. Reads BOTH error shapes this
 * repo produces (review round 1 PRR-014/M3-01): the apiClient response
 * interceptor's normalized Error (top-level `status`, original error under
 * `originalError`) and a raw AxiosError (`.response`/`.config`).
 */
export function logApiFailure(prefix: string, err: unknown, where?: string): void {
  const message = err instanceof Error ? err.message : String(err);
  const candidate = err as {
    status?: unknown;
    response?: { status?: unknown };
    config?: { url?: string };
    originalError?: { response?: { status?: unknown }; config?: { url?: string } };
  };
  let status: unknown;
  if (candidate.status != null) status = candidate.status;
  else if (candidate.response?.status != null) status = candidate.response.status;
  else if (candidate.originalError?.response?.status != null) {
    status = candidate.originalError.response.status;
  }
  const url = candidate.config?.url ?? candidate.originalError?.config?.url;
  const whereResolved =
    where ?? (url ? (status != null ? `${String(status)} ${url}` : url) : status != null ? String(status) : "");
  console.error(prefix, message, whereResolved);
}

export async function deleteDocuments(fileIds: string[]): Promise<{ deleted_count: number, failed_ids: string[] }> {
  const response = await apiClient.post<{ deleted_count: number, failed_ids: string[] }>("/documents/batch", { file_ids: fileIds });
  return response.data;
}

export async function deleteAllDocumentsInVault(vaultId: number): Promise<{ deleted_count: number, vault_id: number }> {
  const response = await apiClient.delete<{ deleted_count: number, vault_id: number }>(`/documents/vault/${vaultId}/all`);
  return response.data;
}

export async function getDocumentStats(vaultId?: number): Promise<DocumentStatsResponse> {
  const response = await apiClient.get<DocumentStatsResponse>("/documents/stats", vaultId != null ? { params: { vault_id: vaultId } } : undefined);
  return response.data;
}

export async function getChunkContext(chunkId: string): Promise<ChunkContextResponse> {
  const response = await apiClient.get<ChunkContextResponse>(
    `/search/chunks/${encodeURIComponent(chunkId)}/context`,
    // Issue #718: request a small neighbor window so the Evidence pane can
    // render the chunks around the matched one. Defaults live here (not in
    // callers) to keep the one-arg call sites stable.
    { params: { context_before: 1, context_after: 1 } }
  );
  return response.data;
}

// ============================================================================
// Group Interfaces and Functions
// ============================================================================

export interface Group {
  id: number;
  name: string;
  description: string | null;
  created_at: string;
  org_id: number;
  organization_name: string;
}

export interface GroupCreateRequest {
  name: string;
  description: string | null;
  org_id?: number | null;
}

export interface GroupUpdateRequest {
  name: string;
  description: string | null;
}

export interface GroupListResponse {
  groups: Group[];
  total: number;
  page: number;
  per_page: number;
}

export interface GroupMember {
  id: number;
  username: string;
  full_name: string | null;
}

// ============================================================================
// User Interfaces and Functions
// ============================================================================

export interface User {
  id: number;
  email: string;
  full_name: string | null;
  is_active: boolean;
  is_superuser: boolean;
  created_at: string;
  updated_at: string;
}

export interface UserListItem {
  id: number;
  username: string;
  full_name: string | null;
  role: string;
  is_active: boolean;
}

// ============================================================================
// Vault-Group Interfaces and Functions
// ============================================================================

export interface GroupVault {
  id: number;
  name: string;
  org_id: number | null;
  permission: string;
}

export interface VaultAccessItem {
  vault_id: number;
  permission: string;
}

export interface VaultGroupAccess {
  group_id: number;
  permission: string;
}

export default apiClient;
