import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { GeneralChat } from './GeneralChat'
import { GeneralChatApi, GeneralChatApiError } from './api'
import type { GeneralChatClient, GeneralConfig, GeneralThread, GeneralTurnEvent } from './types'

function makeThread(id = 'thread-1'): GeneralThread {
  return { id, title: 'New conversation', mode: 'auto', updated_at: 1_800_000_000 }
}

function makeWorkspace(withProject = false): NonNullable<GeneralChatClient['workspace']> {
  const projectSnapshot = {
    project_id: 'project', revision_id: 'revision', parent: null, head: 'revision', manifest_digest: 'digest',
    instructions: '', selected_paths: [],
    files: [{ path: 'notes.txt', media_type: 'text/plain', size: 14, sha256: 'content', content_base64: 'b3JpZ2luYWwgcmFuZ2U=' }],
  }
  const request = vi.fn().mockImplementation(async (path: string) => {
    if (path === '/projects') return withProject ? [{ id: 'project', name: 'Linked project', head: 'revision' }] : []
    if (path === '/projects/project') return projectSnapshot
    if (path === '/projects/project/revisions') return []
    if (path === '/projects/project/runs') return []
    if (path === '/preferences') return {}
    if (path === '/tools') return {
      documents: [], vision: false, ocr: false, image: false, transcription: false, speech: false,
      video: false, execution: [],
    }
    throw new Error(`Unexpected workspace request ${path}`)
  })
  return { request, download: vi.fn() }
}

function makeClient(overrides: Partial<GeneralChatClient> = {}): GeneralChatClient {
  return {
    getConfig: vi.fn().mockResolvedValue({ models: ['local-llama'], web_available: true }),
    listThreads: vi.fn().mockResolvedValue([]),
    createThread: vi.fn().mockResolvedValue(makeThread()),
    getThread: vi.fn().mockImplementation(async (id: string) => ({ ...makeThread(id), messages: [], files: [] })),
    deleteThread: vi.fn().mockResolvedValue(undefined),
    uploadFile: vi.fn().mockImplementation(async (_id: string, file: File) => ({ id: 7, name: file.name })),
    deleteFile: vi.fn().mockResolvedValue(undefined),
    plan: vi.fn().mockResolvedValue({ plan: '1. Compare current sources.\n2. Summarize the evidence.' }),
    turn: vi.fn().mockResolvedValue(undefined),
    ...overrides,
  }
}

