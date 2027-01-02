import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { GeneralChat } from './GeneralChat'
import { GeneralChatApi, GeneralChatApiError } from './api'
import type { GeneralChatClient, GeneralThreadDetails, GeneralTurnEvent } from './types'
import type { WorkspaceTransport } from './workspaceApi'

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

function responses(events: GeneralTurnEvent[]) {
  return new Response(events.map((event) => JSON.stringify(event)).join('\n') + '\n',
    { headers: { 'Content-Type': 'application/x-ndjson' } })
}

describe('General Chat request boundaries', () => {
  it('reconnects once at the last acknowledged event and suppresses replayed bytes', async () => {
    const key = 'test-stable-request-id'
    const first = { type: 'delta' as const, text: 'a[1]', seq: 1, turn_id: key }
    const fetcher = vi.fn().mockResolvedValueOnce(responses([first])).mockResolvedValueOnce(responses([
      first, { type: 'delta', text: '\r\nb', seq: 2, turn_id: key }, { type: 'done', seq: 3, turn_id: key },
    ]))
    vi.stubGlobal('fetch', fetcher)
    const received: GeneralTurnEvent[] = []
    await new GeneralChatApi('scoped').turn('thread', { message: 'Build it', mode: 'auto', model: 'local', request_key: key },
      new AbortController().signal, (item) => received.push(item))
    expect(received.map((event) => event.seq)).toEqual([1, 2, 3])
    expect(fetcher).toHaveBeenCalledTimes(2)
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toMatchObject({ after_event: 1, request_key: key })
  })

  it('keeps the temporary scope on the right paths and never sends cookies on downloads', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ id: 'abc', temporary: true }))
      .mockResolvedValueOnce(new Response('hello', { headers: { 'Content-Type': 'application/octet-stream' } }))
      .mockResolvedValueOnce(Response.json([]))
    vi.stubGlobal('fetch', fetcher)
    const api = new GeneralChatApi('scoped-grant', '/meridian/api/general')
    await api.createThread(undefined, { temporary: true })
    await api.download('/threads/abc/attachments/1/download')
    await api.listThreads()
    for (const [, init] of fetcher.mock.calls) {
      expect(init).toMatchObject({ credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer' })
      expect(new Headers(init.headers).get('authorization')).toBe('Bearer scoped-grant')
    }
    expect(fetcher.mock.calls[1][0]).toBe('/meridian/api/general/threads/abc/attachments/1/download')
    expect(fetcher.mock.calls.map(([, init]) => new Headers(init.headers).get('x-general-temporary'))).toEqual(['1', '1', null])
    await expect(api.download('/%2e%2e/vaults')).rejects.toThrow('Invalid chat operation')
    await expect(api.request('https://example.org')).rejects.toThrow('Invalid chat operation')
    expect(fetcher).toHaveBeenCalledTimes(3)
  })

  it('never retries an authorization failure or a malformed sequence', async () => {
    const key = 'test-stable-request-id'
    const fetcher = vi.fn().mockResolvedValueOnce(responses([
      { type: 'delta', text: 'not deliverable', seq: 2, turn_id: key },
    ])).mockResolvedValueOnce(Response.json({ detail: 'No access' }, { status: 401 }))
    vi.stubGlobal('fetch', fetcher)
    const send = () => new GeneralChatApi('scoped').turn('id', { message: 'hi', mode: 'off', model: 'local', request_key: key },
      new AbortController().signal, vi.fn())
    await expect(send()).rejects.toMatchObject({ status: 502 })
    await expect(send()).rejects.toMatchObject({ status: 401 })
    expect(fetcher).toHaveBeenCalledTimes(2)
  })
})

