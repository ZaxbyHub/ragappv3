import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from 'react'
import { Copy, FileDown, Volume2 } from 'lucide-react'
import type { WorkspaceTransport } from './workspaceApi'
import type { GeneralFile, GeneralMessage } from './types'
import { formatBytes } from './formatBytes'
import './mediaTools.css'

export type MediaDocumentFormat = 'docx' | 'xlsx' | 'pptx' | 'pdf' | 'csv'

/** Capability response returned by GET /tools. */
export interface MediaCapabilities {
  documents: MediaDocumentFormat[]
  vision: boolean
  ocr: boolean
  image: boolean
  transcription: boolean
  speech: boolean
  video: boolean
  execution?: unknown
}

export interface MediaComposerProps {
  transport: WorkspaceTransport
  capabilities: MediaCapabilities | null
  disabled: boolean
  threadId: string | null
  ensureThread: () => Promise<string | null>
  onDraft: (text: string) => void
  onFile: (threadId: string, file: GeneralFile) => void
  onError: (error: unknown) => void
}

export interface AnswerToolsProps {
  transport: WorkspaceTransport
  capabilities: MediaCapabilities | null
  disabled: boolean
  threadId: string
  message: GeneralMessage
  onError: (error: unknown) => void
  onSaveArtifact?: (filename: string, blob: Blob) => Promise<void>
}

export interface AttachmentViewerProps {
  transport: WorkspaceTransport
  capabilities: MediaCapabilities | null
  disabled: boolean
  threadId: string
  file: GeneralFile
  onError: (error: unknown) => void
  onFile: (threadId: string, file: GeneralFile) => void
  onClose: () => void
  onImport?: (path: string) => Promise<void>
  onDraft: (text: string) => void
}

const MAX_AUDIO_BYTES = 8 * 1024 * 1024
const MAX_IMAGE_BYTES = 16 * 1024 * 1024
const MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
const MAX_SPEECH_CHARS = 4000

interface AttachmentInspection {
  name: string
  text: string
  has_original: boolean
  size: number
}

interface CalculationResult {
  sheet: string
  cells: string
  operation: 'sum' | 'mean' | 'min' | 'max' | 'count'
  value: string
  numbers: number
  omitted: number
  method: string
}

interface Region {
  left: number
  top: number
  width: number
  height: number
}

function isAbortError(error: unknown): boolean {
  return typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError'
}

function messageFor(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback
}

function attachmentPath(threadId: string, fileId: number, suffix: string): string {
  return `/threads/${encodeURIComponent(threadId)}/attachments/${fileId}/${suffix}`
}