describe('General Chat isolated workspace', () => {
  it('keeps a local answer streaming when a session check confirms Web off', async () => {
    const signals: AbortSignal[] = []
    let finish!: () => void
    const pending = new Promise<void>((resolve) => { finish = resolve })
    const getConfig = vi.fn().mockResolvedValue({
      models: ['local-llama'], web_available: true, web_off: true,
    })
    const api = makeClient({
      getConfig,
      turn: async (_id, input, signal, onEvent) => {
        expect(input.mode).toBe('off')
        signals.push(signal)
        onEvent({ type: 'delta', text: 'Starting locally.' })
        await pending
        onEvent({ type: 'delta', text: ' Finished locally.' })
        onEvent({ type: 'done' })
      },
    })
    render(<GeneralChat api={api} />)
    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Write a short note for my friend.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(signals).toHaveLength(1))
    const checks = getConfig.mock.calls.length
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    expect(getConfig.mock.calls.length).toBeGreaterThan(checks)
    expect(signals[0]?.aborted).toBe(false)
    await act(async () => { finish() })
    expect(await screen.findByText(/Finished locally/)).toBeVisible()
  })

  it('closes an active multipart request on unmount without starting another upload', async ({ onTestFinished }) => {
    const transport = new GeneralChatApi('first-view')
    const thread = makeThread()
    const calls: AbortSignal[] = []
    const fetcher = vi.fn((_url: string, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
      const signal = init.signal!
      calls.push(signal)
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }))
    vi.stubGlobal('fetch', fetcher)
    onTestFinished(() => vi.unstubAllGlobals())
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      setViewActive: (active) => transport.setViewActive(active),
      uploadFile: vi.fn(transport.uploadFile.bind(transport)),
    })
    const view = render(<GeneralChat api={api} embedded />)
    await screen.findByRole('heading', { name: 'New conversation' })
    fireEvent.change(screen.getByLabelText('Choose files to attach'), {
      target: { files: [new File(['first'], 'one.txt'), new File(['second'], 'two.txt')] },
    })
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1))
    expect(calls[0].aborted).toBe(false)
    expect(fetcher.mock.calls[0][1].body).toBeInstanceOf(FormData)
    view.unmount()
    expect(calls[0].aborted).toBe(true)
    await expect(fetcher.mock.results[0].value).rejects.toMatchObject({ name: 'AbortError' })
    expect(api.uploadFile).toHaveBeenCalledTimes(1)
  })

  it('remembers Web off before a first turn across revisits', async ({ onTestFinished }) => {
    const key = 'gc-web-off:test-owner'
    // The shared setup intentionally provides a non-persisting storage mock.
    const values = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (name: string) => values.get(name) ?? null,
      setItem: (name: string, value: string) => values.set(name, value),
    })
    onTestFinished(() => { vi.unstubAllGlobals() })
    const api = makeClient({ getConfig: vi.fn().mockResolvedValue({ models: ['local-llama'], web_available: true, preference_key: 'test-owner' }) })
    const view = render(<GeneralChat api={api} embedded />)
    await waitFor(() => expect(screen.getByLabelText('Web research mode')).toBeEnabled())
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'off' } })
    expect(localStorage.getItem(key)).toBe('1')
    view.unmount()
    render(<GeneralChat api={api} embedded />)
    await waitFor(() => expect(screen.getByLabelText('Web research mode')).toBeEnabled())
    expect(screen.getByLabelText('Web research mode')).toHaveValue('off')
    expect(api.turn).not.toHaveBeenCalled()
  })

  it('keeps Web research off when browser storage denies the preference read', async ({ onTestFinished }) => {
    vi.stubGlobal('localStorage', {
      getItem: () => { throw new DOMException('Storage is disabled', 'SecurityError') },
      setItem: () => { throw new DOMException('Storage is disabled', 'SecurityError') },
    })
    onTestFinished(() => { vi.unstubAllGlobals() })
    const api = makeClient({ getConfig: vi.fn().mockResolvedValue({ models: ['local-llama'], web_available: true, preference_key: 'test-owner' }) })
    render(<GeneralChat api={api} embedded />)

    const mode = screen.getByLabelText('Web research mode')
    await waitFor(() => expect(mode).toHaveValue('off'))
    fireEvent.change(mode, { target: { value: 'deep' } })
    expect(mode).toHaveValue('off')
    expect(await screen.findByRole('alert')).toHaveTextContent('Browser storage is unavailable. Web research remains off.')
  })

  it('applies a Web-off preference from another tab and discards a pending plan', async ({ onTestFinished }) => {
    const values = new Map<string, string>()
    vi.stubGlobal('localStorage', {
      getItem: (name: string) => values.get(name) ?? null,
      setItem: (name: string, value: string) => values.set(name, value),
    })
    onTestFinished(() => { vi.unstubAllGlobals() })
    const api = makeClient({
      getConfig: vi.fn().mockResolvedValue({ models: ['local-llama'], web_available: true, preference_key: 'test-owner' }),
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Research this topic' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByLabelText('Edit research plan')

    fireEvent(window, new StorageEvent('storage', { key: 'gc-web-off:test-owner', newValue: '1' }))

    expect(screen.getByLabelText('Web research mode')).toHaveValue('off')
    expect(screen.queryByLabelText('Edit research plan')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Message General Chat')).toHaveValue('Research this topic')
  })

  it('keeps an edited plan during temporary web unavailability', async () => {
    const available = { models: ['local-llama'], web_available: true }
    const getConfig = vi.fn().mockResolvedValue(available)
    const api = makeClient({ getConfig })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    const mode = screen.getByLabelText('Web research mode')
    fireEvent.change(mode, { target: { value: 'deep' } })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Research this topic' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    const plan = await screen.findByLabelText('Edit research plan')
    fireEvent.change(plan, { target: { value: 'Search official sources only' } })

    getConfig.mockResolvedValue({ ...available, web_available: false })
    fireEvent(window, new Event('focus'))
    const start = screen.getByRole('button', { name: 'Start research' })
    await waitFor(() => expect(start).toBeDisabled())
    expect(plan).toHaveValue('Search official sources only')
    expect(mode).toHaveValue('deep')
    expect(api.turn).not.toHaveBeenCalled()

    getConfig.mockResolvedValue(available)
    fireEvent(window, new Event('focus'))
    await waitFor(() => expect(start).toBeEnabled())
    expect(plan).toHaveValue('Search official sources only')
  })

  it('clears a transcript when the relay reports authorization unavailable', async () => {
    const reopen = vi.fn()
    const thread = makeThread()
    const getConfig = vi.fn().mockResolvedValueOnce({ models: ['local-llama'], web_available: true }).mockRejectedValue(new GeneralChatApiError('Unavailable', 503, 'authorization_unavailable'))
    const api = makeClient({ getConfig, listThreads: vi.fn().mockResolvedValue([thread]), getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [{ role: 'assistant', content: 'Private transcript', sources: [], queries: [] }] }) })
    render(<GeneralChat api={api} embedded onReopen={reopen} />)
    expect(await screen.findByText('Private transcript')).toBeVisible()
    fireEvent.focus(window)
    await waitFor(() => expect(screen.queryByText('Private transcript')).not.toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Reopen General Chat' }))
    expect(reopen).toHaveBeenCalledOnce()
  })

  it('keeps the selection, draft, and edited plan through repeated network failures', async () => {
    const thread = makeThread()
    const getConfig = vi.fn().mockResolvedValueOnce({ models: ['local-llama'], web_available: true }).mockRejectedValue(new TypeError('offline'))
    const api = makeClient({
      getConfig,
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [{ role: 'assistant', content: 'Saved conversation', sources: [], queries: [] }] }),
      plan: vi.fn().mockResolvedValue({ plan: 'Initial plan.' }),
    })
    render(<GeneralChat api={api} />)
    expect(await screen.findByText('Saved conversation')).toBeVisible()
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Research this carefully' } })
    const send = screen.getByRole('button', { name: 'Send message' })
    await waitFor(() => expect(send).toBeEnabled())
    expect(screen.getByLabelText('Web research mode')).toHaveValue('deep')
    fireEvent.click(send)
    const planEditor = await screen.findByLabelText('Edit research plan')
    expect(api.plan).toHaveBeenCalledOnce()
    fireEvent.change(planEditor, { target: { value: 'Keep this edited plan.' } })

    fireEvent.focus(window)
    await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(2))
    expect(await screen.findByText('Connection interrupted. Reconnecting…')).toHaveAttribute('role', 'status')
    fireEvent.focus(window)
    await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(3))

    expect(screen.queryByText('Your General Chat session ended')).not.toBeInTheDocument()
    expect(composer).toHaveValue('Research this carefully')
    expect(planEditor).toHaveValue('Keep this edited plan.')
    expect(screen.getByText('Saved conversation')).toBeVisible()
    expect(screen.getByText('Connection interrupted. Reconnecting…')).toHaveAttribute('role', 'status')
  })

  it('warns before the session ends', async () => {
    const grantStartedAt = Date.parse('2026-12-31T12:00:00Z')
    let now = grantStartedAt
    const clock = vi.spyOn(Date, 'now').mockImplementation(() => now)
    try {
      const api = makeClient({
        getConfig: vi.fn().mockImplementation(async () => ({
          models: ['local-llama'], web_available: true,
          grant_expires_in_seconds: Math.max(0, 30 * 60 - (Date.now() - grantStartedAt) / 1000),
        })),
      })
      const view = render(<GeneralChat api={api} embedded />)
      await act(async () => {
        for (let index = 0; index < 5; index += 1) await Promise.resolve()
      })
      expect(screen.getByRole('heading', { name: 'A space to think out loud' })).toBeVisible()

      now += 25 * 60 * 1000
      await act(async () => { window.dispatchEvent(new Event('focus')) })

      expect(screen.getByText(/your session ends soon/i)).toHaveAttribute('role', 'status')
      expect(screen.getByLabelText('Message General Chat')).toBeVisible()

      view.unmount()
      const reloaded = render(<GeneralChat api={api} embedded />)
      await act(async () => {
        for (let index = 0; index < 5; index += 1) await Promise.resolve()
      })
      expect(screen.getByText(/your session ends soon/i)).toHaveAttribute('role', 'status')
      now += 5 * 60 * 1000
      await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
      expect(screen.getByRole('heading', { name: 'Your General Chat session ended' })).toBeVisible()
      expect(screen.queryByLabelText('Message General Chat')).not.toBeInTheDocument()
      reloaded.unmount()
    } finally {
      clock.mockRestore()
    }
  })

  it('expires when the config endpoint is missing', async () => {
    const api = makeClient({ getConfig: vi.fn().mockRejectedValue(new GeneralChatApiError('Missing config', 404, undefined, '/config')) })
    render(<GeneralChat api={api} embedded />)

    const heading = await screen.findByRole('heading', { name: 'Your General Chat session ended' })
    expect(heading).toHaveFocus()
  })

  it('does not expire when only a conversation endpoint reports 404', async () => {
    const thread = makeThread()
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockRejectedValue(new GeneralChatApiError('Missing conversation', 404, undefined, '/threads/thread-1')),
    })
    render(<GeneralChat api={api} embedded />)

    expect(await screen.findByRole('alert')).toHaveTextContent('Missing conversation')
    expect(screen.getByRole('heading', { name: 'New conversation' })).toBeVisible()
    expect(screen.getByLabelText('Message General Chat')).toBeVisible()
    expect(screen.queryByText('Your General Chat session ended')).not.toBeInTheDocument()
  })

  it('keeps new conversation unavailable until initial config and history finish loading', async () => {
    let resolveConfig!: (config: GeneralConfig) => void
    const configRequest = new Promise<GeneralConfig>((resolve) => { resolveConfig = resolve })
    const createThread = vi.fn().mockResolvedValue(makeThread())
    const api = makeClient({ getConfig: vi.fn(() => configRequest), createThread })
    render(<GeneralChat api={api} embedded />)

    const newConversation = screen.getByRole('button', { name: 'New conversation' })
    expect(newConversation).toBeDisabled()

    await act(async () => {
      resolveConfig({ models: ['local-llama'], web_available: true })
      await configRequest
    })
    await waitFor(() => expect(newConversation).toBeEnabled())
    fireEvent.click(newConversation)

    await waitFor(() => expect(createThread).toHaveBeenCalledOnce())
    expect(screen.getByRole('heading', { name: 'New conversation' })).toBeVisible()
  })

  it('keeps the selected thread and draft after a research plan fails upstream', async () => {
    const thread = makeThread()
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      plan: vi.fn().mockRejectedValue(new GeneralChatApiError('Planner unavailable', 500)),
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Keep my plan request' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Planner unavailable')
    expect(composer).toHaveValue('Keep my plan request')
    expect(screen.getByRole('heading', { name: 'New conversation' })).toBeVisible()
    expect(screen.queryByText('Your General Chat session ended')).not.toBeInTheDocument()
  })

  it.each([502, 503])('keeps the selected thread and draft after upload status %s', async (status) => {
    const thread = makeThread()
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      uploadFile: vi.fn().mockRejectedValue(new GeneralChatApiError('Attachment service unavailable', status)),
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Keep this draft during upload' } })
    fireEvent.change(screen.getByLabelText('Choose files to attach'), {
      target: { files: [new File(['attachment'], 'notes.txt', { type: 'text/plain' })] },
    })

    expect(await screen.findByRole('alert')).toHaveTextContent('Attachment service unavailable')
    expect(composer).toHaveValue('Keep this draft during upload')
    expect(screen.getByRole('heading', { name: 'New conversation' })).toBeVisible()
    expect(screen.queryByText('Your General Chat session ended')).not.toBeInTheDocument()
  })

  it('offers Retry after a failed turn with the original request and without duplicating the question', async () => {
    const thread = makeThread()
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'query', text: 'Unverified search query' })
      emit({ type: 'source', id: 7, title: 'Unverified source', url: 'https://example.test/source' })
      emit({ type: 'delta', text: 'Partial answer' })
      emit({ type: 'error', text: 'The answer ended early.' })
    })
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Recovered answer' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      workspace: makeWorkspace(),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Keep this question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    const retry = await screen.findByRole('button', { name: 'Retry' })
    expect(screen.queryByText('Partial answer')).not.toBeInTheDocument()
    expect(screen.queryByText('Unverified search query')).not.toBeInTheDocument()
    expect(screen.queryByText('Unverified source')).not.toBeInTheDocument()
    expect(composer).toHaveValue('Keep this question')
    fireEvent.click(retry)

    await screen.findByText('Recovered answer')
    expect(turn).toHaveBeenCalledTimes(2)
    expect(turn.mock.calls[1][0]).toBe(thread.id)
    expect(turn.mock.calls[1][1]).toEqual(turn.mock.calls[0][1])
    expect(turn.mock.calls[1][1].request_key).toBeTruthy()
    expect(within(screen.getByRole('region', { name: 'Conversation' })).getAllByRole('article')).toHaveLength(2)
    expect(composer).toHaveValue('')
  })

  it('discards a partial answer after a thrown stream failure and retries the same request', async () => {
    const thread = makeThread()
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Unverified answer before disconnect.' })
      throw new Error('Transport disconnected')
    })
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Recovered after disconnect.' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      workspace: makeWorkspace(),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'One question only' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    const retry = await screen.findByRole('button', { name: 'Retry' })
    expect(screen.queryByText('Unverified answer before disconnect.')).not.toBeInTheDocument()
    expect(composer).toHaveValue('One question only')
    fireEvent.click(retry)

    await screen.findByText('Recovered after disconnect.')
    expect(turn).toHaveBeenCalledTimes(2)
    expect(turn.mock.calls[1][1]).toEqual(turn.mock.calls[0][1])
    expect(within(screen.getByRole('region', { name: 'Conversation' })).getAllByRole('article')).toHaveLength(2)
  })

  it('keeps a stopped deep turn retryable with its original plan and without duplicating the prompt', async () => {
    const thread = makeThread()
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockImplementationOnce(async (_id, _input, signal, emit) => {
      emit({ type: 'query', text: 'Unverified query before stop' })
      emit({ type: 'source', id: 8, title: 'Unverified source before stop', url: 'https://example.test/stop' })
      emit({ type: 'delta', text: 'Unverified answer before stop.' })
      await new Promise<void>((_resolve, reject) => {
        signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
      })
    })
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Recovered stopped answer.' })
      emit({ type: 'done' })
    })
    const plan = vi.fn().mockResolvedValue({ plan: 'Initial plan.' })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      workspace: makeWorkspace(),
      plan,
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    const modeControl = screen.getByLabelText('Web research mode')
    await waitFor(() => expect(modeControl).toBeEnabled())
    fireEvent.change(modeControl, { target: { value: 'deep' } })
    await waitFor(() => expect(modeControl).toHaveValue('deep'))
    fireEvent.change(composer, { target: { value: 'Research this carefully' } })
    const send = screen.getByRole('button', { name: 'Send message' })
    await waitFor(() => expect(send).toBeEnabled())
    expect(screen.getByLabelText('Web research mode')).toHaveValue('deep')
    expect(api.workspace?.request).toHaveBeenCalledWith('/preferences', {
      method: 'POST', body: JSON.stringify({ web_off: false }),
    })
    fireEvent.click(send)
    const planEditor = await screen.findByLabelText('Edit research plan')
    expect(plan).toHaveBeenCalledOnce()
    fireEvent.change(planEditor, { target: { value: 'Use the reviewed plan.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Start research' }))

    const stop = await screen.findByRole('button', { name: 'Stop response' })
    expect(screen.getByText('Unverified answer before stop.')).toBeInTheDocument()
    fireEvent.click(stop)

    const retry = await screen.findByRole('button', { name: 'Retry' })
    expect(screen.queryByText('Unverified answer before stop.')).not.toBeInTheDocument()
    expect(screen.queryByText('Unverified query before stop')).not.toBeInTheDocument()
    expect(screen.queryByText('Unverified source before stop')).not.toBeInTheDocument()
    expect(composer).toHaveValue('Research this carefully')
    fireEvent.click(retry)

    await screen.findByText('Recovered stopped answer.')
    expect(turn).toHaveBeenCalledTimes(2)
    expect(turn.mock.calls[1][1]).toEqual(turn.mock.calls[0][1])
    expect(turn.mock.calls[0][1]).toMatchObject({ mode: 'deep', plan: 'Use the reviewed plan.' })
    expect(turn.mock.calls[0][1].request_key).toBeTruthy()
    expect(plan).toHaveBeenCalledOnce()
    expect(within(screen.getByRole('region', { name: 'Conversation' })).getAllByRole('article')).toHaveLength(2)
  })

  it('keeps a duplicate-safe Retry after an uncertain network failure', async () => {
    const thread = makeThread()
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockRejectedValueOnce(new TypeError('offline'))
    turn.mockRejectedValueOnce(new GeneralChatApiError('Still in progress', 409))
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Recovered after reconnect' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      workspace: makeWorkspace(),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'One question only' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('offline')
    expect(composer).toHaveValue('One question only')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Still in progress')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await screen.findByText('Recovered after reconnect')
    expect(turn).toHaveBeenCalledTimes(3)
    expect(turn.mock.calls[1][1]).toEqual(turn.mock.calls[0][1])
    expect(turn.mock.calls[2][1]).toEqual(turn.mock.calls[0][1])
    expect(within(screen.getByRole('region', { name: 'Conversation' })).getAllByRole('article')).toHaveLength(2)
  })

  it.each(['absent', 'saved question', 'saved answer'] as const)(
    'reconciles a lost acknowledgment on return to the thread with %s', async (state) => {
      const first = { ...makeThread('first'), title: 'First thread', updated_at: 2 }
      const other = { ...makeThread('other'), title: 'Other thread', updated_at: 1 }
      const turn = vi.fn<GeneralChatClient['turn']>()
      turn.mockRejectedValueOnce(new TypeError('offline')).mockImplementationOnce(async (_id, _input, _signal, emit) => {
        emit({ type: 'delta', text: 'Recovered from the same turn' })
        emit({ type: 'done' })
      })
      const getThread = vi.fn<GeneralChatClient['getThread']>(async (id, _signal, key) => {
        const thread = id === first.id ? first : other
        if (!key || state === 'absent') return { ...thread, files: [], messages: [] }
        const complete = state === 'saved answer'
        return {
          ...thread, files: [], reconciled_turn: { prompt: 21, answer: complete ? 22 : null },
          messages: [
            { id: 21, role: 'user', content: 'Submitted once', queries: [], sources: [] },
            ...(complete ? [{ id: 22, role: 'assistant', content: 'Already answered', queries: [], sources: [] }] : []),
          ],
        }
      })
      const api = makeClient({
        listThreads: vi.fn().mockResolvedValue([first, other]), getThread,
        workspace: makeWorkspace(), turn,
      })
      render(<GeneralChat api={api} embedded />)
      await screen.findByRole('heading', { name: first.title })
      const input = screen.getByLabelText('Message General Chat')
      fireEvent.change(input, { target: { value: 'Submitted once' } })
      fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
      expect(await screen.findByRole('alert')).toHaveTextContent('offline')
      const nav = within(screen.getByRole('navigation', { name: 'Your conversations' }))
      fireEvent.click(nav.getByRole('button', { name: /^Other thread/ }))
      await screen.findByRole('heading', { name: other.title })
      expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
      expect(input).toHaveValue('')
      fireEvent.click(nav.getByRole('button', { name: /^First thread/ }))
      await waitFor(() => expect(getThread).toHaveBeenCalledWith(first.id, undefined, turn.mock.calls[0][1].request_key))
      expect(turn.mock.calls[0][1].request_key).toBeTruthy()
      if (state === 'saved answer') {
        await screen.findByText('Already answered')
        expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
        expect(input).toHaveValue('')
        expect(turn).toHaveBeenCalledOnce()
      } else {
        const retry = await screen.findByRole('button', { name: 'Retry' })
        await waitFor(() => expect(retry).toBeEnabled())
        fireEvent.click(retry)
        await screen.findByText('Recovered from the same turn')
        expect(turn.mock.calls[1][1]).toEqual(turn.mock.calls[0][1])
      }
      expect(within(screen.getByRole('region', { name: 'Conversation' })).getAllByRole('article')).toHaveLength(2)
    },
  )

  it.each([false, true])('shows Continue only while the interrupted answer is last, later request rejected=%s', async (rejected) => {
    const thread = makeThread()
    const turn = vi.fn<GeneralChatClient['turn']>().mockImplementation(async (_id, _input, _signal, emit) => {
      if (rejected) throw new GeneralChatApiError('Rejected before acceptance', 400)
      emit({ type: 'delta', text: 'Next response' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [
        { id: 42, role: 'assistant', content: 'Short answer', sources: [], queries: [], incomplete: true, continue_available: true },
      ] }),
      turn,
    })
    render(<GeneralChat api={api} embedded />)
    await screen.findByRole('button', { name: 'Continue' })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'New question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    if (rejected) {
      expect(await screen.findByRole('alert')).toHaveTextContent('Rejected before acceptance')
      expect(screen.getByRole('button', { name: 'Continue' })).toBeEnabled()
    } else {
      await screen.findByText('Next response')
      expect(screen.queryByRole('button', { name: 'Continue' })).not.toBeInTheDocument()
    }
  })

  it('offers Continue for a saved incomplete answer without a new research plan', async () => {
    const thread = makeThread()
    const turn = vi.fn().mockResolvedValue(undefined)
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread,
        files: [],
        messages: [{
          id: 42, role: 'assistant', content: 'The answer stopped here.',
          sources: [], queries: [], incomplete: true, continue_available: true,
          warnings: ['One public read failed.', 'One public read failed.'],
          research_status: {
            type: 'research_status', code: 'unavailable',
            text: 'A public source was unavailable.', retryable: true,
          },
        }],
      }),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByText('The answer stopped here.')
    expect(screen.getByText('This answer is incomplete because it reached a response limit.')).toBeVisible()
    expect(screen.getByText('A public source was unavailable.')).toBeVisible()
    expect(screen.getAllByText('One public read failed.')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(turn).toHaveBeenCalledOnce())
    expect(turn.mock.calls[0][0]).toBe(thread.id)
    expect(turn.mock.calls[0][1]).toMatchObject({
      message: 'Continue the interrupted answer.',
      mode: 'off',
      continue_from: 42,
    })
    expect(turn.mock.calls[0][1].request_key).toBeTruthy()
    expect(api.plan).not.toHaveBeenCalled()
  })

  it('keeps the verified incomplete answer visible when its saved detail refresh initially fails', async () => {
    const thread = makeThread()
    const savedIncomplete = {
      id: 42, role: 'assistant', content: 'Verified answer prefix.', sources: [], queries: [],
      incomplete: true, continue_available: true,
    }
    const getThread = vi.fn()
      .mockResolvedValueOnce({ ...thread, files: [], messages: [] })
      .mockRejectedValueOnce(new GeneralChatApiError('Thread refresh unavailable', 503))
      .mockResolvedValue({ ...thread, files: [], messages: [savedIncomplete] })
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Verified answer prefix.' })
      emit({ type: 'incomplete', reason: 'length' })
    })
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Continuation finished.' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread,
      turn,
    })
    const firstView = render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Finish this answer' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByText('Verified answer prefix.')).toBeVisible()
    expect(screen.getByText('This answer is incomplete because it reached a response limit.')).toBeVisible()
    expect(screen.queryByRole('button', { name: 'Continue' })).not.toBeInTheDocument()

    firstView.unmount()
    render(<GeneralChat api={api} embedded />)
    const continueButton = await screen.findByRole('button', { name: 'Continue' })
    await waitFor(() => expect(continueButton).toBeEnabled())
    fireEvent.click(continueButton)
    await screen.findByText('Continuation finished.')
    expect(turn.mock.calls[1][1]).toMatchObject({ continue_from: 42 })
    expect(getThread).toHaveBeenCalledTimes(3)
  })

  it('reuses the original project selection for same-thread Continue and keeps a different draft selection', async () => {
    const thread = { ...makeThread(), project_id: 'project' }
    const originalSelection = { path: 'notes.txt', startLine: 1, endLine: 1, text: 'original' }
    const laterSelection = { path: 'notes.txt', startLine: 1, endLine: 1, text: 'range' }
    const incomplete = {
      id: 42, role: 'assistant', content: 'The answer stopped here.', sources: [], queries: [],
      incomplete: true, continue_available: true, continue_requires_selection: true,
    }
    let responseSaved = false
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      responseSaved = true
      emit({ type: 'incomplete', reason: 'length' })
    })
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Continuation finished.' })
      emit({ type: 'done' })
    })
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Follow-up finished.' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockImplementation(async () => ({
        ...thread, files: [], messages: responseSaved ? [incomplete] : [],
      })),
      workspace: makeWorkspace(true),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    fireEvent.click(screen.getByRole('button', { name: 'Open project checks and preview' }))
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    editor.setSelectionRange(0, 8)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Ask about this range' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    await screen.findByRole('button', { name: 'Continue' })
    expect(screen.getByText('This answer is incomplete because it reached a response limit.')).toHaveAttribute('role', 'status')
    expect(screen.queryByText('Response complete.')).not.toBeInTheDocument()
    expect(turn.mock.calls[0][1].selection).toEqual(originalSelection)
    editor.setSelectionRange(9, 14)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    expect(screen.getByText(/Continue uses the original range/)).toBeVisible()
    fireEvent.change(composer, { target: { value: 'Keep this separate draft' } })
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))

    await screen.findByText('Continuation finished.')
    expect(await screen.findByText('Response complete.')).toHaveAttribute('role', 'status')
    expect(turn.mock.calls[1][1].selection).toEqual(originalSelection)
    expect(composer).toHaveValue('Keep this separate draft')
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByText('Follow-up finished.')
    expect(turn.mock.calls[2][1].selection).toEqual(laterSelection)
  })

  it.each([false, true])('requires a new selection after a mismatch, including after a busy retry (%s)', async (busyFirst) => {
    const thread = { ...makeThread(), project_id: 'project' }
    const turn = vi.fn<GeneralChatClient['turn']>()
    if (busyFirst) turn.mockRejectedValueOnce(new GeneralChatApiError('Busy', 409, 'turn_active'))
    turn.mockRejectedValue(new GeneralChatApiError('The selected range does not match the original selection.', 409))
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread,
        files: [],
        messages: [{
          id: 42, role: 'assistant', content: 'The answer stopped here.', sources: [], queries: [],
          incomplete: true, continue_available: true, continue_requires_selection: true,
        }],
      }),
      workspace: makeWorkspace(true),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('button', { name: 'Continue' })
    expect(screen.getByText(/Select the exact original range/)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Open linked project editor' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(turn).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Open linked project editor' }))
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    editor.setSelectionRange(9, 14)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    if (busyFirst) fireEvent.click(await screen.findByRole('button', { name: 'Retry' }))

    await screen.findByText(/does not match the original selection/)
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
    expect(turn).toHaveBeenCalledTimes(busyFirst ? 2 : 1)
    expect(turn.mock.calls[0][1].selection).toEqual({ path: 'notes.txt', startLine: 1, endLine: 1, text: 'range' })
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(turn).toHaveBeenCalledTimes(busyFirst ? 2 : 1)
  })

  it('preserves a newer selection draft when the submitted continuation is rejected', async () => {
    const thread = { ...makeThread(), project_id: 'project' }
    const turn = vi.fn<GeneralChatClient['turn']>()
    let rejectFirst!: (reason: unknown) => void
    turn.mockImplementationOnce(async () => await new Promise<void>((_resolve, reject) => { rejectFirst = reject }))
    turn.mockRejectedValueOnce(new GeneralChatApiError('The selected range is stale.', 409, 'stale_selection'))
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread,
        files: [],
        messages: [{
          id: 42, role: 'assistant', content: 'The answer stopped here.', sources: [], queries: [],
          incomplete: true, continue_available: true, continue_requires_selection: true,
        }],
      }),
      workspace: makeWorkspace(true),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('button', { name: 'Continue' })
    fireEvent.click(screen.getByRole('button', { name: 'Open linked project editor' }))
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    editor.setSelectionRange(0, 8)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(turn).toHaveBeenCalledOnce())

    editor.setSelectionRange(9, 14)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    await act(async () => {
      rejectFirst(new GeneralChatApiError('The selected range is stale.', 409, 'stale_selection'))
    })
    expect(await screen.findByRole('alert')).toHaveTextContent('The selected range is stale.')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(turn).toHaveBeenCalledTimes(2))

    expect(turn.mock.calls[0][1].selection).toEqual({ path: 'notes.txt', startLine: 1, endLine: 1, text: 'original' })
    expect(turn.mock.calls[1][1].selection).toEqual({ path: 'notes.txt', startLine: 1, endLine: 1, text: 'range' })
  })

  it('keeps the exact request key and selection for active-turn retries', async () => {
    const thread = { ...makeThread(), project_id: 'project' }
    const turn = vi.fn<GeneralChatClient['turn']>()
    turn.mockRejectedValueOnce(new GeneralChatApiError('General Chat request failed (409).', 409, 'turn_active'))
    turn.mockRejectedValueOnce(new GeneralChatApiError('General Chat request failed (409).', 409, 'turn_active'))
    turn.mockImplementationOnce(async (_id, _input, _signal, emit) => {
      emit({ type: 'delta', text: 'Recovered continuation.' })
      emit({ type: 'done' })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread,
        files: [],
        messages: [{
          id: 42, role: 'assistant', content: 'The answer stopped here.', sources: [], queries: [],
          incomplete: true, continue_available: true, continue_requires_selection: true,
        }],
      }),
      workspace: makeWorkspace(true),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('button', { name: 'Continue' })
    fireEvent.click(screen.getByRole('button', { name: 'Open linked project editor' }))
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    editor.setSelectionRange(0, 8)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))

    await screen.findByRole('button', { name: 'Retry' })
    expect(screen.getByRole('alert')).toHaveTextContent('A response is already running in this conversation.')
    const originalInput = turn.mock.calls[0][1]
    expect(originalInput.request_key).toBeTruthy()
    expect(originalInput.selection).toEqual({ path: 'notes.txt', startLine: 1, endLine: 1, text: 'original' })
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(turn).toHaveBeenCalledTimes(2))
    expect(turn.mock.calls[1][1]).toBe(originalInput)
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    await screen.findByText('Recovered continuation.')
    expect(turn).toHaveBeenCalledTimes(3)
    expect(turn.mock.calls[2][1]).toBe(originalInput)
  })

  it('does not use a cached selection after switching to another thread', async () => {
    const first = { ...makeThread('thread-1'), title: 'First conversation', project_id: 'project', updated_at: 1_800_000_002 }
    const second = { ...makeThread('thread-2'), title: 'Second conversation', project_id: 'project', updated_at: 1_800_000_001 }
    const secondIncomplete = {
      id: 52, role: 'assistant', content: 'Second answer stopped here.', sources: [], queries: [],
      incomplete: true, continue_available: true, continue_requires_selection: true,
    }
    let firstResponseSaved = false
    const turn = vi.fn<GeneralChatClient['turn']>().mockImplementationOnce(async (_id, _input, _signal, emit) => {
      firstResponseSaved = true
      emit({ type: 'incomplete', reason: 'length', message_id: 42 })
    })
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([first, second]),
      getThread: vi.fn().mockImplementation(async (id: string) => id === second.id
        ? { ...second, files: [], messages: [secondIncomplete] }
        : { ...first, files: [], messages: firstResponseSaved ? [{
          id: 42, role: 'assistant', content: 'First answer stopped here.', sources: [], queries: [],
          incomplete: true, continue_available: true, continue_requires_selection: true,
        }] : [] }),
      workspace: makeWorkspace(true),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'First conversation' })
    fireEvent.click(screen.getByRole('button', { name: 'Open project checks and preview' }))
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    editor.setSelectionRange(0, 8)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'First question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByRole('button', { name: 'Continue' })
    expect(turn).toHaveBeenCalledOnce()

    fireEvent.click(within(screen.getByRole('navigation', { name: 'Your conversations' }))
      .getByRole('button', { name: /^Second conversation/ }))
    await screen.findByText('Second answer stopped here.')
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))

    expect(turn).toHaveBeenCalledOnce()
    expect(await screen.findByRole('alert')).toHaveTextContent('select the exact original range, and choose “Use selection in chat” before continuing.')
  })

  it.each([400, 500, 502, 503])('restores the draft after turn status %s', async (status) => {
    const thread = makeThread()
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      turn: vi.fn().mockRejectedValue(new GeneralChatApiError('Turn service unavailable', status)),
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Keep this question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Turn service unavailable')
    expect(composer).toHaveValue('Keep this question')
    if (status < 500) expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
    expect(within(screen.getByRole('region', { name: 'Conversation' })).queryAllByRole('article')).toHaveLength(0)
    expect(screen.getByRole('heading', { name: 'New conversation' })).toBeVisible()
    expect(screen.queryByText('Your General Chat session ended')).not.toBeInTheDocument()
  })

  it('restores the draft and edited plan after a planned turn fails upstream', async () => {
    const thread = makeThread()
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      turn: vi.fn().mockRejectedValue(new GeneralChatApiError('Turn service unavailable', 502)),
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Keep this research question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    const planEditor = await screen.findByLabelText('Edit research plan')
    fireEvent.change(planEditor, { target: { value: 'Keep this edited scope.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Start research' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Turn service unavailable')
    expect(composer).toHaveValue('Keep this research question')
    expect(planEditor).toHaveValue('Keep this edited scope.')
    expect(screen.getByRole('heading', { name: 'New conversation' })).toBeVisible()
  })

  it.each([false, true])('keeps an expired session clear on late rejection (partial stream %s)', async (partial) => {
    const thread = makeThread()
    let rejectTurn!: (reason: unknown) => void
    const getConfig = vi.fn()
      .mockResolvedValueOnce({ models: ['local-llama'], web_available: true })
      .mockRejectedValueOnce(new GeneralChatApiError('Grant unavailable', 503, 'authorization_unavailable'))
    const api = makeClient({
      getConfig,
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [] }),
      turn: vi.fn<GeneralChatClient['turn']>((_id, _payload, _signal, emit) => new Promise<void>((_resolve, reject) => {
        rejectTurn = reject
        if (partial) emit({ type: 'delta', text: 'Private partial answer' })
      })),
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'New conversation' })
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Keep this question private' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    const planEditor = await screen.findByLabelText('Edit research plan')
    fireEvent.change(planEditor, { target: { value: 'Keep this plan private.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Start research' }))
    await waitFor(() => expect(api.turn).toHaveBeenCalledOnce())

    fireEvent.focus(window)
    await screen.findByRole('heading', { name: 'Your General Chat session ended' })
    // The expired view hides the composer even if stale state is restored.
    // Verify the rejected response is discarded before preparing retry state.
    const lateError = new GeneralChatApiError('Late upstream failure', 502)
    const readDetail = vi.fn(() => 'Late upstream failure')
    Object.defineProperty(lateError, 'message', { get: readDetail })
    await act(async () => {
      rejectTurn(lateError)
      await Promise.resolve()
    })

    expect(readDetail).not.toHaveBeenCalled()
    expect(screen.queryByLabelText('Message General Chat')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Edit research plan')).not.toBeInTheDocument()
    expect(screen.queryByText('Private partial answer')).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Your General Chat session ended' })).toBeVisible()
  })

  it('clears prior user content on a grant-key remount', async () => {
    const thread = makeThread()
    const first = makeClient({ listThreads: vi.fn().mockResolvedValue([thread]), getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [{ role: 'assistant', content: 'First user secret', sources: [], queries: [] }] }) })
    const view = render(<GeneralChat key="first" api={first} embedded />)
    expect(await screen.findByText('First user secret')).toBeVisible()
    view.rerender(<GeneralChat key="second" api={makeClient()} embedded />)
    expect(screen.queryByText('First user secret')).not.toBeInTheDocument()
    await screen.findByRole('heading', { name: 'A space to think out loud' })
  })

  it('renders untrusted markdown without active images, HTML, or unapproved links', async () => {
    const thread = makeThread()
    const content = '![tracking](https://example.test/tracker) <form action="/api/vaults"><input /></form> [local](http://localhost/api/vaults) [other](https://unverified.test/)'
    const client = makeClient({ listThreads: vi.fn().mockResolvedValue([thread]), getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [{ role: 'assistant', content, sources: [], queries: [] }] }) })
    const view = render(<GeneralChat api={client} embedded />)
    await screen.findByText(/Image omitted: tracking/)
    const transcript = screen.getByRole('region', { name: 'Conversation' })
    expect(within(transcript).queryByRole('img')).not.toBeInTheDocument()
    expect(within(transcript).queryByRole('link')).not.toBeInTheDocument()
    expect(transcript.querySelector('form, input, img')).toBeNull()
    view.unmount()
  })

  it('persists mode changes for an existing thread before sending', async () => {
    const thread = makeThread()
    const setMode = vi.fn().mockResolvedValue({ mode: 'off' })
    const api = makeClient({ listThreads: vi.fn().mockResolvedValue([thread]), setMode })
    render(<GeneralChat api={api} embedded />)
    await waitFor(() => expect(api.getThread).toHaveBeenCalledWith(thread.id, expect.any(AbortSignal)))
    await waitFor(() => expect(screen.getByLabelText('Web research mode')).toHaveValue('auto'))
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'off' } })
    await waitFor(() => expect(setMode).toHaveBeenCalledWith(thread.id, 'off'))
    expect(api.turn).not.toHaveBeenCalled()
  })
  it('shows its isolation and local model state with web research on by default', async () => {
    render(<GeneralChat api={makeClient()} />)

    expect(await screen.findByRole('heading', { name: 'A space to think out loud' })).toBeInTheDocument()
    expect(screen.getByText('Local model')).toBeInTheDocument()
    expect(screen.getAllByText('No vaults or memory').length).toBeGreaterThan(0)
    expect(screen.getByLabelText('Web research mode')).toHaveValue('auto')
  })

  it('offers general conversation and creation without changing the selected web mode or a draft', async () => {
    const api = makeClient()
    render(<GeneralChat api={api} />)
    const composer = await screen.findByLabelText('Message General Chat')
    await waitFor(() => expect(composer).toBeEnabled())
    expect(screen.getByRole('option', { name: 'Web · Auto' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Talk something through' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Create something' }))
    expect(composer).toHaveValue('Help me create ')
    expect(composer).toHaveFocus()
    fireEvent.change(composer, { target: { value: 'Keep my draft' } })
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'off' } })
    expect(screen.queryByText(/check the web when fresh/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Check the latest' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Explain an idea' }))
    expect(composer).toHaveValue('Keep my draft')
    expect(screen.getByLabelText('Web research mode')).toHaveValue('off')
    expect(api.turn).not.toHaveBeenCalled()
  })

  it('uses the preferred Meridian mode and sends the selected mode on a new thread', async () => {
    const turn = vi.fn().mockResolvedValue(undefined)
    const api = makeClient({
      getConfig: vi.fn().mockResolvedValue({ models: ['Instant', 'Thinking'], web_available: true }),
      turn,
    })
    render(<GeneralChat api={api} embedded />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    const selector = screen.getByLabelText('Model')
    expect(screen.getByText('Meridian model')).toBeInTheDocument()
    expect(selector).toHaveValue('Instant')
    expect(within(selector).getAllByRole('option').map((option) => option.textContent)).toEqual([
      'Instant', 'Thinking',
    ])

    fireEvent.change(selector, { target: { value: 'Thinking' } })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(turn).toHaveBeenCalledWith(
      'thread-1',
      { message: 'Hello', model: 'Thinking', mode: 'auto' },
      expect.any(AbortSignal),
      expect.any(Function),
    ))
  })

  it('keeps the web disclosure visible and moves focus into and out of the mobile drawer', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(max-width: 760px)',
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    try {
      const view = render(<GeneralChat api={makeClient()} />)
      const notice = await screen.findByText('Public searches can use topics from this chat and its files. Files stay local.')
      expect(notice).toBeVisible()
      const drawer = screen.getByRole('complementary', { hidden: true })
      const modal = drawer.closest('dialog')!
      const showModal = vi.fn(() => { modal.open = true })
      // The browser suite checks native modality and the background focus boundary.
      Object.defineProperties(modal, {
        showModal: { value: showModal },
        close: { value: () => { modal.open = false } },
      })
      expect(drawer).toHaveAttribute('aria-hidden', 'true')
      expect(drawer.inert).toBe(true)
      const open = screen.getByRole('button', { name: 'Open conversation list' })
      fireEvent.click(open)
      expect(showModal).toHaveBeenCalledOnce()
      expect(screen.getByRole('dialog', { name: 'Conversations' })).toBeVisible()
      const close = within(drawer).getByRole('button', { name: 'Close conversation list' })
      expect(close).toHaveFocus()
      expect(drawer.inert).toBe(false)
      fireEvent.click(close)
      await waitFor(() => expect(open).toHaveFocus())
      expect(modal.open).toBe(false)
      expect(drawer.inert).toBe(true)
      expect(notice).toBeVisible()
      view.unmount()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('streams the answer, expandable search queries, and a safe inline citation', async () => {
    const thread = makeThread()
    const turn = vi.fn(async (
      _id: string,
      _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep'; plan?: string },
      _signal: AbortSignal,
      onEvent: (event: GeneralTurnEvent) => void,
    ) => {
      onEvent({ type: 'progress', text: 'Checking a few sources…' })
      onEvent({ type: 'query', text: 'recent comparison data' })
      onEvent({ type: 'source', id: 1, title: 'Example source', url: 'https://example.test/report' })
      onEvent({ type: 'delta', text: 'This is a useful comparison [1].' })
      onEvent({ type: 'done' })
    })
    const client = makeClient({ createThread: vi.fn().mockResolvedValue(thread), turn })
    render(<GeneralChat api={client} />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Compare these options' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    const citation = await screen.findByRole('link', { name: '1' })
    expect(citation).toHaveAttribute('href', 'https://example.test/report')
    expect(citation.closest('p')).toHaveTextContent('This is a useful comparison 1.')
    const activity = screen.getByText('Research activity').closest('details')
    expect(activity).not.toBeNull()
    fireEvent.click(within(activity as HTMLElement).getByText('Research activity'))
    expect(await screen.findByText('recent comparison data')).toBeInTheDocument()
  })

  it('reviews the deep research plan before starting the turn', async () => {
    const plan = vi.fn().mockResolvedValue({ plan: 'Check two independent sources.' })
    const turn = vi.fn().mockResolvedValue(undefined)
    render(<GeneralChat api={makeClient({ plan, turn })} />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Research battery recycling' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    const planEditor = await screen.findByLabelText('Edit research plan')
    expect(screen.getByRole('region', { name: 'Research plan' })).toHaveFocus()
    expect(screen.getByLabelText('Send message')).toBeDisabled()
    expect(planEditor).toHaveValue('Check two independent sources.')
    fireEvent.change(planEditor, { target: { value: 'Compare two primary sources.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Start research' }))

    await waitFor(() => expect(turn).toHaveBeenCalledWith(
      'thread-1',
      { message: 'Research battery recycling', model: 'local-llama', mode: 'deep', plan: 'Compare two primary sources.' },
      expect.any(AbortSignal),
      expect.any(Function),
    ))
  })

  it.each(['auto', 'deep'])('restores a rejected %s turn without phantom messages', async (mode) => {
    const detail = 'Message limit reached. Start another conversation.'
    const turn = vi.fn().mockRejectedValue(new GeneralChatApiError(detail, 409))
    render(<GeneralChat api={makeClient({ turn })} />)
    await screen.findByRole('heading', { name: 'A space to think out loud' })
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: mode } })
    fireEvent.change(composer, { target: { value: 'Keep this question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    if (mode === 'deep') {
      fireEvent.change(await screen.findByLabelText('Edit research plan'), { target: { value: 'Edited scope' } })
      fireEvent.click(screen.getByRole('button', { name: 'Start research' }))
    }
    expect(await screen.findByText(detail)).toBeVisible()
    expect(composer).toHaveValue('Keep this question')
    expect(within(screen.getByRole('region', { name: 'Conversation' })).queryAllByRole('article')).toHaveLength(0)
    if (mode === 'deep') expect(screen.getByLabelText('Edit research plan')).toHaveValue('Edited scope')
  })

  it('does not submit Enter while an IME composition is in progress', async () => {
    const createThread = vi.fn().mockResolvedValue(makeThread())
    const turn = vi.fn()
    render(<GeneralChat api={makeClient({ createThread, turn })} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'A composed message' } })
    fireEvent.keyDown(composer, { key: 'Enter', isComposing: true })

    expect(createThread).not.toHaveBeenCalled()
    expect(turn).not.toHaveBeenCalled()
    expect(composer).toHaveValue('A composed message')
  })

  it('preserves the server detail for a conversation quota conflict', async () => {
    const detail = 'Thread limit reached. Delete an older chat to continue.'
    render(<GeneralChat api={makeClient({ createThread: vi.fn().mockRejectedValue(new GeneralChatApiError(detail, 409)) })} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Start another conversation' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(detail)
  })

  it('preserves the server detail for a message quota conflict', async () => {
    const thread = makeThread()
    const detail = 'Message limit reached. Start a new chat to continue.'
    const client = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, messages: [], files: [] }),
      turn: vi.fn().mockRejectedValue(new GeneralChatApiError(detail, 409)),
    })
    render(<GeneralChat api={client} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Ask another question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(detail)
    // A rejected turn has no assistant bubble. Announce the error only once.
    expect(screen.getAllByText(detail)).toHaveLength(1)
    expect(composer).toHaveValue('Ask another question')
    expect(within(screen.getByRole('region', { name: 'Conversation' })).queryAllByRole('article')).toHaveLength(0)
  })

  it('discards partial text after an error event', async () => {
    const turn = vi.fn(async (
      _id: string,
      _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep'; plan?: string },
      _signal: AbortSignal,
      onEvent: (event: GeneralTurnEvent) => void,
    ) => {
      onEvent({ type: 'delta', text: 'Partial answer before failure.' })
      onEvent({ type: 'error', text: 'The provider stopped before finishing this answer.' })
    })
    render(<GeneralChat api={makeClient({ turn })} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Ask a question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByText('The provider stopped before finishing this answer.')).toBeInTheDocument()
    expect(screen.queryByText('Partial answer before failure.')).not.toBeInTheDocument()
  })

  it.each(['access_revoked', 'authorization_unavailable'] as const)(
    'expires the session immediately when a partial turn reports %s', async (code) => {
      let emit!: (event: GeneralTurnEvent) => void
      const getConfig = vi.fn().mockResolvedValue({ models: ['local-llama'], web_available: true })
      const turn = vi.fn((
        _id: string,
        _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep'; plan?: string },
        _signal: AbortSignal,
        onEvent: (event: GeneralTurnEvent) => void,
      ) => {
        emit = onEvent
        return new Promise<void>(() => {})
      })
      render(<GeneralChat api={makeClient({ getConfig, turn })} />)

      fireEvent.change(await screen.findByLabelText('Message General Chat'), { target: { value: 'Ask a question' } })
      fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
      await waitFor(() => expect(emit).toBeDefined())
      act(() => emit({ type: 'delta', text: 'Private partial answer.' }))
      expect(screen.getByText('Private partial answer.')).toBeInTheDocument()

      act(() => emit({ type: 'error', code, text: 'Sign-in required.' }))

      expect(await screen.findByRole('heading', { name: 'Your General Chat session ended' })).toBeInTheDocument()
      expect(screen.queryByText('Private partial answer.')).not.toBeInTheDocument()
      expect(getConfig).toHaveBeenCalledOnce()
    },
  )

  it.each([
    ['401', new GeneralChatApiError('Session expired', 401), true],
    ['authorization unavailable', new GeneralChatApiError('Sign-in required.', 503, 'authorization_unavailable'), true],
    ['ordinary service unavailable', new GeneralChatApiError('Temporary outage.', 503), false],
  ] as const)(
    'rechecks authorization immediately after a partial turn transport failure (%s)', async (_case, failure, expires) => {
      const getConfig = vi.fn()
        .mockResolvedValueOnce({ models: ['local-llama'], web_available: true })
        .mockRejectedValueOnce(failure)
      const turn = vi.fn(async (
        _id: string,
        _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep'; plan?: string },
        _signal: AbortSignal,
        onEvent: (event: GeneralTurnEvent) => void,
      ) => {
        onEvent({ type: 'delta', text: 'Partial answer before disconnect.' })
        throw new Error('Transport disconnected')
      })
      render(<GeneralChat api={makeClient({ getConfig, turn })} />)

      const composer = await screen.findByLabelText('Message General Chat')
      fireEvent.change(composer, { target: { value: 'Keep this question' } })
      fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

      await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(2))
      if (expires) {
        expect(await screen.findByRole('heading', { name: 'Your General Chat session ended' })).toBeInTheDocument()
        expect(screen.queryByText('Partial answer before disconnect.')).not.toBeInTheDocument()
      } else {
        expect(screen.queryByText('Partial answer before disconnect.')).not.toBeInTheDocument()
        expect(composer).toHaveValue('Keep this question')
        expect(screen.getByRole('alert')).toHaveTextContent('Transport disconnected')
      }
    },
  )

  it('keeps the latest response visible on dock resize unless reading earlier messages', async ({ onTestFinished }) => {
    const observers = new Map<Element, () => void>()
    vi.stubGlobal('ResizeObserver', class {
      constructor(private notify: () => void) {}
      observe(target: Element) { observers.set(target, this.notify) }
      disconnect() {
        for (const [target, callback] of observers) if (callback === this.notify) observers.delete(target)
      }
    })
    onTestFinished(() => { vi.unstubAllGlobals() })
    const thread = makeThread()
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread, messages: [{ role: 'assistant', content: 'Latest response.', sources: [], queries: [] }], files: [],
      }),
    })
    const view = render(<GeneralChat api={api} />)
    await screen.findByText('Latest response.')
    const transcript = screen.getByRole('region', { name: 'Conversation' })
    Object.defineProperties(transcript, {
      scrollHeight: { value: 1200 },
      clientHeight: { value: 300 },
      scrollTop: { value: 600, writable: true },
    })
    act(() => observers.get(transcript)?.())
    expect(transcript.scrollTop).toBe(1200)
    transcript.scrollTop = 200
    fireEvent.scroll(transcript)
    expect(observers.has(transcript)).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Jump to latest message' }))
    expect(observers.has(transcript)).toBe(true)
    view.unmount()
    expect(observers.has(transcript)).toBe(false)
  })

  it('announces progress separately and follows new text only while near the bottom', async () => {
    let emit!: (event: GeneralTurnEvent) => void
    let finish!: () => void
    const client = makeClient({
      turn: (_id, _input, _signal, onEvent) => new Promise<void>((resolve) => {
        emit = onEvent
        finish = resolve
        emit({ type: 'progress', text: 'Checking current sources' })
      }),
    })
    render(<GeneralChat api={client} />)
    await screen.findByRole('heading', { name: 'A space to think out loud' })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Find sources' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    const status = await screen.findByText('Checking current sources')
    expect(status).toHaveAttribute('role', 'status')
    expect(status).toHaveAttribute('aria-live', 'polite')
    const transcript = screen.getByRole('region', { name: 'Conversation' })
    expect(transcript).not.toHaveAttribute('aria-live')
    let height = 1000
    Object.defineProperties(transcript, {
      scrollHeight: { get: () => height },
      clientHeight: { value: 300 },
      scrollTop: { value: 0, writable: true },
    })
    transcript.scrollTop = 200
    fireEvent.scroll(transcript)
    expect(transcript.scrollTop).toBe(200)
    height += 100
    act(() => emit({ type: 'delta', text: 'First part' }))
    expect(transcript).toHaveTextContent('First part')
    expect(screen.queryByText('Response complete.')).not.toBeInTheDocument()
    expect(transcript.scrollTop).toBe(200)
    fireEvent.click(screen.getByRole('button', { name: 'Jump to latest message' }))
    expect(transcript.scrollTop).toBe(height)
    expect(transcript).toHaveFocus()
    expect(screen.queryByRole('button', { name: 'Jump to latest message' })).not.toBeInTheDocument()
    transcript.scrollTop = 780
    fireEvent.scroll(transcript)
    height += 100
    act(() => emit({ type: 'delta', text: ' and more' }))
    expect(transcript).toHaveTextContent('First part and more')
    expect(transcript.scrollTop).toBe(height)
    await act(async () => {
      emit({ type: 'done' })
      finish()
    })
    expect(status).not.toBeInTheDocument()
    expect(screen.getByText('Response complete.')).toHaveAttribute('role', 'status')
  })

  it('returns focus to the composer after stopping a response', async () => {
    const turn = vi.fn((
      _id: string,
      _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep'; plan?: string },
      signal: AbortSignal,
    ) => new Promise<void>((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    }))
    render(<GeneralChat api={makeClient({ turn })} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Ask a question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    const stop = await screen.findByRole('button', { name: 'Stop response' })
    await waitFor(() => expect(stop).toHaveFocus())
    fireEvent.click(stop)

    await waitFor(() => expect(composer).toHaveFocus())
  })

  it('moves focus to another conversation after deleting the focused row', async () => {
    const first = { ...makeThread('thread-1'), title: 'First conversation' }
    const second = { ...makeThread('thread-2'), title: 'Second conversation', updated_at: 1_799_999_900 }
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const client = makeClient({
      listThreads: vi.fn().mockResolvedValue([first, second]),
      getThread: vi.fn().mockImplementation(async (id: string) => ({ ...makeThread(id), messages: [], files: [] })),
    })
    render(<GeneralChat api={client} />)

    await screen.findByRole('heading', { name: 'First conversation' })
    const remove = screen.getByRole('button', { name: 'Delete First conversation' })
    remove.focus()
    fireEvent.click(remove)

    await waitFor(() => expect(screen.getByRole('button', { name: /^Second conversation/ })).toHaveFocus())
    confirm.mockRestore()
  })

  it.each([401, 403])('clears the workspace when an API request reports authorization status %s', async (status) => {
    const thread = makeThread()
    const client = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, messages: [], files: [] }),
      uploadFile: vi.fn().mockRejectedValue(new GeneralChatApiError('Session expired', status)),
    })
    render(<GeneralChat api={client} />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    fireEvent.change(screen.getByLabelText('Choose files to attach'), {
      target: { files: [new File(['private draft'], 'notes.txt', { type: 'text/plain' })] },
    })

    const heading = await screen.findByRole('heading', { name: 'Your General Chat session ended' })
    expect(heading).toHaveFocus()
    expect(screen.queryByLabelText('Message General Chat')).not.toBeInTheDocument()
    expect(screen.queryByText('New conversation')).not.toBeInTheDocument()
  })

  it('clears previously loaded chat state when focus reveals a revoked session', async () => {
    const thread = makeThread()
    const getConfig = vi.fn()
      .mockResolvedValueOnce({ models: ['local-llama'], web_available: true })
      .mockRejectedValueOnce(new GeneralChatApiError('Session expired', 401))
    const client = makeClient({
      getConfig,
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread,
        messages: [{ role: 'assistant', content: 'Previously visible private answer.', sources: [], queries: [] }],
        files: [],
      }),
    })
    render(<GeneralChat api={client} />)

    expect(await screen.findByText('Previously visible private answer.')).toBeInTheDocument()
    fireEvent(window, new Event('focus'))

    expect(await screen.findByRole('heading', { name: 'Your General Chat session ended' })).toBeInTheDocument()
    expect(screen.queryByText('Previously visible private answer.')).not.toBeInTheDocument()
    expect(screen.queryByText('New conversation')).not.toBeInTheDocument()
  })

  it('shows safe plan screening counts, lets the user edit, and starts only on request', async () => {
    const plan = vi.fn().mockResolvedValue({
      plan: 'Compare official reports and summarize the differences.',
      screening: { changed: 1, dropped: 2 },
      rejected_private_segments: ['Rejected private segment: an account token from an attached file.'],
    })
    const turn = vi.fn().mockResolvedValue(undefined)
    const api = makeClient({ plan, turn })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Compare recent policy changes' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    const editor = await screen.findByLabelText('Edit research plan')
    const screening = screen.getByText(/Plan screening/)
    expect(screening).toHaveTextContent('1 changed')
    expect(screening).toHaveTextContent('2 removed')
    expect(screening).toHaveTextContent('Removed text is not shown.')
    expect(screen.queryByText('Rejected private segment: an account token from an attached file.')).not.toBeInTheDocument()
    expect(turn).not.toHaveBeenCalled()
    fireEvent.change(editor, { target: { value: 'Use primary sources and compare dates.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Start research' }))

    await waitFor(() => expect(turn).toHaveBeenCalledWith(
      'thread-1',
      { message: 'Compare recent policy changes', model: 'local-llama', mode: 'deep', plan: 'Use primary sources and compare dates.' },
      expect.any(AbortSignal),
      expect.any(Function),
    ))
  })

  it('keeps the draft after an unusable plan and requires explicit start after retry', async () => {
    const plan = vi.fn()
      .mockResolvedValueOnce({ plan: '   ' })
      .mockResolvedValueOnce({ plan: 'This plan should be rejected.', screening: { changed: -1, dropped: 0 } })
      .mockResolvedValueOnce({ plan: 'Check current official sources.' })
    const turn = vi.fn().mockResolvedValue(undefined)
    const api = makeClient({ plan, turn })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Research current guidance' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('nothing was sent')
    expect(composer).toHaveValue('Research current guidance')
    expect(turn).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('No usable research plan was returned')
    expect(turn).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByLabelText('Edit research plan')
    expect(turn).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Start research' }))
    await waitFor(() => expect(turn).toHaveBeenCalledOnce())
  })

  it.each([
    [422, 'No search terms survived screening. Remove private details or rephrase the public question.', 'rephrase the public question', 'No search was started'],
    [502, 'The research planner reached its response limit. Try a shorter request.', 'Try a shorter request', 'No search was started'],
    [502, 'The planner did not return a usable research plan.', 'Your question is still here.', 'Try planning again later'],
  ] as const)('distinguishes editable screening failures from planner failures for HTTP %s', async (status, detail, guidance, expectedAction) => {
    const api = makeClient({ plan: vi.fn().mockRejectedValue(new GeneralChatApiError(detail, status)) })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Keep this research question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(detail)
    expect(alert).toHaveTextContent(guidance)
    expect(alert).toHaveTextContent(expectedAction)
    if (status === 502) expect(alert).not.toHaveTextContent('Rephrase the public question')
    expect(composer).toHaveValue('Keep this research question')
    expect(api.turn).not.toHaveBeenCalled()
  })

  it('shows Auto no-lookup status beside existing activity and restores the question without sending', async () => {
    const turn = vi.fn(async (
      _id: string,
      _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep' },
      _signal: AbortSignal,
      onEvent: (event: GeneralTurnEvent) => void,
    ) => {
      onEvent({ type: 'query', text: 'latest official guidance' })
      onEvent({ type: 'warning', text: 'The answer may be incomplete.' })
      onEvent({
        type: 'research_status',
        code: 'planner_unavailable',
        text: 'The local planner could not finish.',
        changed: 1,
        dropped: 2,
        since: '2020-01-01',
        until: '2026-12-31',
        retryable: true,
      })
      onEvent({ type: 'done' })
    })
    const api = makeClient({ turn })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Find current official guidance' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    expect(await screen.findByText('The local planner could not finish.')).toBeVisible()
    expect(screen.getByText('The answer may be incomplete.').closest('[role="status"]')).toBeVisible()
    expect(screen.getByText(/Search screening/)).toHaveTextContent('1 changed')
    expect(screen.getByText('latest official guidance')).toBeInTheDocument()
    expect(screen.getByText(/Coverage window: 2020-01-01 – 2026-12-31/)).toBeVisible()
    await waitFor(() => expect(composer).toBeEnabled())
    fireEvent.change(composer, { target: { value: 'Keep this separate draft' } })
    const recover = screen.getByRole('button', { name: 'Edit original question' })
    fireEvent.click(recover)

    expect(composer).toHaveValue('Keep this separate draft')
    expect(screen.getByRole('alert')).toHaveTextContent('Copy or clear it')
    fireEvent.change(composer, { target: { value: '' } })
    fireEvent.click(recover)
    expect(composer).toHaveValue('Find current official guidance')
    expect(screen.queryByRole('button', { name: 'Edit original question' })).not.toBeInTheDocument()
    expect(turn).toHaveBeenCalledOnce()
    expect(api.plan).not.toHaveBeenCalled()
  })

  it('restores saved research status and warnings without repeating operational notices', async () => {
    const thread = makeThread()
    const researchStatus = {
      type: 'research_status' as const,
      code: 'planner_unavailable',
      text: 'The local planner could not finish.',
      changed: 1,
      dropped: 2,
      since: '2020-01-01',
      until: '2026-12-31',
      retryable: true,
    }
    const api = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({
        ...thread,
        files: [],
        messages: [
          {
            role: 'assistant',
            content: 'A saved local answer.',
            sources: [],
            queries: [],
            research_status: researchStatus,
            warnings: [
              'The local planner could not finish.',
              "I couldn't prepare a lookup, so no web request was sent.",
              'The answer may be incomplete.',
              'The answer may be incomplete.',
            ],
          },
          { role: 'assistant', content: 'An older answer without feedback fields.', sources: [], queries: [] },
        ],
      }),
    })
    render(<GeneralChat api={api} />)

    expect(await screen.findByText('The local planner could not finish.')).toBeVisible()
    expect(screen.getByText(/Search screening/)).toHaveTextContent('2 removed')
    expect(screen.getByText('The answer may be incomplete.').closest('[role="status"]')).toBeVisible()
    expect(screen.getAllByText('The answer may be incomplete.')).toHaveLength(1)
    expect(screen.queryByText("I couldn't prepare a lookup, so no web request was sent.")).not.toBeInTheDocument()
    expect(screen.getByText('An older answer without feedback fields.')).toBeVisible()
  })

  it('lists a late saved conversation without replacing a newer selection or draft', async () => {
    let finish!: (thread: GeneralThread) => void
    const first = { ...makeThread('one'), title: 'Existing thread' }
    const createThread = vi.fn(() => new Promise<GeneralThread>((resolve) => { finish = resolve }))
    const api = makeClient({
      createThread,
      listThreads: vi.fn().mockResolvedValue([first]),
      getThread: vi.fn().mockResolvedValue({ ...first, messages: [], files: [] }),
    })
    render(<GeneralChat api={api} />)
    await screen.findByRole('heading', { name: first.title })
    fireEvent.click(screen.getByRole('button', { name: 'New conversation' }))
    await waitFor(() => expect(createThread).toHaveBeenCalledOnce())
    const history = within(screen.getByRole('navigation', { name: 'Your conversations' }))
    fireEvent.click(history.getByRole('button', { name: /^Existing thread/ }))
    await screen.findByRole('heading', { name: first.title })
    fireEvent.change(screen.getByLabelText('Message General Chat'), { target: { value: 'Still writing' } })
    await act(async () => finish({ ...makeThread('two'), title: 'Finished in background', saved: true }))
    expect(history.getByRole('button', { name: /^Finished in background/ })).toBeVisible()
    expect(screen.getByRole('heading', { name: first.title })).toBeVisible()
    expect(screen.getByLabelText('Message General Chat')).toHaveValue('Still writing')
    expect(api.turn).not.toHaveBeenCalled()
  })

  it.for([
    { path: 'new conversation', failure: '401', error: new GeneralChatApiError('Unauthorized', 401) },
    { path: 'new conversation', failure: '403', error: new GeneralChatApiError('Forbidden', 403) },
    { path: 'new conversation', failure: 'generic', error: new Error('Old client failed') },
    { path: 'first send', failure: '401', error: new GeneralChatApiError('Unauthorized', 401) },
    { path: 'first send', failure: '403', error: new GeneralChatApiError('Forbidden', 403) },
    { path: 'first send', failure: 'generic', error: new Error('Old client failed') },
  ])('ignores a stale $failure createThread rejection during $path', async ({ path, error }, { onTestFinished }) => {
    const removeItem = vi.fn()
    vi.stubGlobal('sessionStorage', { removeItem })
    onTestFinished(() => { vi.unstubAllGlobals() })
    let rejectCreate!: (reason: unknown) => void
    const oldApi = makeClient({
      createThread: vi.fn(() => new Promise<GeneralThread>((_resolve, reject) => { rejectCreate = reject })),
    })
    const newApi = makeClient({
      createThread: vi.fn().mockResolvedValue(makeThread('new-client-thread')),
    })
    const view = render(<GeneralChat api={oldApi} />)
    await screen.findByRole('heading', { name: 'A space to think out loud' })
    const composer = screen.getByLabelText('Message General Chat')

    if (path === 'new conversation') {
      const newConversation = screen.getByRole('button', { name: 'New conversation' })
      await waitFor(() => expect(newConversation).toBeEnabled())
      fireEvent.click(newConversation)
    } else {
      fireEvent.change(composer, { target: { value: 'Old private draft' } })
      const sendMessage = screen.getByRole('button', { name: 'Send message' })
      await waitFor(() => expect(sendMessage).toBeEnabled())
      fireEvent.click(sendMessage)
    }
    await waitFor(() => expect(oldApi.createThread).toHaveBeenCalledOnce())

    view.rerender(<GeneralChat api={newApi} />)
    await screen.findByRole('heading', { name: 'A space to think out loud' })
    const fresh = screen.getByLabelText('Message General Chat')
    expect(fresh).toHaveValue('')
    fireEvent.change(fresh, { target: { value: 'New draft' } })
    await act(async () => { rejectCreate(error) })
    expect(removeItem).not.toHaveBeenCalledWith('meridian-general-chat-token')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Message General Chat')).toHaveValue('New draft')

    if (path === 'new conversation') {
      const newConversation = screen.getByRole('button', { name: 'New conversation' })
      await waitFor(() => expect(newConversation).toBeEnabled())
      fireEvent.click(newConversation)
    } else {
      const sendMessage = screen.getByRole('button', { name: 'Send message' })
      await waitFor(() => expect(sendMessage).toBeEnabled())
      fireEvent.click(sendMessage)
    }
    await waitFor(() => expect(newApi.createThread).toHaveBeenCalledOnce())
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('coalesces rapid sends while the first thread is being created', async () => {
    let resolveCreate!: (thread: GeneralThread) => void
    const createThread = vi.fn(() => new Promise<GeneralThread>((resolve) => { resolveCreate = resolve }))
    const turn = vi.fn().mockResolvedValue(undefined)
    const api = makeClient({ createThread, turn })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Start this once' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

    await waitFor(() => expect(createThread).toHaveBeenCalledOnce())
    resolveCreate(makeThread('created-thread'))
    await waitFor(() => expect(turn).toHaveBeenCalledOnce())
    expect(turn).toHaveBeenCalledWith(
      'created-thread',
      expect.objectContaining({ message: 'Start this once', mode: 'auto' }),
      expect.any(AbortSignal),
      expect.any(Function),
    )
  })

  it('keeps Web off when the preference changes during thread creation', async () => {
    let resolveCreate!: (thread: GeneralThread) => void
    const createThread = vi.fn(() => new Promise<GeneralThread>((resolve) => { resolveCreate = resolve }))
    const turn = vi.fn().mockResolvedValue(undefined)
    const api = makeClient({ createThread, turn })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Answer locally if Web turns off' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(createThread).toHaveBeenCalledOnce())
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'off' } })
    resolveCreate(makeThread('created-thread'))

    await waitFor(() => expect(turn).toHaveBeenCalledOnce())
    expect(screen.getByLabelText('Web research mode')).toHaveValue('off')
    expect(turn).toHaveBeenCalledWith(
      'created-thread',
      expect.objectContaining({ message: 'Answer locally if Web turns off', mode: 'off' }),
      expect.any(AbortSignal),
      expect.any(Function),
    )
  })

  it('ignores a stale Web-off session poll that resolves after a public turn starts', async () => {
    let resolvePoll!: (config: GeneralConfig) => void
    let finishTurn!: () => void
    const pendingPoll = new Promise<GeneralConfig>((resolve) => { resolvePoll = resolve })
    const pendingTurn = new Promise<void>((resolve) => { finishTurn = resolve })
    const getConfig = vi.fn()
      .mockResolvedValueOnce({ models: ['local-llama'], web_available: true })
      .mockReturnValueOnce(pendingPoll)
    const signals: AbortSignal[] = []
    const api = makeClient({
      getConfig,
      turn: async (_id, _input, signal, onEvent) => {
        signals.push(signal)
        onEvent({ type: 'delta', text: 'The newer public turn is still running.' })
        await pendingTurn
        onEvent({ type: 'done' })
      },
    })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent(window, new Event('focus'))
    await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(2))
    fireEvent.change(composer, { target: { value: 'Check a current public fact' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(signals).toHaveLength(1))

    await act(async () => { resolvePoll({ models: ['local-llama'], web_available: true, web_off: true }) })
    expect(signals[0]?.aborted).toBe(false)
    expect(screen.getByLabelText('Web research mode')).toHaveValue('auto')
    await act(async () => { finishTurn() })
    expect(await screen.findByText('The newer public turn is still running.')).toBeVisible()
  })

  it('aborts active public work when Web is turned off', async () => {
    const signals: AbortSignal[] = []
    const api = makeClient({
      turn: async (_id, input, signal, onEvent) => {
        expect(input.mode).toBe('auto')
        signals.push(signal)
        onEvent({ type: 'delta', text: 'Public work started.' })
        await new Promise<void>((_resolve, reject) => {
          signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
        })
      },
    })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Start public research' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await waitFor(() => expect(signals).toHaveLength(1))
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'off' } })
    await waitFor(() => expect(signals[0]?.aborted).toBe(true))
    expect(await screen.findByText('Response stopped.')).toBeVisible()
  })

  it('explains why Start research is disabled when public research is unavailable', async () => {
    const available: GeneralConfig = { models: ['local-llama'], web_available: true }
    const getConfig = vi.fn()
      .mockResolvedValueOnce(available)
      .mockResolvedValue({ ...available, web_available: false })
    const api = makeClient({ getConfig })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Research a public topic' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByLabelText('Edit research plan')
    fireEvent(window, new Event('focus'))

    const start = screen.getByRole('button', { name: 'Start research' })
    await waitFor(() => expect(start).toBeDisabled())
    expect(screen.getByText(/Web research is unavailable right now. Keep this plan/)).toBeVisible()
    expect(start).toHaveAttribute('aria-describedby', 'gc-plan-start-reason')
  })

  it('explains why restoring an earlier question is disabled while a plan is pending', async () => {
    const turn = vi.fn(async (
      _id: string,
      _input: { message: string; model: string; mode: 'auto' | 'off' | 'deep' },
      _signal: AbortSignal,
      onEvent: (event: GeneralTurnEvent) => void,
    ) => {
      onEvent({ type: 'research_status', code: 'planner_unavailable', text: 'The local planner could not finish.', retryable: true })
      onEvent({ type: 'done' })
    })
    const api = makeClient({ turn })
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'First question for local answer' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByRole('button', { name: 'Edit original question' })

    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Plan another research question' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByLabelText('Edit research plan')

    const recover = screen.getByRole('button', { name: 'Edit original question' })
    expect(recover).toBeDisabled()
    const reasonId = recover.getAttribute('aria-describedby')
    expect(reasonId).toBeTruthy()
    expect(screen.getByText('Discard the pending research plan before editing the earlier question.')).toBeVisible()
  })

  it('returns focus to the composer after discarding a plan', async () => {
    const api = makeClient()
    render(<GeneralChat api={api} />)

    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Research this topic' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    await screen.findByLabelText('Edit research plan')
    fireEvent.click(screen.getByRole('button', { name: 'Discard plan' }))

    await waitFor(() => expect(composer).toHaveFocus())
  })

  it('does not offer a declined Deep plan for dispatch', async () => {
    const api = makeClient({ plan: vi.fn().mockResolvedValue({ plan: 'Research: no' }) })
    render(<GeneralChat api={api} />)
    const composer = await screen.findByLabelText('Message General Chat')
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'deep' } })
    fireEvent.change(composer, { target: { value: 'Check this topic' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('no public lookup')
    expect(composer).toHaveValue('Check this topic')
    expect(screen.queryByRole('button', { name: 'Start research' })).not.toBeInTheDocument()
    expect(api.turn).not.toHaveBeenCalled()
  })
})
