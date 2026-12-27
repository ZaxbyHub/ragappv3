import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  ArrowDown,
  ArrowUp,
  Check,
  ChevronDown,
  FileText,
  Globe2,
  Menu,
  MessageSquarePlus,
  Paperclip,
  PanelLeftClose,
  Search,
  ShieldCheck,
  Sparkles,
  StopCircle,
  Trash2,
  X,
} from 'lucide-react'
import type {
  GeneralChatClient,
  GeneralConfig,
  GeneralFile,
  GeneralMessage,
  GeneralMode,
  GeneralSource,
  GeneralThread,
  GeneralThreadDetails,
  GeneralTurnEvent,
} from './types'
import { GeneralChatApiError } from './api'
import { clearGeneralChatToken } from './auth'
import './general.css'

interface ChatMessage extends GeneralMessage {
  key: string
  status?: 'streaming' | 'complete' | 'stopped' | 'error'
  warnings?: string[]
  failureMessage?: string
}

interface PendingPlan {
  threadId: string
  message: string
  model: string
  plan: string
}

interface GeneralChatProps {
  api: GeneralChatClient
  embedded?: boolean
  onReopen?: () => void
}

const STARTERS = [
  { title: 'Understand a new topic', prompt: 'Give me a clear introduction to a topic I’m curious about.' },
  { title: 'Compare a few options', prompt: 'Help me compare a few options and explain the tradeoffs.' },
  { title: 'Find the latest answer', prompt: 'Research the latest reliable information about ' },
]

function toChatMessages(messages: GeneralMessage[]): ChatMessage[] {
  return messages.map((message, index) => ({ ...message, key: `saved-${index}` }))
}

function validWebUrl(value: string): string | null {
  try {
    const url = new URL(value)
    return (url.protocol === 'https:' || url.protocol === 'http:') &&
      !url.username && !url.password && url.hostname !== window.location.hostname ? url.href : null
  } catch {
    return null
  }
}

function displayDate(unixSeconds: number): string {
  const date = new Date(unixSeconds * 1000)
  const now = new Date()
  if (date.toDateString() === now.toDateString()) {
    return date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  }
  return date.toLocaleDateString([], { month: 'short', day: 'numeric' })
}

function normalizeMode(value: string): GeneralMode {
  return value === 'off' || value === 'deep' ? value : 'auto'
}

function prefersLocal(config: GeneralConfig | null): boolean {
  if (!config?.web_available) return true
  if (!config.preference_key) return false
  try {
    return localStorage.getItem(`gc-web-off:${config.preference_key}`) === '1'
  } catch {
    // A denied storage read must never silently re-enable web research.
    return true
  }
}

function isAuthorizationFailure(error: unknown): error is GeneralChatApiError {
  if (!(error instanceof GeneralChatApiError)) return false
  return error.status === 401 || error.status === 403 ||
    (error.status === 404 && error.path === '/config') ||
    (error.status === 503 && error.code === 'authorization_unavailable')
}

function sourceTitle(source: GeneralSource): string {
  return source.title.trim() || 'Source'
}

function MessageSources({ sources }: { sources: GeneralSource[] }) {
  if (!sources.length) return null
  return (
    <details className="gc-sources">
      <summary>
        <span className="gc-source-count"><Globe2 size={14} /> Sources</span>
        <span className="gc-source-number">{sources.length}</span>
        <ChevronDown size={14} className="gc-details-chevron" />
      </summary>
      <div className="gc-source-list">
        {sources.map((source) => {
          const href = validWebUrl(source.url)
          return (
            <div className="gc-source-card" key={`${source.id}-${source.url}`}>
              <span className="gc-source-id">{source.id}</span>
              <div className="gc-source-copy">
                <div className="gc-source-name">{sourceTitle(source)}</div>
                {href ? (
                  <a href={href} target="_blank" rel="noreferrer noopener">
                    {new URL(href).hostname}
                    <ArrowDown size={12} aria-hidden="true" />
                  </a>
                ) : <span className="gc-source-unavailable">Link unavailable</span>}
              </div>
            </div>
          )
        })}
      </div>
    </details>
  )
}

function citationMarkdown(content: string, sources: GeneralSource[]): string {
  const links = new Map<number, string>()
  for (const source of sources) {
    const href = validWebUrl(source.url)
    if (href) links.set(source.id, href)
  }
  return content.replace(/\[(\d+)\](?!\()/g, (marker, rawId: string) => {
    const id = Number(rawId)
    const href = links.get(id)
    return href ? `[${marker.slice(1, -1)}](<${href}>)` : marker
  })
}

function ChatContent({ content, sources }: { content: string; sources: GeneralSource[] }) {
  const verifiedUrls = new Set(sources.map((source) => validWebUrl(source.url)).filter((url): url is string => Boolean(url)))
  return (
    <div className="gc-markdown">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children }) => {
            const safeHref = href ? validWebUrl(href) : null
            return safeHref && verifiedUrls.has(safeHref)
              ? <a href={safeHref} target="_blank" rel="noreferrer noopener">{children}</a>
              : <>{children}</>
          },
          img: ({ alt }) => <span className="gc-image-omitted">{alt ? `[Image omitted: ${alt}]` : '[Image omitted]'}</span>,
        }}
      >
        {citationMarkdown(content, sources)}
      </ReactMarkdown>
    </div>
  )
}

