import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { AnswerTools, AttachmentViewer, MediaComposer } from './MediaTools'
import { formatBytes } from './formatBytes'
import type { MediaCapabilities } from './MediaTools'
import type { WorkspaceTransport } from './workspaceApi'
import type { GeneralFile, GeneralMessage } from './types'

const capabilities: MediaCapabilities = {
  documents: ['docx', 'xlsx', 'pptx', 'pdf', 'csv'],
  vision: true,
  ocr: true,
  image: true,
  transcription: true,
  speech: true,
  video: false,
}

const assistantMessage: GeneralMessage = {
  id: 21,
  role: 'assistant',
  content: 'A concise checked response.',
  sources: [],
  queries: [],
}

const csvFile: GeneralFile = { id: 8, name: 'sales.csv' }

function makeTransport(requestResult: unknown = {}, blob = new Blob(['native artifact'])) {
  const request = vi.fn().mockResolvedValue(requestResult)
  const download = vi.fn().mockResolvedValue(blob)
  return { transport: { request, download } as unknown as WorkspaceTransport, request, download }
}

function installObjectUrlMocks(onTestFinished: (callback: () => void) => void) {
  const previousCreate = URL.createObjectURL
  const previousRevoke = URL.revokeObjectURL
  const create = vi.fn(() => 'blob:media-tools-test')
  const revoke = vi.fn()
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: create })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: revoke })
  onTestFinished(() => {
    if (previousCreate) Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: previousCreate })
    else Reflect.deleteProperty(URL, 'createObjectURL')
    if (previousRevoke) Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: previousRevoke })
    else Reflect.deleteProperty(URL, 'revokeObjectURL')
  })
  return { create, revoke }
}

