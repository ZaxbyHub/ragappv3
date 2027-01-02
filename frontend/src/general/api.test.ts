import { afterEach, describe, expect, it, vi } from 'vitest'
import { createGeneralChatClient, GeneralChatApi } from './api'
import type { GeneralTurnEvent } from './types'

afterEach(() => vi.unstubAllGlobals())

describe('General Chat API transport', () => {
  it('aborts uploads, mutations and workspace reads only for the closed view', async () => {
    const signals: AbortSignal[] = []
    const fetcher = vi.fn((_url: string, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
      const signal = init.signal!
      signals.push(signal)
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }))
    vi.stubGlobal('fetch', fetcher)
    const owner = new GeneralChatApi('owner')
    const peer = new GeneralChatApi('peer')
    const read = new AbortController()
    const own = [
      owner.uploadFile('thread', new File(['data'], 'draft.txt')),
      owner.setMode('thread', 'off'),
      owner.createThread(),
      owner.deleteThread('thread'),
      owner.deleteFile('thread', 1),
      owner.workspace.request('/projects', { signal: read.signal }),
      owner.download('/threads/thread/attachments/1/download'),
    ]
    const settled = Promise.allSettled(own)
    const other = peer.getConfig()
    const closedPeer = expect(other).rejects.toMatchObject({ name: 'AbortError' })
    expect(signals).toHaveLength(own.length + 1)
    owner.setViewActive(false)
    expect(signals.slice(0, -1).every((signal) => signal.aborted)).toBe(true)
    expect(signals[own.length].aborted).toBe(false)
    expect(read.signal.aborted).toBe(false)
    for (const outcome of await settled) expect(outcome).toMatchObject({ status: 'rejected', reason: { name: 'AbortError' } })
    await expect(owner.listThreads()).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetcher).toHaveBeenCalledTimes(own.length + 1)
    peer.setViewActive(false)
    await closedPeer

    owner.setViewActive(true)
    const next = new AbortController()
    const pending = owner.getThread('next', next.signal)
    next.abort()
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    expect(signals[own.length + 1].aborted).toBe(true)
    expect(signals[0].aborted).toBe(true)
  })

  it('uses the embedded prefix and persists the selected mode without cookies', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ mode: 'off' }) })
    vi.stubGlobal('fetch', fetchMock)
    await createGeneralChatClient('scoped-grant', '/meridian/api/general/').setMode?.('thread/1', 'off')
    expect(fetchMock).toHaveBeenCalledWith('/meridian/api/general/threads/thread%2F1/mode', expect.objectContaining({
      method: 'POST', credentials: 'omit', body: JSON.stringify({ mode: 'off' }),
      headers: expect.objectContaining({ Authorization: 'Bearer scoped-grant' }),
    }))
  })
  it('reconciles the previous request only on the selected thread read', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ messages: [] }) })
    vi.stubGlobal('fetch', fetchMock)
    const client = createGeneralChatClient('scoped-grant', '/meridian/api/general/')
    await client.getThread('first', undefined, 'request-identifier-001')
    await client.getThread('second')
    expect(fetchMock.mock.calls[0][0]).toBe('/meridian/api/general/threads/first')
    expect(new Headers(fetchMock.mock.calls[0][1].headers).get('x-general-reconcile')).toBe('request-identifier-001')
    expect(new Headers(fetchMock.mock.calls[1][1].headers).has('x-general-reconcile')).toBe(false)
    expect(fetchMock.mock.calls[0][1].credentials).toBe('omit')
  })

  it('uses only the original answer reference for Continue and consumes the length terminal event', async () => {
    const received: GeneralTurnEvent[] = []
    const terminal = { type: 'incomplete', reason: 'length' }
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(terminal) + '\n'))
    vi.stubGlobal('fetch', fetchMock)
    await new GeneralChatApi('launch-token').turn('thread', {
      message: 'Continue the interrupted answer.', mode: 'off', model: 'now-selected',
      project_revision: 'local-edit', request_key: 'request-identifier-001', continue_from: 42,
    }, new AbortController().signal, event => received.push(event))
    expect(received).toEqual([terminal])
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      message: 'Continue the interrupted answer.', request_key: 'request-identifier-001', continue_from: 42,
    })
  })

  it('recognizes an active turn and preserves the minimal selection payload across exact retries', async () => {
    const terminal = { type: 'incomplete', reason: 'length' }
    const selection = { path: 'notes.txt', startLine: 4, endLine: 5, text: 'exact selected text' }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: { code: 'turn_active', message: 'private server text' } }), {
        status: 409, headers: { 'Content-Type': 'application/json' },
      }))
      .mockResolvedValueOnce(new Response(JSON.stringify(terminal) + '\n'))
    vi.stubGlobal('fetch', fetchMock)
    const input = {
      message: 'Continue the interrupted answer.', mode: 'off', model: 'now-selected',
      project_revision: 'newer-revision', selected_paths: ['other.txt'], timezone: 'UTC', as_of: '2026-12-31',
      request_key: 'request-identifier-002', continue_from: 42, after_event: 7, selection,
    }
    const client = new GeneralChatApi('launch-token')
    await expect(client.turn('thread', input, new AbortController().signal, () => undefined)).rejects.toMatchObject({
      status: 409, code: 'turn_active', message: 'General Chat request failed (409).',
    })
    await client.turn('thread', input, new AbortController().signal, () => undefined)
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      message: 'Continue the interrupted answer.', request_key: 'request-identifier-002',
      continue_from: 42, after_event: 7, selection,
    })
    expect(fetchMock.mock.calls[1][1].body).toBe(fetchMock.mock.calls[0][1].body)
  })

  it.each([
    ['thread already has an active turn', 'turn_active'],
    ['The selection or project changed. Select the original draft text to continue.', undefined],
  ])('recognizes only the legacy busy conflict (%s)', async (detail, code) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail }), {
      status: 409, headers: { 'Content-Type': 'application/json' },
    })))
    const client = new GeneralChatApi('launch-token')
    await expect(client.turn('thread', {
      message: 'Continue the interrupted answer.', request_key: 'request-identifier-003', continue_from: 42,
      model: 'local', mode: 'off',
    }, new AbortController().signal, () => undefined)).rejects.toMatchObject({ status: 409, code })
  })

  it('uses the bearer token without sending cookies', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ models: ['local-llama'], web_available: true }),
    })
    vi.stubGlobal('fetch', fetchMock)

    const config = await new GeneralChatApi('launch-token').getConfig()

    expect(config.models).toEqual(['local-llama'])
    expect(fetchMock).toHaveBeenCalledWith('/api/general/config', expect.objectContaining({
      credentials: 'omit',
      headers: expect.objectContaining({ Authorization: 'Bearer launch-token' }),
    }))
  })

  it('keeps authorization codes from JSON errors with their request path', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      headers: new Headers({ 'content-type': 'application/json; charset=utf-8' }),
      json: async () => ({ code: 'authorization_unavailable', detail: 'Grant unavailable.' }),
    })
    vi.stubGlobal('fetch', fetchMock)

    await expect(new GeneralChatApi('expired-grant').getConfig()).rejects.toMatchObject({
      status: 503,
      code: 'authorization_unavailable',
      path: '/config',
      message: 'Grant unavailable.',
    })
  })

  it('keeps the encoded turn path on authorization errors', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      headers: new Headers({ 'content-type': 'application/json' }),
      json: async () => ({ code: 'authorization_unavailable', detail: 'Grant unavailable.' }),
    })
    vi.stubGlobal('fetch', fetchMock)

    await expect(new GeneralChatApi('expired-grant').turn(
      'thread/one',
      { message: 'Ask', model: 'local-llama', mode: 'auto' },
      new AbortController().signal,
      vi.fn(),
    )).rejects.toMatchObject({
      status: 503,
      code: 'authorization_unavailable',
      path: '/threads/thread%2Fone/turn',
    })
  })

  it('does not treat a code on a non-JSON error as machine-readable', async () => {
    const json = vi.fn().mockResolvedValue({ code: 'authorization_unavailable' })
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 503,
      headers: new Headers({ 'content-type': 'text/plain' }),
      json,
    })
    vi.stubGlobal('fetch', fetchMock)

    await expect(new GeneralChatApi('scoped-grant').getConfig()).rejects.toMatchObject({
      status: 503,
      code: undefined,
      path: '/config',
    })
    expect(json).not.toHaveBeenCalled()
  })

  it('preserves persisted research feedback when a thread is reopened', async () => {
    const researchStatus = {
      type: 'research_status',
      code: 'planner_unavailable',
      text: 'The local planner could not finish.',
      changed: 1,
      dropped: 2,
      retryable: true,
    }
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({
        id: 'thread-1',
        title: 'A saved conversation',
        mode: 'auto',
        updated_at: 1_800_000_000,
        files: [],
        messages: [
          { role: 'assistant', content: 'A local answer.', sources: [], queries: [], warnings: ['The answer may be incomplete.'], research_status: researchStatus },
          { role: 'assistant', content: 'An older answer.', sources: [], queries: [] },
        ],
      }),
    })
    vi.stubGlobal('fetch', fetchMock)

    const thread = await new GeneralChatApi('thread-token').getThread('thread-1')

    expect(thread.messages[0]).toMatchObject({ warnings: ['The answer may be incomplete.'], research_status: researchStatus })
    expect(thread.messages[1]).not.toHaveProperty('research_status')
    expect(thread.messages[1]).not.toHaveProperty('warnings')
  })

  it('parses split NDJSON events and sends the selected turn mode', async () => {
    const payload = [
      JSON.stringify({ type: 'progress', text: 'Searching' }),
      JSON.stringify({ type: 'query', text: 'recent examples' }),
      JSON.stringify({ type: 'source', id: 1, title: 'Example', url: 'https://example.test' }),
      JSON.stringify({ type: 'delta', text: 'A short answer.' }),
      JSON.stringify({ type: 'done' }),
    ].join('\n') + '\n'
    const encoded = new TextEncoder().encode(payload)
    const splitAt = Math.floor(encoded.length / 2)
    const chunks = [encoded.slice(0, splitAt), encoded.slice(splitAt)]
    const read = vi.fn()
      .mockResolvedValueOnce({ value: chunks[0], done: false })
      .mockResolvedValueOnce({ value: chunks[1], done: false })
      .mockResolvedValueOnce({ value: undefined, done: true })
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      body: { getReader: () => ({ read, releaseLock: vi.fn() }) },
    })
    vi.stubGlobal('fetch', fetchMock)
    const events: GeneralTurnEvent[] = []

    await new GeneralChatApi('thread-token').turn(
      'thread/one',
      { message: 'Compare these', model: 'local-llama', mode: 'auto' },
      new AbortController().signal,
      (event) => events.push(event),
    )

    expect(events.map((event) => event.type)).toEqual(['progress', 'query', 'source', 'delta', 'done'])
    expect(fetchMock).toHaveBeenCalledWith('/api/general/threads/thread%2Fone/turn', expect.objectContaining({
      credentials: 'omit',
      body: JSON.stringify({ message: 'Compare these', model: 'local-llama', mode: 'auto' }),
      headers: expect.objectContaining({ Authorization: 'Bearer thread-token', Accept: 'application/x-ndjson' }),
    }))
  })

  it('treats an error event as terminal without requiring a done event', async () => {
    const errorEvent: GeneralTurnEvent = { type: 'error', text: 'The provider stopped before finishing this answer.' }
    const encoded = new TextEncoder().encode(`${JSON.stringify(errorEvent)}\n`)
    const read = vi.fn().mockResolvedValueOnce({ value: encoded, done: false })
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      body: { getReader: () => ({ read, releaseLock: vi.fn() }) },
    })
    vi.stubGlobal('fetch', fetchMock)
    const events: GeneralTurnEvent[] = []

    await new GeneralChatApi('thread-token').turn(
      'thread-1',
      { message: 'Ask a question', model: 'local-llama', mode: 'auto' },
      new AbortController().signal,
      (event) => events.push(event),
    )

    expect(events).toEqual([errorEvent])
    expect(read).toHaveBeenCalledTimes(1)
  })
})
