import type {
  ChatContext,
  ChatTurn,
  GeneralChatClient,
  GeneralConfig,
  GeneralFile,
  GeneralMode,
  GeneralPlanResult,
  GeneralThread,
  GeneralThreadDetails,
  GeneralTurnEvent,
  ThreadOptions,
} from './types'

export class GeneralChatApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
    readonly path?: string,
  ) {
    super(message)
    this.name = 'GeneralChatApiError'
  }
}

export class GeneralChatApi implements GeneralChatClient {
  private readonly temporary = new Set<string>()
  private view = new AbortController()

  setViewActive(active: boolean): void {
    if (!active) this.view.abort()
    // React may mount the same client again after a development cleanup.
    else if (this.view.signal.aborted) this.view = new AbortController()
  }

  get workspace() { return this }

  constructor(private readonly token: string, private readonly baseUrl = '/api/general') {}

  private async fetchScoped(path: string, init: RequestInit = {}): Promise<Response> {
    if (!/^\/(?:[a-z0-9_/.-]|%[0-9a-f]{2})+$/i.test(path) || path.includes('..') || path.includes('//') || /%2e/i.test(path)) {
      throw new GeneralChatApiError('Invalid chat operation.', 400)
    }
    const id = /^\/threads\/([^/]+)/.exec(path)?.[1]
    // Multipart uploads and workspace calls end with their owning view.
    // A per-request signal still lets Stop cancel just one operation.
    const owner = this.view.signal
    const signal = init.signal ? AbortSignal.any([owner, init.signal]) : owner
    signal.throwIfAborted()
    const headers = new Headers(init.headers)
    headers.delete('Authorization')
    const accept = headers.get('Accept')
    headers.delete('Accept')
    if (!(init.body instanceof FormData)) headers.set('Content-Type', 'application/json')
    if (id && this.temporary.has(id)) headers.set('X-General-Temporary', '1')
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      signal,
      cache: 'no-store',
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
      headers: { ...Object.fromEntries(headers.entries()), Authorization: `Bearer ${this.token}`, ...(accept ? { Accept: accept } : {}) },
    })
    signal.throwIfAborted()
    if (!response.ok) throw await this.toApiError(response, path)
    return response
  }

  async download(path: string, init: RequestInit = {}): Promise<Blob> {
    const response = await this.fetchScoped(path, init)
    const type = response.headers.get('content-type')?.split(';')[0]
    if (type !== 'application/octet-stream' && type !== 'application/zip') {
      throw new GeneralChatApiError('Unexpected file response.', response.status)
    }
    return response.blob()
  }

  async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await this.fetchScoped(path, init)
    if (response.status === 204) return undefined as T
    return (await response.json()) as T
  }

  private async toApiError(response: Response, path: string): Promise<GeneralChatApiError> {
    let message = `General Chat request failed (${response.status}).`
    let code: string | undefined
    const contentType = response.headers.get('content-type')?.split(';', 1)[0].trim().toLowerCase() ?? ''
    if (contentType === 'application/json' || contentType.endsWith('+json')) {
      try {
        const payload = (await response.json()) as { code?: unknown; detail?: unknown; message?: unknown }
        if (typeof payload.detail === 'string') message = payload.detail
        else if (typeof payload.message === 'string') message = payload.message
        if (typeof payload.code === 'string') code = payload.code
        // Compatibility with the older turn route's one explicit busy response.
        if (response.status === 409 && payload.detail === 'thread already has an active turn') {
          code = 'turn_active'
        }
        if (typeof payload.detail === 'object' && payload.detail !== null && !Array.isArray(payload.detail)) {
          const detail = payload.detail as { code?: unknown }
          if (detail.code === 'turn_active') code = 'turn_active'
        }
      } catch {
        // Keep a bounded, useful message when the server returns malformed JSON.
      }
    }
    return new GeneralChatApiError(message, response.status, code, path)
  }

  getConfig(signal?: AbortSignal): Promise<GeneralConfig> {
    return this.request('/config', { signal })
  }

  listThreads(signal?: AbortSignal): Promise<GeneralThread[]> {
    return this.request('/threads', { signal })
  }

  async createThread(signal?: AbortSignal, options: ThreadOptions = {}): Promise<GeneralThread> {
    const result = await this.request<GeneralThread>('/threads', {
      method: 'POST', body: JSON.stringify({ project_id: options.project_id }), signal,
      ...(options.temporary ? { headers: { 'X-General-Temporary': '1' } } : {}),
    })
    if (options.temporary) {
      if (!result.temporary) throw new GeneralChatApiError('Temporary conversation unavailable.', 409)
      this.temporary.add(result.id)
    }
    return result
  }

  getThread(id: string, signal?: AbortSignal, reconcileKey?: string): Promise<GeneralThreadDetails> {
    return this.request(`/threads/${encodeURIComponent(id)}`, {
      signal, ...(reconcileKey && { headers: { 'X-General-Reconcile': reconcileKey } }),
    })
  }

  async deleteThread(id: string, signal?: AbortSignal): Promise<void> {
    await this.request(`/threads/${encodeURIComponent(id)}`, { method: 'DELETE', signal })
    this.temporary.delete(id)
  }

  setMode(id: string, mode: GeneralMode): Promise<{ mode: GeneralMode }> {
    return this.request(`/threads/${encodeURIComponent(id)}/mode`, { method: 'POST', body: JSON.stringify({ mode }) })
  }

  async uploadFile(id: string, file: File): Promise<GeneralFile> {
    const body = new FormData()
    body.append('file', file)
    return this.request(`/threads/${encodeURIComponent(id)}/files`, { method: 'POST', body })
  }

  deleteFile(id: string, fileId: number): Promise<void> {
    return this.request(`/threads/${encodeURIComponent(id)}/files/${encodeURIComponent(fileId)}`, {
      method: 'DELETE',
    })
  }

  plan(id: string, message: string, model: string, signal?: AbortSignal, context: ChatContext = {}): Promise<GeneralPlanResult> {
    return this.request(`/threads/${encodeURIComponent(id)}/plan`, {
      method: 'POST',
      body: JSON.stringify({ ...context, message, model, mode: 'deep' }),
      signal,
    })
  }

  async turn(
    id: string,
    input: ChatTurn,
    signal: AbortSignal,
    onEvent: (event: GeneralTurnEvent) => void,
  ): Promise<void> {
    const owner = this.view.signal
    let last = input.after_event ?? 0
    let terminal = false
    const accept = (event: GeneralTurnEvent) => {
      owner.throwIfAborted()
      if (event.seq !== undefined) {
        if (!Number.isSafeInteger(event.seq) || event.seq < 1 || event.turn_id !== input.request_key) {
          throw new GeneralChatApiError('Unexpected conversation event.', 502)
        }
        if (event.seq <= last) return
        if (event.seq !== last + 1) throw new GeneralChatApiError('A response event is missing.', 502)
        last = event.seq
      }
      terminal = event.type === 'done' || event.type === 'error' || event.type === 'incomplete'
      onEvent(event)
    }
    try {
      await this.readTurn(id, input, signal, accept)
    } catch (error) {
      // Only a committed reply can be replayed. Never submit a new turn on
      // network failure, cancellation, rejected auth or an unsequenced stream.
      if (!input.request_key || !last || terminal || signal.aborted || owner.aborted ||
        (error instanceof GeneralChatApiError && error.status !== 200)) throw error
      await this.readTurn(id, { ...input, after_event: last }, signal, accept)
    }
  }

  private async readTurn(
    id: string,
    input: ChatTurn,
    signal: AbortSignal,
    onEvent: (event: GeneralTurnEvent) => void,
  ): Promise<void> {
    const path = `/threads/${encodeURIComponent(id)}/turn`
    // Continue is bound to the saved answer's original model, project and
    // evidence. Only its exact selection may be added to the saved answer reference.
    const payload = input.continue_from === undefined ? input : {
      message: input.message, continue_from: input.continue_from, request_key: input.request_key,
      after_event: input.after_event,
      ...(input.selection === undefined ? {} : { selection: input.selection }),
    }
    const response = await this.fetchScoped(path, {
      method: 'POST',
      headers: { Accept: 'application/x-ndjson' },
      body: JSON.stringify(payload),
      signal,
    })
    if (!response.body) throw new GeneralChatApiError('The response stream is unavailable.', response.status)

    const reader = response.body.getReader()
    const decoder = new TextDecoder()
    let buffered = ''
    let complete = false

    const dispatchLine = (line: string) => {
      if (!line.trim()) return
      let event: GeneralTurnEvent
      try {
        event = JSON.parse(line) as GeneralTurnEvent
      } catch {
        throw new GeneralChatApiError('The response stream contained invalid data.', response.status)
      }
      if (!event || typeof event !== 'object' || typeof event.type !== 'string') {
        throw new GeneralChatApiError('The response stream contained an unknown event.', response.status)
      }
      onEvent(event)
      if (event.type === 'done' || event.type === 'error' || event.type === 'incomplete') complete = true
    }

    try {
      while (!complete) {
        const { value, done } = await reader.read()
        if (done) break
        buffered += decoder.decode(value, { stream: true })
        if (buffered.length > 4_000_000) throw new GeneralChatApiError('Response event too large.', 502)
        const lines = buffered.split('\n')
        buffered = lines.pop() ?? ''
        for (const line of lines) {
          dispatchLine(line.replace(/\r$/, ''))
          if (complete) break
        }
      }
      buffered += decoder.decode()
      if (!complete && buffered.trim()) dispatchLine(buffered.replace(/\r$/, ''))
      if (!complete) throw new GeneralChatApiError('The response ended before it was complete.', response.status)
    } finally {
      if (!complete) await reader.cancel?.().catch(() => undefined)
      reader.releaseLock()
    }
  }
}

export function createGeneralChatClient(token: string, baseUrl = '/api/general'): GeneralChatClient {
  return new GeneralChatApi(token, baseUrl.replace(/\/$/, ''))
}