describe('General Chat media tools', () => {
  it('shows useful local capability explanations beneath the single plus control', () => {
    const { transport } = makeTransport()
    render(
      <MediaComposer
        transport={transport}
        capabilities={null}
        disabled={false}
        threadId={null}
        ensureThread={vi.fn().mockResolvedValue('thread-new')}
        onDraft={vi.fn()}
        onFile={vi.fn()}
        onError={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Add media or dictation' }))
    expect(screen.getByRole('region', { name: 'Media tools' })).toBeInTheDocument()
    expect(screen.getByText('Checking local transcription…')).toBeInTheDocument()
    expect(screen.getByText('Checking local image tools…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Start mic' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Describe image' })).toBeDisabled()
  })

  it('creates an image only after a user describes it and ensures a thread', async () => {
    const file: GeneralFile = { id: 17, name: 'image-ab12.png' }
    const { transport, request } = makeTransport(file)
    const ensureThread = vi.fn().mockResolvedValue('new-thread')
    const onFile = vi.fn()
    render(
      <MediaComposer
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId={null}
        ensureThread={ensureThread}
        onDraft={vi.fn()}
        onFile={onFile}
        onError={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Add media or dictation' }))
    fireEvent.click(screen.getByRole('button', { name: 'Describe image' }))
    fireEvent.change(screen.getByLabelText('Image description'), { target: { value: 'A small botanical drawing on cream paper' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create image' }))

    await waitFor(() => expect(onFile).toHaveBeenCalledWith('new-thread', file))
    expect(ensureThread).toHaveBeenCalledOnce()
    expect(request).toHaveBeenCalledOnce()
    expect(request.mock.calls[0]?.[0]).toBe('/threads/new-thread/image')
    expect(request.mock.calls[0]?.[1]).toMatchObject({ method: 'POST', cache: 'no-store' })
    expect(JSON.parse(String(request.mock.calls[0]?.[1]?.body))).toEqual({ prompt: 'A small botanical drawing on cream paper' })
  })

  it('records only after an explicit click, stops the microphone, and puts an editable transcript in the composer', async ({ onTestFinished }) => {
    const trackStop = vi.fn()
    const getUserMedia = vi.fn().mockResolvedValue({ getTracks: () => [{ stop: trackStop }] })
    const oldMediaDevices = navigator.mediaDevices
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } })
    onTestFinished(() => {
      if (oldMediaDevices) Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: oldMediaDevices })
      else Reflect.deleteProperty(navigator, 'mediaDevices')
    })

    class FakeRecorder {
      state: RecordingState = 'inactive'
      mimeType = 'audio/webm'
      ondataavailable: ((event: BlobEvent) => void) | null = null
      onstop: (() => void) | null = null
      onerror: ((event: Event) => void) | null = null
      constructor(_stream: MediaStream) {}
      start() { this.state = 'recording' }
      stop() {
        if (this.state === 'inactive') return
        this.ondataavailable?.({ data: new Blob(['sample voice'], { type: this.mimeType }) } as BlobEvent)
        this.state = 'inactive'
        this.onstop?.()
      }
    }
    vi.stubGlobal('MediaRecorder', FakeRecorder as unknown as typeof MediaRecorder)
    onTestFinished(() => vi.unstubAllGlobals())
    const { transport, request } = makeTransport({ text: 'Recognized words to review.' })
    const onDraft = vi.fn()
    render(
      <MediaComposer
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-1"
        ensureThread={vi.fn()}
        onDraft={onDraft}
        onFile={vi.fn()}
        onError={vi.fn()}
      />,
    )

    expect(getUserMedia).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Add media or dictation' }))
    fireEvent.click(screen.getByRole('button', { name: 'Start mic' }))
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledOnce())
    fireEvent.click(await screen.findByRole('button', { name: 'Stop & transcribe' }))

    await waitFor(() => expect(onDraft).toHaveBeenCalledWith('Recognized words to review.'))
    expect(trackStop).toHaveBeenCalledOnce()
    expect(request.mock.calls[0]?.[0]).toBe('/media/transcribe')
    expect(request.mock.calls[0]?.[1]).toMatchObject({ method: 'POST', cache: 'no-store' })
  })

  it('keeps unavailable tools out of replies and copies the original response on demand', async ({ onTestFinished }) => {
    const { transport, request, download } = makeTransport()
    const message = { ...assistantMessage, content: '  **Example**\n\n\tlist[1] = "π"  \n\n' }
    const offline = { ...capabilities, documents: [], speech: false }
    const previous = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    const writeText = vi.fn().mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error('denied'))
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    onTestFinished(() => {
      if (previous) Object.defineProperty(navigator, 'clipboard', previous)
      else Reflect.deleteProperty(navigator, 'clipboard')
    })
    const common = { transport, capabilities: offline, disabled: false, threadId: 'thread-1', onError: vi.fn() }
    render(
      <>
        <AnswerTools {...common} message={message} />
        <MediaComposer {...common} ensureThread={vi.fn()} onDraft={vi.fn()} onFile={vi.fn()} />
      </>,
    )

    expect(screen.queryByText(/unavailable/i)).toBeNull()
    expect(screen.queryByRole('button', { name: 'Export response' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Read aloud' })).toBeNull()
    expect(writeText).not.toHaveBeenCalled()
    const copy = screen.getByRole('button', { name: 'Copy response' })
    fireEvent.click(copy)
    expect(await screen.findByRole('status')).toHaveTextContent('Response copied.')
    expect(writeText).toHaveBeenCalledWith(message.content)
    fireEvent.click(copy)
    expect(await screen.findByText(/Select the response text and copy it manually/)).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Add media or dictation' }))
    const panel = screen.getByRole('region', { name: 'Media tools' })
    expect(within(panel).getByText(/Document export is unavailable/)).toBeVisible()
    expect(within(panel).getByText(/Local speech is unavailable/)).toBeVisible()
    expect(request).not.toHaveBeenCalled()
    expect(download).not.toHaveBeenCalled()
  })

  it('scopes export fields to each live answer and returns focus on Escape', () => {
    const { transport } = makeTransport()
    const props = {
      transport, disabled: false, threadId: 'thread-1', onError: vi.fn(),
      capabilities: { ...capabilities, documents: ['pdf'] as MediaCapabilities['documents'] },
    }
    const message = { role: 'assistant', content: 'First answer.', sources: [], queries: [] }
    render(
      <>
        <AnswerTools {...props} message={message} />
        <AnswerTools {...props} message={{ ...message, content: 'Second answer.' }} />
      </>,
    )
    expect(screen.queryByLabelText('Export title')).toBeNull()
    const triggers = screen.getAllByRole('button', { name: 'Export response' })
    expect(triggers).toHaveLength(2)
    for (const trigger of triggers) {
      expect(trigger).toHaveAttribute('aria-expanded', 'false')
      fireEvent.click(trigger)
    }
    const panels = screen.getAllByRole('group', { name: 'Export options' })
    const titles = panels.map(panel => within(panel).getByLabelText('Export title'))
    expect(titles[0].id).not.toBe(titles[1].id)
    panels.forEach((panel, index) => {
      expect(triggers[index]).toHaveAttribute('aria-controls', panel.id)
      expect(within(panel).getByLabelText('Download response as')).toHaveValue('pdf')
      expect(within(panel).getByRole('button', { name: 'Download PDF' })).toBeEnabled()
    })
    fireEvent.change(titles[1], { target: { value: 'Second title' } })
    titles[1].focus()
    fireEvent.keyDown(titles[1], { key: 'Escape', isComposing: true })
    expect(titles[1]).toHaveFocus()
    expect(triggers[1]).toHaveAttribute('aria-expanded', 'true')
    fireEvent.keyDown(titles[1], { key: 'Escape' })
    expect(triggers[1]).toHaveFocus()
    expect(triggers[1]).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByLabelText('Export title')).toHaveValue('General Chat response')
    fireEvent.click(triggers[1])
    expect(screen.getByDisplayValue('Second title')).toBeVisible()
    fireEvent.keyDown(triggers[1], { key: 'Escape' })
    expect(triggers[1]).toHaveAttribute('aria-expanded', 'false')
    expect(triggers[0]).toHaveAttribute('aria-expanded', 'true')
  })

  it('downloads a native answer through the local deliver route and can save that artifact', async ({ onTestFinished }) => {
    installObjectUrlMocks(onTestFinished)
    const { transport, download } = makeTransport({}, new Blob(['docx bytes']))
    const onSaveArtifact = vi.fn().mockResolvedValue(undefined)
    render(
      <AnswerTools
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-1"
        message={assistantMessage}
        onError={vi.fn()}
        onSaveArtifact={onSaveArtifact}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Export response' }))
    fireEvent.click(screen.getByRole('button', { name: 'Download DOCX' }))
    await waitFor(() => expect(download).toHaveBeenCalledOnce())
    expect(download.mock.calls[0]?.[0]).toBe('/threads/thread-1/deliver')
    expect(download.mock.calls[0]?.[1]).toMatchObject({ method: 'POST', cache: 'no-store' })
    expect(JSON.parse(String(download.mock.calls[0]?.[1]?.body))).toEqual({ format: 'docx', title: 'General Chat response', message_id: 21 })

    fireEvent.click(await screen.findByRole('button', { name: 'Save last download to project' }))
    await waitFor(() => expect(onSaveArtifact).toHaveBeenCalledWith('General Chat response.docx', expect.any(Blob)))
  })

  it('narrates locally and exposes an explicit Stop control', async ({ onTestFinished }) => {
    installObjectUrlMocks(onTestFinished)
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {})
    vi.spyOn(HTMLMediaElement.prototype, 'load').mockImplementation(() => {})
    onTestFinished(() => vi.restoreAllMocks())
    const { transport, download } = makeTransport({}, new Blob(['wav bytes']))
    render(
      <AnswerTools
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-1"
        message={assistantMessage}
        onError={vi.fn()}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Read aloud' }))
    await waitFor(() => expect(screen.getByLabelText('Narrated response playback')).toBeInTheDocument())
    expect(download.mock.calls[0]?.[0]).toBe('/media/speech')
    expect(download.mock.calls[0]?.[1]).toMatchObject({ method: 'POST', cache: 'no-store' })
    fireEvent.click(screen.getByRole('button', { name: 'Stop narration' }))
    expect(screen.getByRole('status')).toHaveTextContent('Narration stopped.')
  })

  it('inspects a spreadsheet, runs a deterministic calculation, and transfers the assumptions to the composer', async () => {
    const inspection = { name: csvFile.name, text: 'month,total\nJan,5\nFeb,8', has_original: true, size: 35 }
    const result = { sheet: '', cells: 'A1:A10', operation: 'sum', value: '13', numbers: 2, omitted: 8, method: 'Blanks, booleans and nonnumeric cells excluded. Formulas are never evaluated.' }
    const { transport, request } = makeTransport()
    request.mockResolvedValueOnce(inspection).mockResolvedValueOnce(result)
    const onDraft = vi.fn()
    render(
      <AttachmentViewer
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-1"
        file={csvFile}
        onError={vi.fn()}
        onFile={vi.fn()}
        onClose={vi.fn()}
        onDraft={onDraft}
      />,
    )

    const dialog = await screen.findByRole('dialog', { name: csvFile.name })
    expect(within(dialog).getByText(/month,total/)).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Calculate' }))
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Add result to composer' }))

    expect(request.mock.calls[0]?.[0]).toBe('/threads/thread-1/attachments/8/inspect')
    expect(request.mock.calls[1]?.[0]).toBe('/threads/thread-1/attachments/8/calculate')
    expect(JSON.parse(String(request.mock.calls[1]?.[1]?.body))).toEqual({ sheet: '', cells: 'A1:A10', operation: 'sum' })
    expect(onDraft).toHaveBeenCalledWith(expect.stringContaining('sales.csv: sum (A1:A10) = 13. 2 numeric cells used; 8 cells omitted.'))
  })

  it('downloads the original attachment and imports it only after an explicit project action', async ({ onTestFinished }) => {
    installObjectUrlMocks(onTestFinished)
    const { transport, request, download } = makeTransport()
    request.mockResolvedValue({ name: csvFile.name, text: 'private source', has_original: true, size: 4096 })
    let finishDownload!: (blob: Blob) => void
    download.mockReturnValueOnce(new Promise<Blob>((resolve) => { finishDownload = resolve }))
    const onClose = vi.fn()
    const onImport = vi.fn().mockResolvedValue(undefined)
    render(
      <AttachmentViewer
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-2"
        file={csvFile}
        onError={vi.fn()}
        onFile={vi.fn()}
        onClose={onClose}
        onImport={onImport}
        onDraft={vi.fn()}
      />,
    )
    const dialog = await screen.findByRole('dialog', { name: csvFile.name })
    expect(within(dialog).getByText(`${formatBytes(4096)} original`)).toBeInTheDocument()
    const original = within(dialog).getByRole('button', { name: 'Download original' })
    original.focus()
    fireEvent.click(original)
    expect(download).toHaveBeenCalledWith('/threads/thread-2/attachments/8/download', expect.objectContaining({ cache: 'no-store' }))
    expect(original).toBeDisabled()
    expect(dialog).toHaveFocus()
    expect(onImport).not.toHaveBeenCalled()
    finishDownload(new Blob(['private source']))
    await within(dialog).findByText('Downloaded sales.csv.')
    fireEvent.change(within(dialog).getByLabelText('Project path'), { target: { value: 'reports/source-sales.csv' } })
    const importButton = within(dialog).getByRole('button', { name: 'Import attachment' })
    importButton.focus()
    fireEvent.click(importButton)
    expect(onImport).toHaveBeenCalledWith('reports/source-sales.csv')
    expect(importButton).toBeDisabled()
    expect(dialog).toHaveFocus()
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledOnce()
    await within(dialog).findByText('Imported as reports/source-sales.csv.')
  })

  it('sends normalized image edit coordinates and creates a separate attachment', async ({ onTestFinished }) => {
    installObjectUrlMocks(onTestFinished)
    const png = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])], { type: 'application/octet-stream' })
    const { transport, request } = makeTransport({}, png)
    request.mockImplementation(async (path: string) => path.endsWith('/inspect')
      ? { name: 'garden.png', text: 'A garden', has_original: true, size: png.size }
      : { id: 19, name: 'edit-19.png' })
    const onFile = vi.fn()
    render(
      <AttachmentViewer
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-3"
        file={{ id: 11, name: 'garden.png' }}
        onError={vi.fn()}
        onFile={onFile}
        onClose={vi.fn()}
        onDraft={vi.fn()}
      />,
    )
    const image = await screen.findByAltText('Original attachment: garden.png')
    fireEvent.change(screen.getByLabelText('Region left percent'), { target: { value: '10' } })
    fireEvent.change(screen.getByLabelText('Region top percent'), { target: { value: '15' } })
    fireEvent.change(screen.getByLabelText('Region width percent'), { target: { value: '50' } })
    fireEvent.change(screen.getByLabelText('Region height percent'), { target: { value: '50' } })
    fireEvent.change(screen.getByLabelText('Change in selected region'), { target: { value: 'Add a pale blue flower' } })
    fireEvent.click(screen.getByRole('button', { name: 'Edit selected region' }))

    await waitFor(() => expect(onFile).toHaveBeenCalledWith('thread-3', { id: 19, name: 'edit-19.png' }))
    const imageCall = request.mock.calls.find(([path]) => path === '/threads/thread-3/image')
    expect(imageCall).toBeDefined()
    expect(JSON.parse(String(imageCall?.[1]?.body))).toEqual({ prompt: 'Add a pale blue flower', source_id: 11, region: [0.1, 0.15, 0.6, 0.65] })
    expect(image).toHaveAttribute('alt', 'Original attachment: garden.png')
  })

  it('retains the image edit prompt on composing, handled, and nested Escape', async ({ onTestFinished }) => {
    installObjectUrlMocks(onTestFinished)
    const png = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])], { type: 'application/octet-stream' })
    const { transport, request } = makeTransport({}, png)
    request.mockImplementation(async (path: string) => path.endsWith('/inspect')
      ? { name: 'garden.png', text: 'A garden', has_original: true, size: png.size }
      : { id: 19, name: 'edit-19.png' })
    const onClose = vi.fn()
    render(
      <AttachmentViewer
        transport={transport}
        capabilities={capabilities}
        disabled={false}
        threadId="thread-3"
        file={{ id: 11, name: 'garden.png' }}
        onError={vi.fn()}
        onFile={vi.fn()}
        onClose={onClose}
        onDraft={vi.fn()}
      />,
    )

    const dialog = await screen.findByRole('dialog', { name: 'garden.png' })
    const prompt = within(dialog).getByLabelText('Change in selected region')
    fireEvent.change(prompt, { target: { value: 'Keep this image edit prompt' } })
    fireEvent.keyDown(prompt, { key: 'Escape', isComposing: true })

    const handledEscape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
    handledEscape.preventDefault()
    prompt.dispatchEvent(handledEscape)

    const nestedDialog = document.createElement('div')
    nestedDialog.setAttribute('role', 'dialog')
    dialog.append(nestedDialog)
    nestedDialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))

    expect(screen.getByRole('dialog', { name: 'garden.png' })).toBeInTheDocument()
    expect(prompt).toHaveValue('Keep this image edit prompt')
    expect(onClose).not.toHaveBeenCalled()

    fireEvent.keyDown(prompt, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledOnce()
  })
})