function fixture(temporary = false, linkedProject?: string) {
  const original: GeneralThreadDetails = {
    id: 'original', title: 'Original chat', updated_at: 100, mode: 'auto', saved: true,
    project_id: linkedProject ?? null,
    messages: [
      { role: 'user', id: 10, content: 'A private first draft', queries: [], sources: [] },
      { role: 'assistant', id: 11, content: 'A private answer.', queries: [], sources: [] },
    ], files: [],
  }
  const branch = { ...original, title: 'New branch', id: 'branch', messages: [] }
  let deleted = false
  const workspace: WorkspaceTransport = {
    request: vi.fn(async (path: string, init?: RequestInit) => {
      if (path === '/projects') return linkedProject && !deleted ? [{ id: linkedProject, name: 'Demo', head: 'r' }] : []
      if (linkedProject && path === '/projects/' + linkedProject) {
        if (init?.method === 'DELETE') {
          deleted = true
          return
        }
        return {
          project_id: linkedProject, head: 'r', revision_id: 'r', files: [], selected_paths: [],
          instructions: '', parent: null, manifest_digest: 'stub',
        }
      }
      if (path.endsWith('/runs') || path.endsWith('/revisions')) return []
      if (path === '/tools') return { documents: [], execution: [], vision: false, image: false, speech: false, transcription: false }
      if (path.endsWith('/branch')) return branch
      return {}
    }) as WorkspaceTransport['request'],
    download: vi.fn(),
  }
  const client: GeneralChatClient = {
    workspace,
    getConfig: vi.fn().mockResolvedValue({ models: ['local'], web_available: true }),
    listThreads: vi.fn().mockResolvedValue([original]),
    getThread: vi.fn().mockImplementation(async (id: string) => id === 'branch' ? branch : original),
    createThread: vi.fn().mockResolvedValue({ ...branch, title: 'New chat', temporary, saved: !temporary }),
    deleteThread: vi.fn().mockResolvedValue(undefined), plan: vi.fn(), turn: vi.fn(),
    uploadFile: vi.fn().mockResolvedValue({ id: 9, name: 'logic.zig' }), deleteFile: vi.fn(),
  }
  return { client, workspace, original }
}