function safeFilename(value: string, fallback: string): string {
  const cleaned = [...value.normalize('NFKC')]
    .map((character) => {
      const code = character.charCodeAt(0)
      return /[\\/:*?"<>|]/.test(character) || code < 32 || code === 127 ? '-' : character
    })
    .join('')
    .trim()
    .replace(/\s+/g, ' ')
  return (cleaned || fallback).slice(0, 100)
}

function useObjectUrls() {
  const owned = useRef(new Set<string>())

  const create = useCallback((blob: Blob) => {
    const url = URL.createObjectURL(blob)
    owned.current.add(url)
    return url
  }, [])

  const revoke = useCallback((url: string | null) => {
    if (url && owned.current.delete(url)) URL.revokeObjectURL(url)
  }, [])

  useEffect(() => () => {
    for (const url of owned.current) URL.revokeObjectURL(url)
    owned.current.clear()
  }, [])

  return { create, revoke }
}

function downloadBlob(blob: Blob, filename: string, createUrl: (blob: Blob) => string, revokeUrl: (url: string | null) => void): void {
  const url = createUrl(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.rel = 'noopener'
  document.body.append(link)
  link.click()
  link.remove()
  window.setTimeout(() => revokeUrl(url), 1000)
}

function detectImageType(bytes: Uint8Array): string | null {
  if (bytes.length >= 8 && bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47 && bytes[4] === 0x0d && bytes[5] === 0x0a && bytes[6] === 0x1a && bytes[7] === 0x0a) return 'image/png'
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return 'image/jpeg'
  if (bytes.length >= 6 && String.fromCharCode(...bytes.subarray(0, 6)).startsWith('GIF8')) return 'image/gif'
  if (bytes.length >= 12 && String.fromCharCode(...bytes.subarray(0, 4)) === 'RIFF' && String.fromCharCode(...bytes.subarray(8, 12)) === 'WEBP') return 'image/webp'
  return null
}

function isImageName(name: string): boolean {
  return /\.(?:png|jpe?g|gif|webp)$/i.test(name)
}

function isSheetName(name: string): boolean {
  return /\.(?:csv|xlsx)$/i.test(name)
}

function normalizedRegion(region: Region): number[] {
  const left = Math.min(99, Math.max(0, region.left)) / 100
  const top = Math.min(99, Math.max(0, region.top)) / 100
  const width = Math.min(100 - left * 100, Math.max(1, region.width)) / 100
  const height = Math.min(100 - top * 100, Math.max(1, region.height)) / 100
  return [left, top, left + width, top + height]
}

export function MediaComposer({
  transport,
  capabilities,
  disabled,
  threadId,
  ensureThread,
  onDraft,
  onFile,
  onError,
}: MediaComposerProps) {
  const [open, setOpen] = useState(false)
  const [imagePrompt, setImagePrompt] = useState('')
  const [imageEditor, setImageEditor] = useState(false)
  const [busy, setBusy] = useState(false)
  const [recording, setRecording] = useState(false)
  const [requestingMic, setRequestingMic] = useState(false)
  const [status, setStatus] = useState('')
  const recorderRef = useRef<MediaRecorder | null>(null)
  const streamRef = useRef<MediaStream | null>(null)
  const chunksRef = useRef<Blob[]>([])
  const byteCountRef = useRef(0)
  const cancelCaptureRef = useRef(false)
  const captureGenerationRef = useRef(0)
  const overflowRef = useRef(false)
  const timerRef = useRef<number | null>(null)
  const requestRef = useRef<AbortController | null>(null)
  const keyRef = useRef('')
  const activeRef = useRef(true)
  const contextKey = `${threadId ?? 'new'}:${disabled ? 'disabled' : 'ready'}`
  keyRef.current = contextKey

  const releaseStream = useCallback(() => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current)
    timerRef.current = null
    for (const track of streamRef.current?.getTracks() ?? []) track.stop()
    streamRef.current = null
  }, [])

  const cancelMedia = useCallback(() => {
    cancelCaptureRef.current = true
    captureGenerationRef.current += 1
    requestRef.current?.abort()
    requestRef.current = null
    const recorder = recorderRef.current
    recorderRef.current = null
    if (recorder && recorder.state !== 'inactive') recorder.stop()
    releaseStream()
    chunksRef.current = []
    byteCountRef.current = 0
    setRecording(false)
    setRequestingMic(false)
    setBusy(false)
  }, [releaseStream])

  useEffect(() => {
    activeRef.current = true
    return () => {
      activeRef.current = false
      cancelMedia()
    }
  }, [contextKey, cancelMedia])

  const transcribe = useCallback(async (blob: Blob, ownerKey: string) => {
    if (blob.size === 0 || blob.size > MAX_AUDIO_BYTES) {
      setStatus('This recording is empty or larger than the 8 MB local limit.')
      return
    }
    const controller = new AbortController()
    requestRef.current = controller
    setBusy(true)
    setStatus('Transcribing on this installation…')
    const form = new FormData()
    const audioType = blob.type.toLowerCase()
    const extension = audioType.includes('ogg') ? 'ogg' : audioType.includes('mp4') ? 'm4a' : audioType.includes('wav') ? 'wav' : 'webm'
    form.append('file', new File([blob], `dictation.${extension}`, { type: blob.type || 'audio/webm' }))
    try {
      const result = await transport.request<{ text: string }>('/media/transcribe', {
        method: 'POST',
        body: form,
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      if (typeof result.text !== 'string' || !result.text.trim() || result.text.length > 50_000) throw new Error('The local transcription was empty or too long.')
      onDraft(result.text)
      setStatus('Transcript added to the composer. Review or edit it before sending.')
    } catch (error) {
      if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'Local transcription failed.'))
        onError(error)
      }
    } finally {
      if (requestRef.current === controller) requestRef.current = null
      if (activeRef.current && keyRef.current === ownerKey) setBusy(false)
    }
  }, [onDraft, onError, transport])

  const startRecording = useCallback(async () => {
    if (disabled || capabilities?.transcription !== true || busy || recording || requestingMic) return
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined') {
      setStatus('This browser cannot record audio here. Type your message instead.')
      return
    }
    const ownerKey = keyRef.current
    const captureId = ++captureGenerationRef.current
    cancelCaptureRef.current = false
    overflowRef.current = false
    chunksRef.current = []
    byteCountRef.current = 0
    setRequestingMic(true)
    setStatus('Waiting for microphone permission…')
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
      if (!activeRef.current || keyRef.current !== ownerKey || disabled || cancelCaptureRef.current || captureId !== captureGenerationRef.current) {
        for (const track of stream.getTracks()) track.stop()
        return
      }
      setRequestingMic(false)
      streamRef.current = stream
      const recorder = new MediaRecorder(stream)
      recorderRef.current = recorder
      recorder.ondataavailable = (event) => {
        if (!event.data.size || !activeRef.current || keyRef.current !== ownerKey || cancelCaptureRef.current || captureId !== captureGenerationRef.current) return
        byteCountRef.current += event.data.size
        if (byteCountRef.current > MAX_AUDIO_BYTES) {
          overflowRef.current = true
          if (recorder.state !== 'inactive') recorder.stop()
          releaseStream()
          return
        }
        chunksRef.current.push(event.data)
      }
      recorder.onerror = (event) => {
        if (!activeRef.current || keyRef.current !== ownerKey || captureId !== captureGenerationRef.current) return
        setStatus('Recording stopped because the browser reported an audio error.')
        onError(event)
      }
      recorder.onstop = () => {
        recorderRef.current = null
        releaseStream()
        setRecording(false)
        if (!activeRef.current || keyRef.current !== ownerKey || cancelCaptureRef.current || captureId !== captureGenerationRef.current) return
        if (overflowRef.current) {
          chunksRef.current = []
          setStatus('Recording stopped at the 8 MB local limit. Try a shorter recording.')
          return
        }
        const recorded = new Blob(chunksRef.current, { type: recorder.mimeType || 'audio/webm' })
        chunksRef.current = []
        void transcribe(recorded, ownerKey)
      }
      recorder.start(1000)
      setRecording(true)
      setStatus('Recording. Stop to review a local transcript, or cancel to discard it.')
      timerRef.current = window.setTimeout(() => {
        if (recorder.state !== 'inactive') recorder.stop()
      }, 60_000)
    } catch (error) {
      releaseStream()
      if (activeRef.current && keyRef.current === ownerKey && captureId === captureGenerationRef.current) {
        setRequestingMic(false)
        setStatus(messageFor(error, 'Microphone access is unavailable. You can type instead.'))
        onError(error)
      }
    }
  }, [busy, capabilities?.transcription, disabled, onError, recording, releaseStream, requestingMic, transcribe])

  const stopRecording = useCallback(() => {
    cancelCaptureRef.current = false
    const recorder = recorderRef.current
    if (recorder && recorder.state !== 'inactive') {
      recorder.stop()
      releaseStream()
    }
  }, [releaseStream])

  const createImage = useCallback(async () => {
    const prompt = imagePrompt.trim()
    if (!prompt || prompt.length > 2000 || disabled || capabilities?.image !== true || busy) return
    const ownerKey = keyRef.current
    setBusy(true)
    setStatus('Creating the image locally…')
    const controller = new AbortController()
    requestRef.current = controller
    try {
      const actualThreadId = threadId ?? await ensureThread()
      if (!actualThreadId || !activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      const file = await transport.request<GeneralFile>(`/threads/${encodeURIComponent(actualThreadId)}/image`, {
        method: 'POST',
        body: JSON.stringify({ prompt }),
        headers: { 'Content-Type': 'application/json' },
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      onFile(actualThreadId, file)
      setImagePrompt('')
      setImageEditor(false)
      setStatus('Image added as a new attachment. The source image remains unchanged when editing.')
    } catch (error) {
      if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'Local image creation failed.'))
        onError(error)
      }
    } finally {
      if (requestRef.current === controller) requestRef.current = null
      if (activeRef.current && keyRef.current === ownerKey) setBusy(false)
    }
  }, [busy, capabilities?.image, disabled, ensureThread, imagePrompt, onError, onFile, threadId, transport])

  const transcriptionNote = capabilities === null
    ? 'Checking local transcription…'
    : capabilities.transcription
      ? 'Microphone starts only after you choose Dictate. The transcript is editable before sending.'
      : 'Local transcription is unavailable. You can type your message instead.'
  const imageNote = capabilities === null
    ? 'Checking local image tools…'
    : capabilities.image
      ? 'Describe an image to create a new private attachment.'
      : 'Local image generation is unavailable. You can still attach a file or type a request.'

  return (
    <div className="gc-media-composer">
      <button
        className="gc-media-plus"
        type="button"
        aria-label={open ? 'Close media tools' : 'Add media or dictation'}
        aria-expanded={open}
        aria-controls="gc-media-tools-panel"
        disabled={disabled}
        onClick={() => setOpen((value) => !value)}
      >
        <span aria-hidden="true">{open ? '×' : '+'}</span>
      </button>
      {open && !disabled && (
        <section className="gc-media-panel" id="gc-media-tools-panel" aria-label="Media tools">
          <div className="gc-media-panel-heading">
            <div>
              <strong>Media tools</strong>
              <span>Local processing, only when you choose it</span>
            </div>
            <button className="gc-media-close" type="button" aria-label="Close media tools" onClick={() => setOpen(false)}>×</button>
          </div>

          <div className="gc-media-tool-row">
            <div className="gc-media-tool-copy">
              <strong>Dictate</strong>
              <span>{transcriptionNote}</span>
            </div>
            {!recording && requestingMic ? (
              <button className="gc-media-link" type="button" onClick={() => { cancelCaptureRef.current = true; captureGenerationRef.current += 1; setRequestingMic(false); setStatus('Microphone request cancelled.') }}>Cancel mic request</button>
            ) : !recording ? (
              <button className="gc-media-action" type="button" disabled={!capabilities?.transcription || busy} onClick={() => void startRecording()}>
                {busy ? 'Working…' : 'Start mic'}
              </button>
            ) : (
              <div className="gc-media-action-group">
                <span className="gc-media-recording" aria-live="polite"><i aria-hidden="true" /> Recording</span>
                <button className="gc-media-action" type="button" onClick={stopRecording}>Stop &amp; transcribe</button>
                <button className="gc-media-link" type="button" onClick={() => { cancelMedia(); setStatus('Recording discarded.') }}>Cancel</button>
              </div>
            )}
          </div>

          <div className="gc-media-tool-row">
            <div className="gc-media-tool-copy">
              <strong>Create image</strong>
              <span>{imageNote}</span>
            </div>
            <button className="gc-media-action" type="button" disabled={!capabilities?.image || busy} onClick={() => setImageEditor((value) => !value)}>
              Describe image
            </button>
          </div>

          {capabilities && !capabilities.documents?.length && (
            <p className="gc-media-hint">Document export is unavailable. Use Copy beneath a response to keep the text.</p>
          )}
          {capabilities && !capabilities.speech && (
            <p className="gc-media-hint">Local speech is unavailable. You can still read and copy any response.</p>
          )}
          {imageEditor && capabilities?.image && (
            <div className="gc-media-image-editor">
              <label htmlFor="gc-image-prompt">Image description</label>
              <textarea
                id="gc-image-prompt"
                value={imagePrompt}
                maxLength={2000}
                rows={3}
                placeholder="Describe the image you want to make…"
                disabled={busy}
                onChange={(event) => setImagePrompt(event.target.value)}
              />
              <div className="gc-media-image-actions">
                <span>{imagePrompt.length}/2000</span>
                <button className="gc-media-action gc-media-primary" type="button" disabled={!imagePrompt.trim() || busy} onClick={() => void createImage()}>
                  {busy ? 'Creating…' : 'Create image'}
                </button>
              </div>
            </div>
          )}
          {status && <p className="gc-media-status" role="status">{status}</p>}
          {busy && <button className="gc-media-link" type="button" onClick={() => { cancelMedia(); setStatus('Media request cancelled.') }}>Cancel media request</button>}
        </section>
      )}
    </div>
  )
}