export function GeneralChat({ api, embedded = false, onReopen }: GeneralChatProps) {
  const [config, setConfig] = useState<GeneralConfig | null>(null)
  const [threads, setThreads] = useState<GeneralThread[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<GeneralThreadDetails | null>(null)
  const [model, setModel] = useState('')
  const [mode, setMode] = useState<GeneralMode>('auto')
  const [draft, setDraft] = useState('')
  const [search, setSearch] = useState('')
  const [loading, setLoading] = useState(true)
  const [loadingThread, setLoadingThread] = useState(false)
  const [planning, setPlanning] = useState(false)
  const [sending, setSending] = useState(false)
  const [uploading, setUploading] = useState(false)
  const [savingMode, setSavingMode] = useState(false)
  const [error, setError] = useState('')
  const [progress, setProgress] = useState('')
  const [responseComplete, setResponseComplete] = useState(false)
  const [pendingPlan, setPendingPlan] = useState<PendingPlan | null>(null)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [mobileViewport, setMobileViewport] = useState(false)
  const [sessionExpired, setSessionExpired] = useState(false)
  const [reconnecting, setReconnecting] = useState(false)
  const sessionExpiredRef = useRef(false)
  const streamController = useRef<AbortController | null>(null)
  const threadLoadSequence = useRef(0)
  const fileInput = useRef<HTMLInputElement | null>(null)
  const transcript = useRef<HTMLDivElement | null>(null)
  const sidebar = useRef<HTMLElement | null>(null)
  const sidebarCloseButton = useRef<HTMLButtonElement | null>(null)
  const mobileMenuButton = useRef<HTMLButtonElement | null>(null)
  const newChatButton = useRef<HTMLButtonElement | null>(null)
  const composer = useRef<HTMLTextAreaElement | null>(null)
  const stopButton = useRef<HTMLButtonElement | null>(null)
  const planPanel = useRef<HTMLElement | null>(null)
  const sessionExpiredHeading = useRef<HTMLHeadingElement | null>(null)
  const threadButtons = useRef(new Map<string, HTMLButtonElement>())
  const restoreComposerFocus = useRef(false)
  const shouldFollowTranscript = useRef(true)
  const sidebarInert = mobileViewport && !sidebarOpen
  const planFocusKey = pendingPlan ? `${pendingPlan.threadId}\u0000${pendingPlan.message}` : ''

  useLayoutEffect(() => {
    if (typeof window.matchMedia !== 'function') return
    const query = window.matchMedia('(max-width: 760px)')
    const update = () => setMobileViewport(query.matches)
    update()
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  }, [])

  useLayoutEffect(() => {
    if (sidebar.current) sidebar.current.inert = sidebarInert
  }, [sidebarInert])

  useLayoutEffect(() => {
    if (mobileViewport && sidebarOpen) sidebarCloseButton.current?.focus()
  }, [mobileViewport, sidebarOpen])

  useLayoutEffect(() => {
    if (sending) {
      stopButton.current?.focus()
      return
    }
    if (!restoreComposerFocus.current) return
    // React can reuse the focused Stop button as the disabled Send button.
    // Restore focus before paint, unless the user navigated elsewhere.
    const active = document.activeElement
    if (active === document.body || active?.classList.contains('gc-send-button')) {
      composer.current?.focus()
    }
    restoreComposerFocus.current = false
  }, [sending])

  useLayoutEffect(() => {
    if (planFocusKey) planPanel.current?.focus()
  }, [planFocusKey])

  useLayoutEffect(() => {
    if (sessionExpired) sessionExpiredHeading.current?.focus()
  }, [sessionExpired])

  const expireSession = useCallback(() => {
    sessionExpiredRef.current = true
    threadLoadSequence.current++
    if (!embedded) clearGeneralChatToken()
    streamController.current?.abort()
    streamController.current = null
    setSessionExpired(true)
    setReconnecting(false)
    setConfig(null)
    setThreads([])
    setSelectedId(null)
    setDetail(null)
    setDraft('')
    setSearch('')
    setPendingPlan(null)
    setError('')
    setProgress('')
    setResponseComplete(false)
    setSidebarOpen(false)
    setSending(false)
    setPlanning(false)
    setUploading(false)
  }, [embedded])

  const reportApiError = useCallback((apiError: unknown, fallback: string) => {
    if (isAuthorizationFailure(apiError)) {
      expireSession()
      return
    }
    setError(errorMessage(apiError, fallback))
  }, [expireSession])

  useEffect(() => {
    sessionExpiredRef.current = false
    return () => {
      sessionExpiredRef.current = true
      streamController.current?.abort()
    }
  }, [])

  useEffect(() => {
    const key = config?.preference_key ? `gc-web-off:${config.preference_key}` : null
    const changed = (event: StorageEvent) => {
      if (key && event.key === key && event.newValue === '1') {
        setMode('off')
        setPendingPlan(null)
      }
    }
    window.addEventListener('storage', changed)
    return () => window.removeEventListener('storage', changed)
  }, [config?.preference_key])

  useEffect(() => {
    const controller = new AbortController()
    const requestId = ++threadLoadSequence.current
    setLoading(true)
    Promise.all([api.getConfig(controller.signal), api.listThreads(controller.signal)])
      .then(async ([loadedConfig, loadedThreads]) => {
        if (controller.signal.aborted || sessionExpiredRef.current || threadLoadSequence.current !== requestId) return
        const sorted = [...loadedThreads].sort((a, b) => b.updated_at - a.updated_at)
        setConfig(loadedConfig)
        const preferOff = prefersLocal(loadedConfig)
        setModel((current) => current || loadedConfig.models[0] || '')
        setThreads(sorted)
        if (sorted[0]) {
          setDetail(null)
          setSelectedId(sorted[0].id)
          setMode(loadedConfig.web_available && !preferOff ? normalizeMode(sorted[0].mode) : 'off')
          setLoadingThread(true)
          try {
            const loadedDetail = await api.getThread(sorted[0].id, controller.signal)
            if (threadLoadSequence.current === requestId && !sessionExpiredRef.current) {
              setDetail({ ...loadedDetail, messages: toChatMessages(loadedDetail.messages) })
            }
          } finally {
            if (threadLoadSequence.current === requestId) setLoadingThread(false)
          }
        } else setMode(loadedConfig.web_available && !preferOff ? 'auto' : 'off')
      })
      .catch((loadError: unknown) => {
        if (!controller.signal.aborted) reportApiError(loadError, 'General Chat could not be loaded.')
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [api, reportApiError])

  useEffect(() => {
    if (sessionExpired) return
    let active = true
    let checking = false
    const checkSession = () => {
      if (!active || checking || sessionExpiredRef.current) return
      checking = true
      void api.getConfig().then((next) => {
        if (!active) return
        setReconnecting(false)
        setConfig(next)
      }).catch((error: unknown) => {
        if (!active) return
        if (isAuthorizationFailure(error)) expireSession()
        else setReconnecting(true)
      }).finally(() => {
        checking = false
      })
    }
    const checkVisibleSession = () => {
      if (document.visibilityState === 'visible') checkSession()
    }
    const check = window.setInterval(checkVisibleSession, 10_000)
    window.addEventListener('focus', checkSession)
    document.addEventListener('visibilitychange', checkVisibleSession)
    return () => {
      active = false
      window.clearInterval(check)
      window.removeEventListener('focus', checkSession)
      document.removeEventListener('visibilitychange', checkVisibleSession)
    }
  }, [api, expireSession, sessionExpired])

  const lastContent = detail?.messages[detail.messages.length - 1]?.content
  useLayoutEffect(() => {
    shouldFollowTranscript.current = true
  }, [selectedId])
  useLayoutEffect(() => {
    const node = transcript.current
    if (node && shouldFollowTranscript.current) node.scrollTop = node.scrollHeight
  }, [selectedId, detail?.messages.length, lastContent, progress])

  function trackTranscriptScroll() {
    const node = transcript.current
    if (node) shouldFollowTranscript.current = node.scrollHeight - node.scrollTop - node.clientHeight < 64
  }

  const filteredThreads = threads.filter((thread) => thread.title.toLowerCase().includes(search.trim().toLowerCase()))
  const messages = (detail?.id === selectedId ? detail.messages : []) as ChatMessage[]
  const currentThread = threads.find((thread) => thread.id === selectedId)

  function updateThreadList(thread: GeneralThread) {
    setThreads((previous) => [thread, ...previous.filter((item) => item.id !== thread.id)].sort((a, b) => b.updated_at - a.updated_at))
  }

  async function selectThread(thread: GeneralThread) {
    if (sending || planning || uploading) return
    const requestId = ++threadLoadSequence.current
    setSidebarOpen(false)
    setSelectedId(thread.id)
    setMode(prefersLocal(config) ? 'off' : normalizeMode(thread.mode))
    setPendingPlan(null)
    setDraft('')
    setDetail(null)
    setError('')
    setLoadingThread(true)
    try {
      const loaded = await api.getThread(thread.id)
      if (threadLoadSequence.current === requestId && !sessionExpiredRef.current) {
        setDetail({ ...loaded, messages: toChatMessages(loaded.messages) })
      }
    } catch (loadError: unknown) {
      if (threadLoadSequence.current === requestId) reportApiError(loadError, 'That conversation could not be opened.')
    } finally {
      if (threadLoadSequence.current === requestId) {
        setLoadingThread(false)
        if (mobileViewport) requestAnimationFrame(() => composer.current?.focus())
      }
    }
  }

  async function createConversation() {
    if (sending || planning || uploading) return
    const requestId = ++threadLoadSequence.current
    setError('')
    setSelectedId(null)
    setDetail(null)
    setDraft('')
    setPendingPlan(null)
    setLoadingThread(true)
    try {
      const thread = await api.createThread()
      if (sessionExpiredRef.current) return
      updateThreadList(thread)
      if (threadLoadSequence.current !== requestId) return
      setSelectedId(thread.id)
      setMode(prefersLocal(config) ? 'off' : normalizeMode(thread.mode))
      setDetail({ ...thread, messages: [], files: [] })
      setPendingPlan(null)
      setDraft('')
      setSidebarOpen(false)
      requestAnimationFrame(() => composer.current?.focus())
    } catch (createError: unknown) {
      reportApiError(createError, 'A new conversation could not be created.')
    } finally {
      if (threadLoadSequence.current === requestId) setLoadingThread(false)
    }
  }

  async function ensureThread(): Promise<string | null> {
    if (selectedId) return selectedId
    const requestId = ++threadLoadSequence.current
    const requestedMode = mode
    try {
      const thread = await api.createThread()
      if (threadLoadSequence.current !== requestId || sessionExpiredRef.current) return null
      const created = { ...thread, mode: requestedMode }
      updateThreadList(created)
      setSelectedId(thread.id)
      setMode(requestedMode)
      setDetail({ ...created, messages: [], files: [] })
      return thread.id
    } catch (createError: unknown) {
      reportApiError(createError, 'A conversation could not be created.')
      return null
    }
  }

  async function removeThread(thread: GeneralThread) {
    if (sending || planning || uploading) return
    if (!window.confirm(`Delete “${thread.title || 'New conversation'}”? This can’t be undone.`)) return
    setError('')
    try {
      await api.deleteThread(thread.id)
      if (sessionExpiredRef.current) return
      const deletedIndex = threads.findIndex((item) => item.id === thread.id)
      const next = threads.filter((item) => item.id !== thread.id)
      const nextByRecent = [...next].sort((a, b) => b.updated_at - a.updated_at)
      const nextFocusThread = selectedId === thread.id
        ? nextByRecent[0]
        : next[Math.min(deletedIndex, next.length - 1)] ?? next[deletedIndex - 1]
      setThreads(next)
      if (selectedId === thread.id) {
        const nextThread = nextByRecent[0]
        setSelectedId(nextThread?.id ?? null)
        setDetail(null)
        if (nextThread) await selectThread(nextThread)
      }
      requestAnimationFrame(() => {
        if (sessionExpiredRef.current) return
        const target = (nextFocusThread && threadButtons.current.get(nextFocusThread.id)) || newChatButton.current
        target?.focus()
      })
    } catch (deleteError: unknown) {
      reportApiError(deleteError, 'The conversation could not be deleted.')
    }
  }

  async function addFiles(files: FileList | null) {
    if (!files?.length) return
    const id = await ensureThread()
    if (!id) return
    setUploading(true)
    setError('')
    try {
      for (const file of Array.from(files)) {
        const uploaded = await api.uploadFile(id, file)
        if (sessionExpiredRef.current) return
        setDetail((previous) => previous?.id === id ? { ...previous, files: [...previous.files, uploaded] } : previous)
      }
    } catch (uploadError: unknown) {
      reportApiError(uploadError, 'The file could not be attached.')
    } finally {
      setUploading(false)
      if (fileInput.current) fileInput.current.value = ''
    }
  }

  async function removeFile(file: GeneralFile) {
    if (!selectedId) return
    try {
      await api.deleteFile(selectedId, file.id)
      if (sessionExpiredRef.current) return
      setDetail((previous) => previous?.id === selectedId
        ? { ...previous, files: previous.files.filter((item) => item.id !== file.id) }
        : previous)
    } catch (deleteError: unknown) {
      reportApiError(deleteError, 'The attachment could not be removed.')
    }
  }

  async function submitMessage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const message = draft.trim()
    if (!message || sending || planning || uploading || savingMode) return
    if (!config?.web_available && mode !== 'off') {
      setError('Web research is unavailable right now. Choose Web off or try again later.')
      return
    }
    if (prefersLocal(config) && mode !== 'off') {
      setMode('off')
      setPendingPlan(null)
      setError('Web research was turned off. Send again to continue without search.')
      return
    }
    if (mode === 'deep' && !pendingPlan) {
      await createPlan(message)
      return
    }
    if (pendingPlan) return
    const id = await ensureThread()
    if (!id) return
    await runTurn(id, message, mode)
  }

  async function createPlan(message: string) {
    if (!config?.web_available) {
      setError('Deep Research is unavailable right now. Choose Web off or try again later.')
      return
    }
    const id = await ensureThread()
    if (!id) return
    setPlanning(true)
    setError('')
    setProgress('Building a research plan…')
    try {
      const result = await api.plan(id, message, model)
      if (sessionExpiredRef.current) return
      setPendingPlan({ threadId: id, message, model, plan: result.plan })
    } catch (planError: unknown) {
      reportApiError(planError, 'A research plan could not be created.')
    } finally {
      setPlanning(false)
      setProgress('')
    }
  }

  async function runTurn(id: string, message: string, turnMode: GeneralMode, plan?: string) {
    if (sessionExpiredRef.current || sending || planning || savingMode) return
    if (!config?.web_available && turnMode !== 'off') {
      setError('Web research is unavailable right now. Choose Web off or try again later.')
      return
    }
    if (turnMode !== 'off' && prefersLocal(config)) {
      setMode('off')
      setPendingPlan(null)
      return
    }
    setPendingPlan(null)
    setDraft('')
    const controller = new AbortController()
    streamController.current = controller
    restoreComposerFocus.current = true
    setResponseComplete(false)
    setSending(true)
    setError('')
    setProgress(turnMode === 'off' ? 'Thinking through your message…' : 'Getting things ready…')
    let receivedTurnEvent = false
    let streamReportedError = false
    const userMessage: ChatMessage = {
      key: `user-${Date.now()}`,
      role: 'user',
      content: message,
      sources: [],
      queries: [],
      status: 'complete',
    }
    const answer: ChatMessage = {
      key: `assistant-${Date.now()}`,
      role: 'assistant',
      content: '',
      sources: [],
      queries: [],
      warnings: [],
      status: 'streaming',
    }
    setDetail((previous) => previous?.id === id
      ? { ...previous, messages: [...(previous.messages as ChatMessage[]), userMessage, answer] }
      : { ...(threads.find((thread) => thread.id === id) ?? { id, title: 'New conversation', mode: turnMode, updated_at: Date.now() / 1000 }), messages: [userMessage, answer], files: [] })
    try {
      await api.turn(id, { message, model: pendingPlan?.model ?? model, mode: turnMode, ...(plan ? { plan } : {}) }, controller.signal, (event) => {
        if (sessionExpiredRef.current) return
        receivedTurnEvent = true
        if (event.type === 'error') {
          if (event.code === 'access_revoked' || event.code === 'authorization_unavailable') {
            expireSession()
            return
          }
          streamReportedError = true
        }
        handleTurnEvent(id, answer.key, event)
      })
      if (sessionExpiredRef.current) return
      setDetail((previous) => previous?.id === id
        ? updateAnswer(previous, answer.key, (current) => current.status === 'streaming' ? { ...current, status: 'complete' } : current)
        : previous)
      if (streamReportedError) {
        setDraft(draft || message)
        setPendingPlan(pendingPlan)
        return
      }
      setResponseComplete(true)
      try {
        const updatedThreads = await api.listThreads()
        if (!sessionExpiredRef.current) setThreads([...updatedThreads].sort((a, b) => b.updated_at - a.updated_at))
      } catch (refreshError: unknown) {
        if (isAuthorizationFailure(refreshError)) expireSession()
        // The completed answer remains available even if history refresh fails.
      }
    } catch (turnError: unknown) {
      if (sessionExpiredRef.current) return
      const stopped = errorName(turnError) === 'AbortError'
      if (isAuthorizationFailure(turnError)) {
        expireSession()
        return
      }
      // A monitor or relay can close an active stream before its terminal
      // event arrives. Check now instead of waiting for the visibility poll.
      if (!stopped && !controller.signal.aborted && (receivedTurnEvent ||
        !(turnError instanceof GeneralChatApiError) || turnError.status === 200)) {
        void api.getConfig().catch((error: unknown) => {
          if (!sessionExpiredRef.current && isAuthorizationFailure(error)) expireSession()
        })
      }
      const failureMessage = errorMessage(turnError, 'The response could not be completed.')
      if (!stopped && !receivedTurnEvent) {
        // A rejected request never started streaming. Roll back only this pair.
        setDetail((previous) => previous?.id === id
          ? { ...previous, messages: previous.messages.filter((item) => item !== userMessage && item !== answer) }
          : previous)
        setDraft(draft || message)
        setPendingPlan(pendingPlan)
        setError(failureMessage)
        return
      }
      if (!stopped) {
        setDraft(draft || message)
        setPendingPlan(pendingPlan)
      }
      setDetail((previous) => previous?.id === id
        ? updateAnswer(previous, answer.key, (current) => ({ ...current, status: stopped ? 'stopped' : 'error', ...(!stopped ? { failureMessage } : {}) }))
        : previous)
      if (!stopped) setError(failureMessage)
    } finally {
      if (streamController.current === controller) streamController.current = null
      setSending(false)
      setProgress('')
    }
  }

  function handleTurnEvent(id: string, key: string, event: GeneralTurnEvent) {
    if (event.type === 'progress') {
      setProgress(event.text)
      return
    }
    setDetail((previous) => previous?.id === id ? updateAnswer(previous, key, (current) => {
      if (event.type === 'delta') return { ...current, content: current.content + event.text }
      if (event.type === 'query') return { ...current, queries: current.queries.includes(event.text) ? current.queries : [...current.queries, event.text] }
      if (event.type === 'source') {
        const source = { id: event.id, title: event.title, url: event.url }
        return { ...current, sources: current.sources.some((item) => item.id === source.id) ? current.sources : [...current.sources, source] }
      }
      if (event.type === 'warning') return { ...current, warnings: [...(current.warnings ?? []), event.text] }
      if (event.type === 'error') return { ...current, status: 'error', failureMessage: event.text || 'The response could not be completed.' }
      if (event.type === 'done') return { ...current, status: current.status === 'error' ? 'error' : 'complete' }
      return current
    }) : previous)
  }

  function stopTurn() {
    restoreComposerFocus.current = true
    streamController.current?.abort()
  }

  function closeSidebar() {
    setSidebarOpen(false)
    if (mobileViewport) requestAnimationFrame(() => mobileMenuButton.current?.focus())
  }

  const files = detail?.id === selectedId ? detail.files : []
  const Main = embedded ? 'section' : 'main'

  if (sessionExpired) {
    return (
      <Main className="gc-auth-expired">
        <div className="gc-brand-mark" aria-hidden="true"><Sparkles size={20} /></div>
        <h1 ref={sessionExpiredHeading} tabIndex={-1}>Your General Chat session ended</h1>
        <p>Your conversation data was cleared from this page.{!onReopen && ' Return to your workspace and open General Chat again.'}</p>
        {onReopen && <button type="button" className="gc-new-chat" onClick={onReopen}>Reopen General Chat</button>}
      </Main>
    )
  }

  return (
    <div className={`gc-app${embedded ? ' gc-embedded' : ''}${sidebarOpen ? ' gc-sidebar-open' : ''}`}>
      <aside ref={sidebar} className="gc-sidebar" aria-label="General Chat navigation" aria-hidden={sidebarInert}>
        <div className="gc-brand-row">
          <div className="gc-brand-mark" aria-hidden="true"><Sparkles size={18} strokeWidth={2.1} /></div>
          <span className="gc-brand-name">Meridian</span>
          <span className="gc-brand-product">GENERAL</span>
          <button ref={sidebarCloseButton} className="gc-icon-button gc-sidebar-collapse" type="button" onClick={closeSidebar} aria-label="Close conversation list">
            <PanelLeftClose size={17} />
          </button>
        </div>

        <button ref={newChatButton} className="gc-new-chat" type="button" onClick={() => void createConversation()} disabled={!config || loading || loadingThread || sending || planning || uploading}>
          <MessageSquarePlus size={17} />
          <span>New conversation</span>
        </button>

        <label className="gc-search-field">
          <Search size={16} aria-hidden="true" />
          <span className="gc-visually-hidden">Search conversations</span>
          <input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search conversations" />
          {search && <button type="button" aria-label="Clear search" onClick={() => setSearch('')}><X size={14} /></button>}
        </label>

        <div className="gc-history-heading">YOUR HISTORY <span>{filteredThreads.length.toString().padStart(2, '0')}</span></div>
        <nav className="gc-thread-list" aria-label="Your conversations">
          {loading && <div className="gc-history-loading">Loading conversations…</div>}
          {!loading && filteredThreads.length === 0 && (
            <div className="gc-history-empty">{search ? 'No matching conversations' : 'Your conversations will appear here'}</div>
          )}
          {filteredThreads.map((thread) => (
            <div className={`gc-thread-row${thread.id === selectedId ? ' is-active' : ''}`} key={thread.id}>
              <button
                ref={(node) => {
                  if (node) threadButtons.current.set(thread.id, node)
                  else threadButtons.current.delete(thread.id)
                }}
                type="button"
                className="gc-thread-select"
                onClick={() => void selectThread(thread)}
                disabled={sending || planning || uploading}
                aria-current={thread.id === selectedId ? 'page' : undefined}
              >
                <span className="gc-thread-icon"><MessageSquarePlus size={15} /></span>
                <span className="gc-thread-text"><span>{thread.title || 'New conversation'}</span><small>{displayDate(thread.updated_at)}</small></span>
              </button>
              <button className="gc-thread-delete" type="button" onClick={() => void removeThread(thread)} disabled={sending || planning || uploading} aria-label={`Delete ${thread.title || 'conversation'}`}>
                <Trash2 size={14} />
              </button>
            </div>
          ))}
        </nav>

        <div className="gc-sidebar-bottom">
          <div className="gc-privacy-card">
            <div className="gc-privacy-icon"><ShieldCheck size={16} /></div>
            <div><strong>Separate by design</strong><span>No vaults or memory, ever.</span></div>
            <Check className="gc-privacy-check" size={14} />
          </div>
          <div className="gc-sidebar-footer"><span className="gc-status-dot" /> Private workspace <span className="gc-footer-separator">·</span> v1.0</div>
        </div>
      </aside>

      <Main className="gc-main">
        <header className="gc-topbar">
          <div className="gc-topbar-left">
            <button ref={mobileMenuButton} className="gc-icon-button gc-mobile-menu" type="button" onClick={() => setSidebarOpen((open) => !open)} aria-label="Open conversation list" aria-expanded={sidebarOpen}>
              <Menu size={19} />
            </button>
            <div className="gc-title-block">
              <div className="gc-eyebrow"><span className="gc-eyebrow-dot" /> GENERAL CHAT</div>
              <div className="gc-title-line"><h1>{currentThread?.title || 'A space to think out loud'}</h1><span className="gc-private-pill"><ShieldCheck size={13} /> No vaults or memory</span></div>
            </div>
          </div>
          <div className="gc-topbar-right">
            <span className="gc-local-model"><ShieldCheck size={13} /> {embedded ? 'Meridian model' : 'Local model'}</span>
            <div className="gc-model-select-wrap">
              <span className="gc-model-caption">MODEL</span>
              <select aria-label="Model" value={model} onChange={(event) => setModel(event.target.value)} disabled={!config?.models.length || sending || planning}>
                {!config?.models.length && <option value="">Loading models</option>}
                {config?.models.map((name) => <option value={name} key={name}>{name}</option>)}
              </select>
              <ChevronDown size={14} aria-hidden="true" />
            </div>
            <span className="gc-topbar-divider" />
            <div className={`gc-web-indicator${mode === 'off' || !config?.web_available ? ' is-off' : ''}`} title={mode === 'off' ? 'Web research is off for this conversation' : 'Web research is available'}>
              <span className="gc-status-dot" />
              {mode === 'off' || !config?.web_available ? 'Web off' : 'Web on'}
            </div>
          </div>
        </header>

        <div className="gc-content-shell">
          {reconnecting && <div className="gc-reconnect-status" role="status" aria-live="polite">Connection interrupted. Reconnecting…</div>}
          {error && <div className="gc-error-banner" role="alert"><span>{error}</span><button type="button" onClick={() => setError('')} aria-label="Dismiss error"><X size={16} /></button></div>}
          <section className={`gc-transcript${messages.length === 0 ? ' is-empty' : ''}`} ref={transcript} onScroll={trackTranscriptScroll} aria-label="Conversation">
            {loadingThread ? (
              <div className="gc-loading-state"><span className="gc-loader" /> Opening conversation…</div>
            ) : messages.length === 0 ? (
              <div className="gc-welcome">
                <div className="gc-welcome-orbit"><div className="gc-welcome-core"><Sparkles size={28} /></div><span className="gc-orbit-dot gc-orbit-dot-one" /><span className="gc-orbit-dot gc-orbit-dot-two" /><span className="gc-orbit-dot gc-orbit-dot-three" /></div>
                <span className="gc-welcome-kicker">YOUR OPEN WORKSPACE</span>
                <h2>What would you like<br className="gc-desktop-break" /> to explore?</h2>
                <p>Bring a question, a file, or a half-formed idea. We’ll work it through together.</p>
                <div className="gc-starter-grid">
                  {STARTERS.map((starter, index) => (
                    <button key={starter.title} className="gc-starter-card" type="button" onClick={() => {
                      setDraft(starter.prompt)
                      setPendingPlan(null)
                    }}>
                      <span className={`gc-starter-icon starter-${index}`} aria-hidden="true">{index === 0 ? <Sparkles size={17} /> : index === 1 ? <ArrowDown size={17} /> : <Globe2 size={17} />}</span>
                      <span>{starter.title}</span>
                      <ArrowUp className="gc-starter-arrow" size={14} />
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <div className="gc-message-list">
                {messages.map((message) => message.role === 'user' ? (
                  <article className="gc-user-message" key={message.key}>
                    <div className="gc-user-bubble">{message.content}</div>
                  </article>
                ) : (
                  <article className="gc-assistant-message" key={message.key}>
                    <div className="gc-assistant-mark"><Sparkles size={16} /></div>
                    <div className="gc-assistant-body">
                      {message.content ? <ChatContent content={message.content} sources={message.sources} /> : message.status === 'streaming' ? (
                        <div className="gc-thinking"><span /><span /><span /> <span className="gc-thinking-label">Thinking</span></div>
                      ) : null}
                      {message.status === 'streaming' && progress && <div className="gc-progress-line" role="status" aria-live="polite"><span className="gc-progress-pulse" />{progress}</div>}
                      {message.status === 'stopped' && <div className="gc-stopped-note" role="status" aria-live="polite">Response stopped.</div>}
                      {message.status === 'error' && <div className="gc-stopped-note" role="status" aria-live="polite">{message.failureMessage || 'The response ended early. You can try again.'}</div>}
                      {message.warnings?.map((warning, index) => <div className="gc-warning-note" key={`${warning}-${index}`}>{warning}</div>)}
                      {message.queries.length > 0 && <details className="gc-research-activity">
                        <summary><span className="gc-activity-pulse" /> Research activity <span className="gc-activity-count">{message.queries.length} {message.queries.length === 1 ? 'query' : 'queries'}</span><ChevronDown size={14} className="gc-details-chevron" /></summary>
                        <div className="gc-query-list">{message.queries.map((query, index) => <div className="gc-query-row" key={`${query}-${index}`}><Search size={13} /><span>{query}</span></div>)}</div>
                      </details>}
                      <MessageSources sources={message.sources} />
                    </div>
                  </article>
                ))}
              </div>
            )}
          </section>

          <div className="gc-visually-hidden" role="status" aria-live="polite">{responseComplete ? 'Response complete.' : ''}</div>
          <div className="gc-composer-zone">
            {pendingPlan && (
              <section ref={planPanel} className="gc-plan-panel" aria-label="Research plan" tabIndex={-1}>
                <div className="gc-plan-heading"><div className="gc-plan-icon"><Search size={16} /></div><div><strong>Review the research plan</strong><span>Edit the scope before the search begins.</span></div><button className="gc-icon-button" type="button" aria-label="Discard plan" onClick={() => setPendingPlan(null)}><X size={17} /></button></div>
                <textarea aria-label="Edit research plan" value={pendingPlan.plan} onChange={(event) => setPendingPlan({ ...pendingPlan, plan: event.target.value })} rows={4} />
                <div className="gc-plan-actions"><span>Only focused search queries leave this workspace.</span><button type="button" className="gc-plan-start" disabled={!config?.web_available} onClick={() => {
                  void runTurn(pendingPlan.threadId, pendingPlan.message, 'deep', pendingPlan.plan)
                }}><Search size={15} /> Start research</button></div>
              </section>
            )}

            {files.length > 0 && <div className="gc-file-tray" aria-label="Attachments">
              {files.map((file) => <div className="gc-file-chip" key={file.id}><FileText size={14} /><span title={file.name}>{file.name}</span><button type="button" aria-label={`Remove ${file.name}`} onClick={() => void removeFile(file)} disabled={sending || uploading}><X size={13} /></button></div>)}
            </div>}

            <form className={`gc-composer${sending ? ' is-sending' : ''}`} onSubmit={(event) => void submitMessage(event)}>
              <textarea
                ref={composer}
                className="gc-composer-textarea"
                aria-label="Message General Chat"
                placeholder={pendingPlan ? 'Ready to start the research…' : 'Ask anything, or attach a file to start…'}
                value={draft}
                onChange={(event) => {
                  setDraft(event.target.value)
                  setPendingPlan(null)
                }}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                    event.preventDefault()
                    event.currentTarget.form?.requestSubmit()
                  }
                }}
                rows={2}
                disabled={loading || loadingThread || planning || sending || !config}
              />
              <div className="gc-composer-toolbar">
                <div className="gc-composer-tools">
                  <input ref={fileInput} className="gc-visually-hidden" type="file" multiple aria-label="Choose files to attach" onChange={(event) => void addFiles(event.target.files)} />
                  <button className="gc-tool-button" type="button" onClick={() => fileInput.current?.click()} disabled={uploading || sending || planning || !config} aria-label="Attach files">
                    {uploading ? <span className="gc-mini-loader" /> : <Paperclip size={16} />}<span>{uploading ? 'Adding…' : 'Attach files'}</span>
                  </button>
                  <span className="gc-tool-divider" />
                  <label className="gc-mode-control"><Globe2 size={15} aria-hidden="true" /><span className="gc-visually-hidden">Web research mode</span>
                    <select aria-label="Web research mode" value={mode} onChange={(event) => {
                      const next = event.target.value as GeneralMode
                      setMode(next)
                      if (config?.preference_key) {
                        try {
                          localStorage.setItem(`gc-web-off:${config.preference_key}`, next === 'off' ? '1' : '0')
                        } catch {
                          setMode('off')
                          setPendingPlan(null)
                          setError('Browser storage is unavailable. Web research remains off.')
                          if (next !== 'off') return
                        }
                      }
                      if (selectedId && api.setMode) {
                        setSavingMode(true)
                        void api.setMode(selectedId, next).then(() => {
                          setThreads((items) => items.map((item) => item.id === selectedId ? { ...item, mode: next } : item))
                        }).catch((error: unknown) => reportApiError(error, 'Could not save research mode.')).finally(() => setSavingMode(false))
                      }
                      setPendingPlan(null)
                    }} disabled={!config || loading || loadingThread || sending || planning || savingMode}>
                      <option value="auto" disabled={!config?.web_available}>Web research on</option>
                      <option value="off">Web off</option>
                      <option value="deep" disabled={!config?.web_available}>Deep research</option>
                    </select><ChevronDown size={13} aria-hidden="true" />
                  </label>
                </div>
                {sending ? <button ref={stopButton} className="gc-send-button gc-stop-button" type="button" onClick={stopTurn} aria-label="Stop response"><StopCircle size={17} /><span>Stop</span></button> : (
                  <button className="gc-send-button" type="submit" disabled={!!pendingPlan || !draft.trim() || loading || planning || uploading || savingMode || !config || !model} aria-label="Send message">
                    {planning ? <span className="gc-mini-loader" /> : <ArrowUp size={17} />}
                  </button>
                )}
              </div>
            </form>
            <div className="gc-composer-footnote">
              <span>{config?.web_available && mode !== 'off' ? 'Web searches may include details from messages and files.' : embedded ? 'The model receives messages and file excerpts even with Web off.' : 'Your attachments stay in this conversation.'}</span>
              <span className="gc-footnote-dot">·</span><span>General Chat has no access to vaults or memory.</span>
            </div>
            {config && !config.web_available && <div className="gc-web-unavailable"><Globe2 size={14} /> Web research is currently unavailable.</div>}
          </div>
        </div>
      </Main>
      {sidebarOpen && <button className="gc-sidebar-backdrop" type="button" aria-label="Close conversation list" onClick={closeSidebar} />}
    </div>
  )
}

function updateAnswer(detail: GeneralThreadDetails, key: string, update: (message: ChatMessage) => ChatMessage): GeneralThreadDetails {
  return { ...detail, messages: (detail.messages as ChatMessage[]).map((message) => message.key === key ? update(message) : message) }
}

function errorName(error: unknown): string {
  return error && typeof error === 'object' && 'name' in error && typeof error.name === 'string' ? error.name : ''
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback
}
