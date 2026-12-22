import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { GeneralChat } from './GeneralChat'
import { GeneralChatApiError } from './api'
import type { GeneralChatClient, GeneralThread, GeneralTurnEvent } from './types'

function makeThread(id = 'thread-1'): GeneralThread {
  return { id, title: 'New conversation', mode: 'auto', updated_at: 1_800_000_000 }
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

  it('clears a transcript when a session check becomes unavailable', async () => {
    const reopen = vi.fn()
    const thread = makeThread()
    const getConfig = vi.fn().mockResolvedValueOnce({ models: ['local-llama'], web_available: true }).mockRejectedValue(new GeneralChatApiError('Unavailable', 503))
    const api = makeClient({ getConfig, listThreads: vi.fn().mockResolvedValue([thread]), getThread: vi.fn().mockResolvedValue({ ...thread, files: [], messages: [{ role: 'assistant', content: 'Private transcript', sources: [], queries: [] }] }) })
    render(<GeneralChat api={api} embedded onReopen={reopen} />)
    expect(await screen.findByText('Private transcript')).toBeVisible()
    fireEvent.focus(window)
    await waitFor(() => expect(screen.queryByText('Private transcript')).not.toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Reopen General Chat' }))
    expect(reopen).toHaveBeenCalledOnce()
  })

  it('keeps a standalone grant through a missing thread and a transient poll failure', async () => {
    const thread = makeThread()
    const getConfig = vi.fn().mockResolvedValueOnce({ models: ['local-llama'], web_available: true }).mockRejectedValue(new TypeError('offline'))
    const api = makeClient({ getConfig, listThreads: vi.fn().mockResolvedValue([thread]), getThread: vi.fn().mockRejectedValue(new GeneralChatApiError('Missing conversation', 404)) })
    render(<GeneralChat api={api} />)
    await screen.findByRole('alert')
    fireEvent.focus(window)
    await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(2))
    expect(screen.getByLabelText('Message General Chat')).toBeVisible()
    fireEvent.focus(window)
    await screen.findByText('Your General Chat session ended')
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

  it('keeps the web disclosure visible and moves focus into and out of the mobile drawer', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query === '(max-width: 760px)',
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }))
    try {
      const view = render(<GeneralChat api={makeClient()} />)
      const notice = await screen.findByText('Web searches may include details from messages and files.')
      expect(notice).toBeVisible()
      const drawer = screen.getByRole('complementary', { hidden: true })
      expect(drawer).toHaveAttribute('aria-hidden', 'true')
      expect(drawer.inert).toBe(true)
      const open = screen.getByRole('button', { name: 'Open conversation list' })
      fireEvent.click(open)
      const close = within(drawer).getByRole('button', { name: 'Close conversation list' })
      expect(close).toHaveFocus()
      expect(drawer.inert).toBe(false)
      fireEvent.click(close)
      await waitFor(() => expect(open).toHaveFocus())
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

  it('shows an error event beside the partial answer that streamed before it', async () => {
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

    expect(await screen.findByText('Partial answer before failure.')).toBeInTheDocument()
    expect(await screen.findByText('The provider stopped before finishing this answer.')).toBeInTheDocument()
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
    expect(transcript.scrollTop).toBe(200)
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

  it('clears the workspace when an API request reports a revoked session', async () => {
    const thread = makeThread()
    const client = makeClient({
      listThreads: vi.fn().mockResolvedValue([thread]),
      getThread: vi.fn().mockResolvedValue({ ...thread, messages: [], files: [] }),
      uploadFile: vi.fn().mockRejectedValue(new GeneralChatApiError('Session expired', 401)),
    })
    render(<GeneralChat api={client} />)

    await screen.findByRole('heading', { name: 'A space to think out loud' })
    fireEvent.change(screen.getByLabelText('Choose files to attach'), {
      target: { files: [new File(['private draft'], 'notes.txt', { type: 'text/plain' })] },
    })

    expect(await screen.findByRole('heading', { name: 'Your General Chat session ended' })).toBeInTheDocument()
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
})
