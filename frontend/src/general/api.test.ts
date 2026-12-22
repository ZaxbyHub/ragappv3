import { afterEach, describe, expect, it, vi } from 'vitest'
import { createGeneralChatClient, GeneralChatApi } from './api'
import type { GeneralTurnEvent } from './types'

afterEach(() => vi.unstubAllGlobals())

describe('General Chat API transport', () => {
  it('uses the embedded prefix and persists the selected mode without cookies', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ mode: 'off' }) })
    vi.stubGlobal('fetch', fetchMock)
    await createGeneralChatClient('scoped-grant', '/meridian/api/general/').setMode?.('thread/1', 'off')
    expect(fetchMock).toHaveBeenCalledWith('/meridian/api/general/threads/thread%2F1/mode', expect.objectContaining({
      method: 'POST', credentials: 'omit', body: JSON.stringify({ mode: 'off' }),
      headers: expect.objectContaining({ Authorization: 'Bearer scoped-grant' }),
    }))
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