export function AnswerTools({ transport, capabilities, disabled, threadId, message, onError, onSaveArtifact }: AnswerToolsProps) {
  const exportId = useId()
  const exportButton = useRef<HTMLButtonElement>(null)
  const [showExport, setShowExport] = useState(false)
  const [selectedFormat, setFormat] = useState<MediaDocumentFormat | null>(null)
  const [title, setTitle] = useState('General Chat response')
  const [specText, setSpecText] = useState('')
  const [busy, setBusy] = useState<'download' | 'speech' | 'save' | null>(null)
  const [status, setStatus] = useState('')
  const [audioUrl, setAudioUrl] = useState<string | null>(null)
  const [artifact, setArtifact] = useState<{ filename: string; blob: Blob } | null>(null)
  const controllerRef = useRef<AbortController | null>(null)
  const audioRef = useRef<HTMLAudioElement | null>(null)
  const keyRef = useRef('')
  const activeRef = useRef(true)
  const key = `${threadId}:${message.id ?? 'draft'}`
  keyRef.current = key
  const { create: createUrl, revoke: revokeUrl } = useObjectUrls()
  const assistantMessage = message.role === 'assistant'
  const supportedFormats = capabilities?.documents ?? []
  const format = selectedFormat ?? supportedFormats[0] ?? 'docx'
  const formatAvailable = supportedFormats.includes(format)
  const canSpeak = capabilities?.speech === true && message.content.length > 0 && message.content.length <= MAX_SPEECH_CHARS

  useEffect(() => {
    activeRef.current = true
    const audio = audioRef.current
    return () => {
      activeRef.current = false
      controllerRef.current?.abort()
      controllerRef.current = null
      audio?.pause()
      if (audio) audio.src = ''
    }
  }, [key, disabled])

  useEffect(() => () => revokeUrl(audioUrl), [audioUrl, revokeUrl])

  useEffect(() => {
    setAudioUrl(null)
    setArtifact(null)
    setStatus('')
  }, [key])

  const downloadAnswer = useCallback(async () => {
    if (disabled || busy || !assistantMessage || !formatAvailable || !message.content.trim()) return
    const ownerKey = keyRef.current
    const controller = new AbortController()
    controllerRef.current = controller
    setBusy('download')
    setStatus('Preparing a native file locally…')
    try {
      let spec: Record<string, unknown> | undefined
      if (specText.trim()) {
        const parsed: unknown = JSON.parse(specText)
        if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) throw new Error('Structured specification must be a JSON object.')
        const object = parsed as Record<string, unknown>
        if (object.format !== format) throw new Error(`Structured specification format must be “${format}”.`)
        spec = object
      }
      const body: Record<string, unknown> = {
        format,
        title: title.trim().slice(0, 200) || 'General Chat response',
        ...(spec ? { spec } : message.id ? { message_id: message.id } : { text: message.content }),
      }
      const blob = await transport.download(`/threads/${encodeURIComponent(threadId)}/deliver`, {
        method: 'POST',
        body: JSON.stringify(body),
        headers: { 'Content-Type': 'application/json' },
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      if (blob.size === 0 || blob.size > MAX_DOCUMENT_BYTES) throw new Error('The exported file is empty or exceeds the 32 MB browser limit.')
      const filename = `${safeFilename(title, 'general-chat')}.${format}`
      setArtifact({ filename, blob })
      downloadBlob(blob, filename, createUrl, revokeUrl)
      setStatus(`Downloaded ${filename}.`)
    } catch (error) {
      if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'The file could not be prepared.'))
        onError(error)
      }
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null
      if (activeRef.current && keyRef.current === ownerKey) setBusy(null)
    }
  }, [assistantMessage, busy, createUrl, disabled, format, formatAvailable, message.content, message.id, onError, revokeUrl, specText, threadId, title, transport])

  const createSpeech = useCallback(async () => {
    if (disabled || busy || !canSpeak) return
    const ownerKey = keyRef.current
    const controller = new AbortController()
    controllerRef.current = controller
    setBusy('speech')
    setStatus('Preparing local narration…')
    try {
      const blob = await transport.download('/media/speech', {
        method: 'POST',
        body: JSON.stringify({ text: message.content }),
        headers: { 'Content-Type': 'application/json' },
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      if (blob.size === 0 || blob.size > MAX_AUDIO_BYTES) throw new Error('Narration is empty or exceeds the 8 MB browser limit.')
      const previous = audioUrl
      const next = createUrl(new Blob([blob], { type: 'audio/wav' }))
      setAudioUrl(next)
      revokeUrl(previous)
      setStatus('Narration ready. Use the player or Stop to interrupt playback.')
    } catch (error) {
      if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'Local narration is unavailable.'))
        onError(error)
      }
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null
      if (activeRef.current && keyRef.current === ownerKey) setBusy(null)
    }
  }, [audioUrl, busy, canSpeak, createUrl, disabled, message.content, onError, revokeUrl, transport])

  const stopSpeech = useCallback(() => {
    audioRef.current?.pause()
    if (audioRef.current) audioRef.current.currentTime = 0
    controllerRef.current?.abort()
    controllerRef.current = null
    setBusy(null)
    setStatus('Narration stopped.')
  }, [])

  const saveArtifact = useCallback(async () => {
    if (!artifact || !onSaveArtifact || disabled || busy) return
    const ownerKey = keyRef.current
    setBusy('save')
    setStatus('Saving the downloaded artifact to the project…')
    try {
      await onSaveArtifact(artifact.filename, artifact.blob)
      if (activeRef.current && keyRef.current === ownerKey) setStatus(`${artifact.filename} saved to the project.`)
    } catch (error) {
      if (activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'The artifact could not be saved to the project.'))
        onError(error)
      }
    } finally {
      if (activeRef.current && keyRef.current === ownerKey) setBusy(null)
    }
  }, [artifact, busy, disabled, onError, onSaveArtifact])

  function handleExportKey(event: ReactKeyboardEvent<HTMLElement>) {
    if (!showExport || event.key !== 'Escape' || event.defaultPrevented || event.nativeEvent.isComposing) return
    event.stopPropagation()
    setShowExport(false)
    exportButton.current?.focus()
  }

  async function copyResponse() {
    const ownerKey = keyRef.current
    try {
      await navigator.clipboard.writeText(message.content)
      if (activeRef.current && keyRef.current === ownerKey) setStatus('Response copied.')
    } catch {
      if (activeRef.current && keyRef.current === ownerKey) setStatus('Copy failed. Select the response text and copy it manually.')
    }
  }

  if (!assistantMessage) return null

  return (
    <>
      <button className="gc-inline-button" type="button" aria-label="Copy response" disabled={busy !== null} onClick={() => void copyResponse()}>
        <Copy size={13} aria-hidden="true" /> Copy
      </button>
      {supportedFormats.length > 0 && (
        <button
          ref={exportButton}
          className="gc-inline-button"
          type="button"
          aria-label="Export response"
          aria-expanded={showExport}
          aria-controls={showExport ? exportId : undefined}
          onKeyDown={handleExportKey}
          onClick={() => setShowExport(value => !value)}
        >
          <FileDown size={13} aria-hidden="true" /> Export
        </button>
      )}
      {showExport && supportedFormats.length > 0 && (
        <div
          role="group"
          aria-label="Export options"
          className="gc-answer-tools"
          id={exportId}
        >
          <div className="gc-answer-export">
            <label className="gc-visually-hidden" htmlFor={`gc-export-format-${exportId}`}>Download response as</label>
            <select id={`gc-export-format-${exportId}`} onKeyDown={handleExportKey} value={format} disabled={disabled || busy !== null} onChange={(event) => setFormat(event.target.value as MediaDocumentFormat)}>
              {(['docx', 'xlsx', 'pptx', 'pdf', 'csv'] as const).map((candidate) => (
                <option key={candidate} value={candidate} disabled={!supportedFormats.includes(candidate)}>{candidate.toUpperCase()}{capabilities && !supportedFormats.includes(candidate) ? ' · unavailable' : ''}</option>
              ))}
            </select>
            <label className="gc-visually-hidden" htmlFor={`gc-export-title-${exportId}`}>Export title</label>
            <input id={`gc-export-title-${exportId}`} onKeyDown={handleExportKey} value={title} maxLength={200} disabled={disabled || busy !== null} onChange={(event) => setTitle(event.target.value)} />
            <button type="button" className="gc-media-action" disabled={disabled || busy !== null || !formatAvailable || !message.content.trim()} onKeyDown={handleExportKey} onClick={() => void downloadAnswer()}>
              {busy === 'download' ? 'Preparing…' : `Download ${format.toUpperCase()}`}
            </button>
          </div>
          {!formatAvailable && <p className="gc-media-hint">{format.toUpperCase()} export is unavailable on this installation. Try a supported format or copy the response.</p>}
          {onSaveArtifact && artifact && (
            <button className="gc-media-link" type="button" disabled={disabled || busy !== null} onKeyDown={handleExportKey} onClick={() => void saveArtifact()}>
              {busy === 'save' ? 'Saving…' : 'Save last download to project'}
            </button>
          )}
          <details className="gc-answer-spec">
            <summary onKeyDown={handleExportKey}>Use a structured document specification</summary>
            <label htmlFor={`gc-export-spec-${exportId}`}>JSON object for local document authoring</label>
            <textarea
              id={`gc-export-spec-${exportId}`}
              value={specText}
              onKeyDown={handleExportKey}
              maxLength={200_000}
              rows={4}
              disabled={disabled || busy !== null}
              placeholder={`{"format":"${format}","title":"...","blocks":[...]}`}
              onChange={(event) => setSpecText(event.target.value)}
            />
            <span>The specification must include the selected format and a title. It is validated by the local author.</span>
          </details>
        </div>
      )}
      {capabilities?.speech && (
        <div className="gc-answer-speech">
          <button className="gc-inline-button" type="button" disabled={disabled || busy !== null || !canSpeak} onClick={() => void createSpeech()}>
            <Volume2 size={13} aria-hidden="true" /> {busy === 'speech' ? 'Preparing narration…' : 'Read aloud'}
          </button>
          {audioUrl && (
            <audio ref={audioRef} src={audioUrl} controls preload="none" aria-label="Narrated response playback">
              <track
                kind="captions"
                srcLang="en"
                label="Response text"
                src={`data:text/vtt,WEBVTT%0A%0A00%3A00%3A00.000%20--%3E%2001%3A00%3A00.000%0A${encodeURIComponent(message.content)}`}
              />
            </audio>
          )}
          {(audioUrl || busy === 'speech') && <button className="gc-media-link" type="button" onClick={stopSpeech}>Stop narration</button>}
          {message.content.length > MAX_SPEECH_CHARS && <span className="gc-media-hint">Read aloud supports up to 4,000 characters.</span>}
        </div>
      )}
      {busy === 'download' && controllerRef.current && (
        <button className="gc-media-link" type="button" onClick={() => {
          controllerRef.current?.abort()
          controllerRef.current = null
          setBusy(null)
          setStatus('Request cancelled.')
        }}>Cancel current request</button>
      )}
      {status && <p className="gc-media-status" role="status">{status}</p>}
    </>
  )
}

