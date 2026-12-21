import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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
  it('shows its isolation and local model state with web research on by default', async () => {
    render(<GeneralChat api={makeClient()} />)

    expect(await screen.findByRole('heading', { name: 'A space to think out loud' })).toBeInTheDocument()
    expect(screen.getByText('Local model')).toBeInTheDocument()
    expect(screen.getAllByText('No vaults or memory').length).toBeGreaterThan(0)
    expect(screen.getByLabelText('Web research mode')).toHaveValue('auto')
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
})
