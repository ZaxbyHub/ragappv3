import type {
  GeneralChatClient,
  GeneralConfig,
  GeneralFile,
  GeneralMode,
  GeneralThread,
  GeneralThreadDetails,
  GeneralTurnEvent,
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
  constructor(private readonly token: string, private readonly baseUrl = '/api/general') {}

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
      headers: {
        Authorization: `Bearer ${this.token}`,
        ...(init.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
        ...init.headers,
      },
    })
    if (!response.ok) throw await this.toApiError(response, path)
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

  createThread(signal?: AbortSignal): Promise<GeneralThread> {
    return this.request('/threads', { method: 'POST', body: '{}', signal })
  }

  getThread(id: string, signal?: AbortSignal): Promise<GeneralThreadDetails> {
    return this.request(`/threads/${encodeURIComponent(id)}`, { signal })
  }

  deleteThread(id: string, signal?: AbortSignal): Promise<void> {
    return this.request(`/threads/${encodeURIComponent(id)}`, { method: 'DELETE', signal })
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

  plan(id: string, message: string, model: string, signal?: AbortSignal): Promise<{ plan: string }> {
    return this.request(`/threads/${encodeURIComponent(id)}/plan`, {
      method: 'POST',
      body: JSON.stringify({ message, model, mode: 'deep' }),
      signal,
    })
  }

  async turn(
    id: string,
    input: { message: string; model: string; mode: GeneralMode; plan?: string },
    signal: AbortSignal,
    onEvent: (event: GeneralTurnEvent) => void,
  ): Promise<void> {
    const path = `/threads/${encodeURIComponent(id)}/turn`
    const response = await fetch(`${this.baseUrl}${path}`, {
      method: 'POST',
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
      headers: {
        Authorization: `Bearer ${this.token}`,
        'Content-Type': 'application/json',
        Accept: 'application/x-ndjson',
      },
      body: JSON.stringify(input),
      signal,
    })
    if (!response.ok) throw await this.toApiError(response, path)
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
      if (event.type === 'done' || event.type === 'error') complete = true
    }

    try {
      while (!complete) {
        const { value, done } = await reader.read()
        if (done) break
        buffered += decoder.decode(value, { stream: true })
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
      reader.releaseLock()
    }
  }
}

export function createGeneralChatClient(token: string, baseUrl = '/api/general'): GeneralChatClient {
  return new GeneralChatApi(token, baseUrl.replace(/\/$/, ''))
}