export function AttachmentViewer({
  transport,
  capabilities,
  disabled,
  threadId,
  file,
  onError,
  onFile,
  onClose,
  onImport,
  onDraft,
}: AttachmentViewerProps) {
  const [inspection, setInspection] = useState<AttachmentInspection | null>(null)
  const [loading, setLoading] = useState(true)
  const [imageUrl, setImageUrl] = useState<string | null>(null)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [sheet, setSheet] = useState('')
  const [cells, setCells] = useState('A1:A10')
  const [operation, setOperation] = useState<CalculationResult['operation']>('sum')
  const [calculation, setCalculation] = useState<CalculationResult | null>(null)
  const [projectPath, setProjectPath] = useState(file.name)
  const [region, setRegion] = useState<Region | null>(null)
  const [dragStart, setDragStart] = useState<{ x: number; y: number } | null>(null)
  const [dragRegion, setDragRegion] = useState<Region | null>(null)
  const dialogRef = useRef<HTMLDivElement | null>(null)
  const controllerRef = useRef<AbortController | null>(null)
  const keyRef = useRef('')
  const activeRef = useRef(true)
  const key = `${threadId}:${file.id}:${file.name}:${disabled ? 'disabled' : 'ready'}`
  keyRef.current = key
  const { create: createUrl, revoke: revokeUrl } = useObjectUrls()
  const imageFile = isImageName(file.name)
  const sheetFile = isSheetName(file.name)
  const format = file.name.toLowerCase().endsWith('.xlsx') ? 'xlsx' : 'csv'
  const supported = capabilities?.documents.includes(format) ?? false

  useEffect(() => () => revokeUrl(imageUrl), [imageUrl, revokeUrl])

  useEffect(() => {
    activeRef.current = true
    const controller = new AbortController()
    setInspection(null)
    setImageUrl(null)
    setLoading(true)
    setStatus('')
    setCalculation(null)
    setRegion(null)
    setProjectPath(file.name)
    dialogRef.current?.focus()
    void transport.request<AttachmentInspection>(attachmentPath(threadId, file.id, 'inspect'), {
      method: 'GET',
      cache: 'no-store',
      signal: controller.signal,
    }).then((value) => {
      if (!activeRef.current || keyRef.current !== key || controller.signal.aborted) return
      setInspection(value)
      setLoading(false)
    }).catch((error: unknown) => {
      if (!isAbortError(error) && activeRef.current && keyRef.current === key) {
        setLoading(false)
        setStatus(messageFor(error, 'Attachment details are unavailable.'))
        onError(error)
      }
    })
    if (imageFile) {
      void transport.download(attachmentPath(threadId, file.id, 'download'), {
        cache: 'no-store',
        signal: controller.signal,
      }).then(async (blob) => {
        if (!activeRef.current || keyRef.current !== key || controller.signal.aborted) return
        if (blob.size === 0 || blob.size > MAX_IMAGE_BYTES) throw new Error('Image preview is unavailable for files larger than 16 MB. You can still download the original.')
        const bytes = new Uint8Array(await blob.slice(0, 12).arrayBuffer())
        const type = detectImageType(bytes)
        if (!type) throw new Error('The original does not contain a supported image format. You can still download it.')
        if (!activeRef.current || keyRef.current !== key || controller.signal.aborted) return
         setImageUrl(createUrl(new Blob([blob], { type })))
      }).catch((error: unknown) => {
        if (!isAbortError(error) && activeRef.current && keyRef.current === key) setStatus(messageFor(error, 'Image preview is unavailable.'))
      })
    }
    return () => {
      activeRef.current = false
      controller.abort()
      controllerRef.current?.abort()
      if (controllerRef.current === controller) controllerRef.current = null
    }
  }, [createUrl, file.id, file.name, imageFile, key, onError, threadId, transport])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || event.keyCode === 229) return
      const dialog = dialogRef.current
      const target = event.target
      if (!dialog || !(target instanceof Element) || !dialog.contains(target)) return
      if (target.closest('[role="dialog"]') !== dialog) return
      onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const recordRegion = (element: HTMLElement, x0: number, y0: number, x1: number, y1: number) => {
    const bounds = element.getBoundingClientRect()
    if (!bounds.width || !bounds.height) return
    const left = Math.min(99, Math.max(0, Math.round(Math.min(x0, x1) / bounds.width * 100)))
    const top = Math.min(99, Math.max(0, Math.round(Math.min(y0, y1) / bounds.height * 100)))
    const width = Math.min(100 - left, Math.max(1, Math.round(Math.abs(x1 - x0) / bounds.width * 100)))
    const height = Math.min(100 - top, Math.max(1, Math.round(Math.abs(y1 - y0) / bounds.height * 100)))
    setRegion({ left, top, width, height })
  }

  const pointerPosition = (event: ReactPointerEvent<HTMLDivElement>) => {
    const bounds = event.currentTarget.getBoundingClientRect()
    return {
      x: Math.min(bounds.width, Math.max(0, event.clientX - bounds.left)),
      y: Math.min(bounds.height, Math.max(0, event.clientY - bounds.top)),
    }
  }

  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!capabilities?.image || disabled) return
    event.preventDefault()
    event.currentTarget.setPointerCapture(event.pointerId)
    const point = pointerPosition(event)
    setDragStart(point)
    setDragRegion(null)
  }

  const onPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragStart) return
    const point = pointerPosition(event)
    const bounds = event.currentTarget.getBoundingClientRect()
    const next = {
      left: Math.round(Math.min(dragStart.x, point.x) / bounds.width * 100),
      top: Math.round(Math.min(dragStart.y, point.y) / bounds.height * 100),
      width: Math.max(1, Math.round(Math.abs(point.x - dragStart.x) / bounds.width * 100)),
      height: Math.max(1, Math.round(Math.abs(point.y - dragStart.y) / bounds.height * 100)),
    }
    setDragRegion(next)
  }

  const onPointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!dragStart) return
    const point = pointerPosition(event)
    recordRegion(event.currentTarget, dragStart.x, dragStart.y, point.x, point.y)
    setDragStart(null)
    setDragRegion(null)
    event.currentTarget.releasePointerCapture(event.pointerId)
  }

  const updateRegion = (keyName: keyof Region, value: number) => {
    const current = region ?? { left: 20, top: 20, width: 30, height: 30 }
    const next = { ...current, [keyName]: value }
    next.left = Math.max(0, Math.min(99, next.left))
    next.top = Math.max(0, Math.min(99, next.top))
    next.width = Math.max(1, Math.min(100 - next.left, next.width))
    next.height = Math.max(1, Math.min(100 - next.top, next.height))
    setRegion(next)
  }

  const beginAttachmentAction = useCallback(() => {
    // Disabling a focused action can send the next Escape to the page.
    // Keep focus in this viewer without taking it from a nested dialog.
    const dialog = dialogRef.current
    const active = document.activeElement
    if (dialog && (active === document.body || active?.closest('[role="dialog"]') === dialog)) {
      dialog.focus({ preventScroll: true })
    }
    setBusy(true)
  }, [])

  const downloadOriginal = useCallback(async () => {
    if (disabled || busy || !inspection?.has_original) return
    const ownerKey = keyRef.current
    const controller = new AbortController()
    controllerRef.current = controller
    beginAttachmentAction()
    setStatus('Preparing the original attachment…')
    try {
      const blob = await transport.download(attachmentPath(threadId, file.id, 'download'), {
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      if (blob.size === 0 || blob.size > 64 * 1024 * 1024) throw new Error('The original is empty or exceeds the 64 MB browser download limit.')
      const filename = safeFilename(file.name, `attachment-${file.id}`)
       downloadBlob(blob, filename, createUrl, revokeUrl)
      setStatus(`Downloaded ${filename}.`)
    } catch (error) {
      if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'The original attachment could not be downloaded.'))
        onError(error)
      }
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null
      if (activeRef.current && keyRef.current === ownerKey) setBusy(false)
    }
  }, [beginAttachmentAction, busy, createUrl, disabled, file.id, file.name, inspection?.has_original, onError, revokeUrl, threadId, transport])

  const runCalculation = useCallback(async () => {
    if (!supported || !inspection?.has_original || !cells.trim() || disabled || busy) return
    const ownerKey = keyRef.current
    const controller = new AbortController()
    controllerRef.current = controller
    beginAttachmentAction()
    setStatus('Calculating the selected range locally…')
    try {
      const result = await transport.request<CalculationResult>(attachmentPath(threadId, file.id, 'calculate'), {
        method: 'POST',
        body: JSON.stringify({ sheet: format === 'xlsx' ? sheet.trim() : '', cells: cells.trim(), operation }),
        headers: { 'Content-Type': 'application/json' },
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
      if (!result || typeof result.value !== 'string' || typeof result.omitted !== 'number') throw new Error('The local calculation response was incomplete.')
      setCalculation(result)
      setStatus('Calculation complete. Review the assumptions before using it.')
    } catch (error) {
      if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'The range could not be calculated.'))
        onError(error)
      }
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null
      if (activeRef.current && keyRef.current === ownerKey) setBusy(false)
    }
  }, [beginAttachmentAction, busy, cells, disabled, file.id, format, inspection?.has_original, onError, operation, sheet, supported, threadId, transport])

  const transferCalculation = () => {
    if (!calculation) return
    const sheetText = calculation.sheet ? ` on sheet “${calculation.sheet}”` : ''
    onDraft(`${file.name}: ${calculation.operation}${sheetText} (${calculation.cells}) = ${calculation.value}. ${calculation.numbers} numeric cells used; ${calculation.omitted} cells omitted. ${calculation.method}`)
    setStatus('Calculation and assumptions added to the composer.')
  }

  const importToProject = useCallback(async () => {
    const path = projectPath.trim()
    if (!onImport || !path || disabled || busy) return
    const ownerKey = keyRef.current
    beginAttachmentAction()
    setStatus('Importing this attachment into the selected project…')
    try {
      await onImport(path)
      if (activeRef.current && keyRef.current === ownerKey) setStatus(`Imported as ${path}.`)
    } catch (error) {
      if (activeRef.current && keyRef.current === ownerKey) {
        setStatus(messageFor(error, 'The attachment could not be imported.'))
        onError(error)
      }
    } finally {
      if (activeRef.current && keyRef.current === ownerKey) setBusy(false)
    }
  }, [beginAttachmentAction, busy, disabled, onError, onImport, projectPath])

  const handleClose = () => {
    controllerRef.current?.abort()
    controllerRef.current = null
    onClose()
  }

  const displayedRegion = dragRegion ?? region

  return (
    <div role="presentation" className="gc-attachment-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) handleClose() }}>
      <div className="gc-attachment-dialog" role="dialog" aria-modal="true" aria-labelledby="gc-attachment-title" tabIndex={-1} ref={dialogRef}>
        <header className="gc-attachment-header">
          <div className="gc-attachment-title-wrap">
            <span className="gc-attachment-kicker">Private attachment</span>
            <h2 id="gc-attachment-title">{file.name}</h2>
          </div>
          <button className="gc-media-close" type="button" aria-label="Close attachment viewer" onClick={handleClose}>×</button>
        </header>

        <div className="gc-attachment-body">
          {loading && <p className="gc-media-hint" role="status">Loading attachment details…</p>}
          {inspection && (
            <>
              <div className="gc-attachment-meta">
                <span>{inspection.has_original ? `${formatBytes(inspection.size)} original` : 'Original file unavailable'}</span>
                <button className="gc-media-action" type="button" disabled={disabled || busy || !inspection.has_original} onClick={() => void downloadOriginal()}>
                  Download original
                </button>
              </div>

              {imageFile && inspection.has_original && (
                <section className="gc-attachment-section">
                  <h3>Image preview</h3>
                  {imageUrl ? (
                    <div
                      className={`gc-image-region${capabilities?.image ? ' is-editable' : ''}`}
                      aria-label={capabilities?.image ? 'Drag over the image to select an edit region' : 'Image preview'}
                      onPointerDown={onPointerDown}
                      onPointerMove={onPointerMove}
                      onPointerUp={onPointerUp}
                      onPointerCancel={() => { setDragStart(null); setDragRegion(null) }}
                    >
                      <img src={imageUrl} alt={`Original attachment: ${file.name}`} draggable={false} />
                      {displayedRegion && <span className="gc-image-region-mask" style={{ left: `${displayedRegion.left}%`, top: `${displayedRegion.top}%`, width: `${displayedRegion.width}%`, height: `${displayedRegion.height}%` }} aria-hidden="true" />}
                    </div>
                  ) : (
                    <p className="gc-media-hint">The image preview is unavailable. The original can still be downloaded.</p>
                  )}
                  {capabilities?.image ? (
                    <>
                      <p className="gc-media-hint">Drag a region, or set the normalized rectangle below. Edits create a separate image and preserve the original.</p>
                      <div className="gc-region-fields">
                        {(['left', 'top', 'width', 'height'] as const).map((part) => (
                          <label key={part}>
                            <span>{part[0].toUpperCase() + part.slice(1)} %</span>
                            <input
                              type="number"
                              min={part === 'width' || part === 'height' ? 1 : 0}
                              max={part === 'left' || part === 'top' ? 99 : 100}
                              value={region?.[part] ?? ''}
                              placeholder={part === 'width' || part === 'height' ? '30' : '20'}
                              aria-label={`Region ${part} percent`}
                              disabled={disabled || busy}
                              onChange={(event) => updateRegion(part, Number(event.target.value))}
                            />
                          </label>
                        ))}
                      </div>
                      <ImageEditControl
                        disabled={disabled || busy || !imageUrl || !region}
                        onGenerate={async (prompt) => {
                          if (!region || !imageUrl || capabilities?.image !== true) return
                          const ownerKey = keyRef.current
                          const controller = new AbortController()
                          controllerRef.current = controller
                          beginAttachmentAction()
                          setStatus('Editing the selected region locally…')
                          try {
                            const generated = await transport.request<GeneralFile>(`/threads/${encodeURIComponent(threadId)}/image`, {
                              method: 'POST',
                              body: JSON.stringify({ prompt, source_id: file.id, region: normalizedRegion(region) }),
                              headers: { 'Content-Type': 'application/json' },
                              cache: 'no-store',
                              signal: controller.signal,
                            })
                            if (!activeRef.current || keyRef.current !== ownerKey || controller.signal.aborted) return
                            onFile(threadId, generated)
                            setStatus('Edited image added as a new attachment. The original is unchanged.')
                          } catch (error) {
                            if (!isAbortError(error) && activeRef.current && keyRef.current === ownerKey) {
                              setStatus(messageFor(error, 'The selected region could not be edited.'))
                              onError(error)
                            }
                          } finally {
                            if (controllerRef.current === controller) controllerRef.current = null
                            if (activeRef.current && keyRef.current === ownerKey) setBusy(false)
                          }
                        }}
                      />
                    </>
                  ) : (
                    <p className="gc-media-hint">{capabilities ? 'Local image editing is unavailable. You can inspect and download this image.' : 'Checking local image tools…'}</p>
                  )}
                </section>
              )}

              <section className="gc-attachment-section">
                <h3>Extracted text</h3>
                {inspection.text ? <pre className="gc-attachment-text">{inspection.text}</pre> : <p className="gc-media-hint">No extracted text is available for this attachment.</p>}
              </section>

              {sheetFile && (
                <section className="gc-attachment-section">
                  <h3>Deterministic calculation</h3>
                  {supported ? (
                    <>
                      {format === 'xlsx' && <label className="gc-attachment-field">Visible sheet<input value={sheet} maxLength={128} disabled={disabled || busy} onChange={(event) => setSheet(event.target.value)} placeholder="Sheet name" /></label>}
                      <div className="gc-calculation-fields">
                        <label className="gc-attachment-field">Cell range<input value={cells} maxLength={32} disabled={disabled || busy} onChange={(event) => setCells(event.target.value)} aria-label="Calculation cell range" /></label>
                        <label className="gc-attachment-field">Operation<select value={operation} disabled={disabled || busy} onChange={(event) => setOperation(event.target.value as CalculationResult['operation'])}>
                          <option value="sum">Sum</option><option value="mean">Mean</option><option value="min">Minimum</option><option value="max">Maximum</option><option value="count">Count numbers</option>
                        </select></label>
                        <button className="gc-media-action gc-media-primary" type="button" disabled={disabled || busy || !cells.trim() || (format === 'xlsx' && !sheet.trim()) || !inspection.has_original} onClick={() => void runCalculation()}>
                          {busy ? 'Calculating…' : 'Calculate'}
                        </button>
                      </div>
                      <p className="gc-media-hint">Formulas are not evaluated. Blanks, booleans, and nonnumeric cells are excluded.</p>
                      {calculation && (
                        <div className="gc-calculation-result">
                          <strong>{calculation.value}</strong>
                          <span>{calculation.operation} · {calculation.cells}{calculation.sheet ? ` · ${calculation.sheet}` : ''}</span>
                          <span>{calculation.numbers} numeric values; {calculation.omitted} omitted. {calculation.method}</span>
                          <button className="gc-media-action" type="button" disabled={disabled} onClick={transferCalculation}>Add result to composer</button>
                        </div>
                      )}
                    </>
                  ) : (
                    <p className="gc-media-hint">{capabilities ? `Local ${format.toUpperCase()} calculation is unavailable.` : 'Checking local spreadsheet tools…'}</p>
                  )}
                </section>
              )}

              <section className="gc-attachment-section gc-attachment-import">
                <h3>Import into project</h3>
                {onImport ? (
                  <>
                    <label className="gc-attachment-field">Project path<input value={projectPath} maxLength={240} disabled={disabled || busy} onChange={(event) => setProjectPath(event.target.value)} /></label>
                    <button className="gc-media-action" type="button" disabled={disabled || busy || !projectPath.trim()} onClick={() => void importToProject()}>
                      {busy ? 'Importing…' : 'Import attachment'}
                    </button>
                  </>
                ) : <p className="gc-media-hint">Open a project to import this attachment.</p>}
              </section>
            </>
          )}
          {status && <p className="gc-media-status" role="status">{status}</p>}
        </div>
        <footer className="gc-attachment-footer">
          <span>Attachment content is shown as text and safe media; embedded scripts are not run.</span>
          <div className="gc-attachment-footer-actions">
            {busy && controllerRef.current && <button className="gc-media-link" type="button" onClick={() => { controllerRef.current?.abort(); controllerRef.current = null; setBusy(false); setStatus('Task cancelled.') }}>Cancel task</button>}
            <button className="gc-media-action" type="button" onClick={handleClose}>Close</button>
          </div>
        </footer>
      </div>
    </div>
  )
}

function ImageEditControl({ disabled, onGenerate }: { disabled: boolean; onGenerate: (prompt: string) => Promise<void> }) {
  const [prompt, setPrompt] = useState('')
  return (
    <div className="gc-media-image-editor gc-attachment-edit-prompt">
      <label htmlFor="gc-attachment-edit-prompt">Change in selected region</label>
      <textarea id="gc-attachment-edit-prompt" value={prompt} maxLength={2000} rows={2} disabled={disabled} placeholder="Describe what should change inside the selection…" onChange={(event) => setPrompt(event.target.value)} />
      <div className="gc-media-image-actions">
        <span>{prompt.length}/2000</span>
        <button className="gc-media-action gc-media-primary" type="button" disabled={disabled || !prompt.trim()} onClick={() => void onGenerate(prompt.trim())}>Edit selected region</button>
      </div>
    </div>
  )
}