describe('Conversation workspace', () => {
  it('continues in the open chat after deleting its project without sending a stale revision', async () => {
    const { client, workspace } = fixture(false, 'project')
    const turn = vi.fn<GeneralChatClient['turn']>().mockResolvedValue(undefined)
    client.turn = turn
    render(<GeneralChat api={client} embedded />)
    fireEvent.click(await screen.findByRole('button', { name: 'Open project checks and preview' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete project' }))
    const confirm = screen.getByRole('group', { name: 'Confirm project deletion' })
    fireEvent.click(within(confirm).getByRole('button', { name: 'Delete project' }))
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Confirm project deletion' })).toBeNull())
    expect(workspace.request).toHaveBeenCalledWith('/projects/project', { method: 'DELETE' })
    expect(screen.queryByRole('button', { name: 'Return to linked project' })).toBeNull()
    expect(screen.getByText('A private answer.')).toBeInTheDocument()
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: 'Continue here' } })
    fireEvent.submit(composer.closest('form')!)
    await waitFor(() => expect(turn).toHaveBeenCalledOnce())
    expect(turn.mock.calls[0][0]).toBe('original')
    expect(turn.mock.calls[0][1]).not.toHaveProperty('project_revision')
    expect(turn.mock.calls[0][1]).not.toHaveProperty('selected_paths')
  })

  it('branches an edited first question without mutating or resending the original', async () => {
    const { client, workspace } = fixture()
    render(<GeneralChat api={client} embedded />)
    const editButton = await screen.findByRole('button', { name: 'Edit in a new chat' })
    await waitFor(() => expect(editButton).toBeEnabled())
    fireEvent.click(editButton)
    await waitFor(() => expect(screen.getByLabelText('Message General Chat')).toHaveValue('A private first draft'))
    expect(workspace.request).toHaveBeenCalledWith('/threads/original/branch', expect.objectContaining({
      method: 'POST', body: expect.stringContaining('"through_message_id":0'),
    }))
    expect(screen.getByRole('heading', { name: 'New branch' })).toBeInTheDocument()
    expect(client.turn).not.toHaveBeenCalled()
    expect(client.deleteThread).not.toHaveBeenCalled()
  })

  it('does not list temporary work and deletes it before returning to saved history', async () => {
    const { client } = fixture(true)
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    render(<GeneralChat api={client} embedded />)
    await screen.findByText('A private answer.')
    fireEvent.click(screen.getByText('Temporary chat'))
    fireEvent.click(screen.getByRole('button', { name: 'Start temporary chat' }))
    await screen.findByRole('button', { name: 'End temporary chat' })
    expect(client.createThread).toHaveBeenCalledWith(undefined, { temporary: true })
    expect(screen.queryByRole('button', { name: 'Delete New chat' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^Original chat/ }))
    await screen.findByText('A private answer.')
    expect(client.deleteThread).toHaveBeenCalledWith('branch')
  })

  it('accepts a dropped source file and saves a web preference before the next message', async () => {
    const { client, workspace } = fixture()
    render(<GeneralChat api={client} />)
    await screen.findByText('A private answer.')
    const source = new File(['const index = table[1];'], 'logic.zig')
    fireEvent.drop(screen.getByRole('main'), { dataTransfer: { files: [source] } })
    await screen.findByRole('button', { name: 'logic.zig' })
    expect(client.uploadFile).toHaveBeenCalledWith('original', source)
    fireEvent.change(screen.getByLabelText('Web research mode'), { target: { value: 'off' } })
    await waitFor(() => expect(workspace.request).toHaveBeenCalledWith('/preferences',
      { method: 'POST', body: '{"web_off":true}' }))
  })

  it.each(['rejection', 'stream error'])('restores padded code after %s and reloads the exact retry', async (failure) => {
    const { client, original } = fixture()
    const request = '  \n\trows[2] = "π"  \n\treturn rows[2]\n\n'
    const received: string[] = []
    client.turn = vi.fn<GeneralChatClient['turn']>(async (_id, input, _signal, emit) => {
      received.push(input.message)
      if (received.length === 1) {
        if (failure === 'rejection') throw new GeneralChatApiError('Retry this turn.', 502)
        emit({ type: 'delta', text: 'Incomplete response.' })
        emit({ type: 'error', text: 'Retry this turn.' })
        return
      }
      original.messages.push(
        { id: 12, role: 'user', content: input.message, queries: [], sources: [] },
        { id: 13, role: 'assistant', content: 'Retry complete.', queries: [], sources: [] },
      )
      emit({ type: 'delta', text: 'Retry complete.' })
      emit({ type: 'done' })
    })

    const view = render(<GeneralChat api={client} embedded />)
    await screen.findByText('A private answer.')
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: request } })
    fireEvent.submit(composer.closest('form')!)
    expect(await screen.findByText('Retry this turn.')).toBeVisible()
    if (failure === 'stream error') expect(screen.queryByText('Incomplete response.')).not.toBeInTheDocument()
    await waitFor(() => expect(composer).toHaveValue(request))
    expect(received).toEqual([request])

    fireEvent.submit(composer.closest('form')!)
    expect(await screen.findByText('Retry complete.')).toBeVisible()
    expect(received).toEqual([request, request])
    const attempts = vi.mocked(client.turn).mock.calls
    expect(attempts[0][1].request_key).toBeTruthy()
    expect(attempts[1][1]).toEqual(attempts[0][1])
    expect(screen.getByRole('region', { name: 'Conversation' })).not.toHaveTextContent('Incomplete response.')
    const current = within(screen.getByRole('region', { name: 'Conversation' }))
    expect(current.getAllByText(request, { normalizer: text => text })).toHaveLength(1)
    expect(composer).toHaveValue('')
    view.unmount()
    vi.mocked(client.getThread).mockClear()
    render(<GeneralChat api={client} embedded />)
    await screen.findByText('Retry complete.')
    expect(client.getThread).toHaveBeenCalled()
    const transcript = screen.getByRole('region', { name: 'Conversation' })
    expect(within(transcript).getByText(request, { normalizer: text => text }).textContent).toBe(request)
    expect(screen.queryByText('Incomplete response.')).not.toBeInTheDocument()
  })

  it('keeps an Auto research source expandable while a bracketed Unicode code handoff stays intact', async () => {
    const { client, workspace, original } = fixture()
    const researchQuestion = 'What is the current sample rate?'
    const codeRequest = '  Create an artifact with this exact literal:\n\tconst measurements = ["µm", "π"]; // [keep]\n'
    const codeLiteral = 'const measurements = ["µm", "π"]; // [keep]'
    const turn = vi.fn(async (
      _threadId: Parameters<GeneralChatClient['turn']>[0],
      input: Parameters<GeneralChatClient['turn']>[1],
      _signal: Parameters<GeneralChatClient['turn']>[2],
      emit: Parameters<GeneralChatClient['turn']>[3],
    ) => {
      if (input.message === researchQuestion) {
        // A branch after a live turn reopens its saved prefix to resolve the
        // server-assigned assistant ID. Never substitute a local array index.
        original.messages.push(
          { id: 12, role: 'user', content: researchQuestion, queries: [], sources: [] },
          { id: 13, role: 'assistant', content: 'The synthetic result reports 48 kHz [1].', queries: [], sources: [] },
        )
        emit({ type: 'query', text: 'sample rate current specification' })
        emit({
          type: 'source',
          id: 1,
          title: 'Synthetic research source',
          url: 'https://example.test/rate',
          publisher: 'Private fixture',
          passage: 'The synthetic source reports 48 kHz.',
          location: 'section 2',
        })
        emit({ type: 'delta', text: 'The synthetic result reports 48 kHz [1].' })
      } else {
        emit({ type: 'delta', text: `Created the requested artifact:\n\n\`${codeLiteral}\`` })
      }
      emit({ type: 'done' })
    })
    client.turn = turn
    render(<GeneralChat api={client} embedded />)

    await screen.findByText('A private answer.')
    expect(screen.getByLabelText('Web research mode')).toHaveValue('auto')
    const composer = screen.getByLabelText('Message General Chat')
    fireEvent.change(composer, { target: { value: researchQuestion } })
    fireEvent.submit(composer.closest('form')!)

    expect(await screen.findByText(/The synthetic result reports 48 kHz/)).toBeVisible()
    expect(screen.getByRole('link', { name: '1' })).toHaveAttribute('href', 'https://example.test/rate')
    expect(turn).toHaveBeenNthCalledWith(1, 'original', expect.objectContaining({
      message: researchQuestion,
      mode: 'auto',
    }), expect.any(AbortSignal), expect.any(Function))
    fireEvent.click(screen.getByText('Sources').closest('summary')!)
    const sourceTitle = await screen.findByText('Synthetic research source')
    expect(sourceTitle.closest('.gc-source-card')!).toHaveTextContent('1')
    fireEvent.click(screen.getByText(/Read supporting passage/))
    expect(screen.getByText('The synthetic source reports 48 kHz.')).toBeVisible()

    fireEvent.change(composer, { target: { value: codeRequest } })
    fireEvent.submit(composer.closest('form')!)
    expect(await screen.findByText(codeLiteral, { exact: true })).toBeVisible()
    expect(turn).toHaveBeenNthCalledWith(2, 'original', expect.objectContaining({
      message: codeRequest,
      mode: 'auto',
    }), expect.any(AbortSignal), expect.any(Function))

    const handoffButtons = screen.getAllByRole('button', { name: 'Edit in a new chat' })
    fireEvent.click(handoffButtons[handoffButtons.length - 1])
    await waitFor(() => expect(screen.getByLabelText('Message General Chat')).toHaveValue(codeRequest))
    expect(workspace.request).toHaveBeenCalledWith('/threads/original/branch', expect.objectContaining({
      method: 'POST', body: expect.stringContaining('"through_message_id":13'),
    }))
    expect(screen.getByRole('heading', { name: 'New branch' })).toBeInTheDocument()
  })
})
