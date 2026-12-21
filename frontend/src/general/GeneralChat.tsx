import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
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
}

interface PendingPlan {
  threadId: string
  message: string
  model: string
  plan: string
}

interface GeneralChatProps {
  api: GeneralChatClient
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
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : null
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

export function GeneralChat({ api }: GeneralChatProps) {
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
  const [error, setError] = useState('')
  const [progress, setProgress] = useState('')
  const [pendingPlan, setPendingPlan] = useState<PendingPlan | null>(null)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [sessionExpired, setSessionExpired] = useState(false)
  const sessionExpiredRef = useRef(false)
  const streamController = useRef<AbortController | null>(null)
  const threadLoadSequence = useRef(0)
  const fileInput = useRef<HTMLInputElement | null>(null)
  const transcript = useRef<HTMLDivElement | null>(null)

  const expireSession = useCallback(() => {
    sessionExpiredRef.current = true
    clearGeneralChatToken()
    streamController.current?.abort()
    streamController.current = null
    setSessionExpired(true)
    setConfig(null)
    setThreads([])
    setSelectedId(null)
    setDetail(null)
    setDraft('')
    setSearch('')
    setPendingPlan(null)
    setError('')
  }, [])

  const reportApiError = useCallback((apiError: unknown, fallback: string) => {
    if (apiError instanceof GeneralChatApiError && apiError.status === 401) {
      expireSession()
      return
    }
    setError(errorMessage(apiError, fallback))
  }, [expireSession])

  useEffect(() => {
    const controller = new AbortController()
    const requestId = ++threadLoadSequence.current
    setLoading(true)
    Promise.all([api.getConfig(controller.signal), api.listThreads(controller.signal)])
      .then(async ([loadedConfig, loadedThreads]) => {
        if (sessionExpiredRef.current) return
        const sorted = [...loadedThreads].sort((a, b) => b.updated_at - a.updated_at)
        setConfig(loadedConfig)
        setModel((current) => current || loadedConfig.models[0] || '')
        setThreads(sorted)
        if (sorted[0]) {
          setDetail(null)
          setSelectedId(sorted[0].id)
          setMode(loadedConfig.web_available ? normalizeMode(sorted[0].mode) : 'off')
          setLoadingThread(true)
          try {
            const loadedDetail = await api.getThread(sorted[0].id, controller.signal)
            if (threadLoadSequence.current === requestId && !sessionExpiredRef.current) {
              setDetail({ ...loadedDetail, messages: toChatMessages(loadedDetail.messages) })
            }
          } finally {
            if (threadLoadSequence.current === requestId) setLoadingThread(false)
          }
        } else setMode(loadedConfig.web_available ? 'auto' : 'off')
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
    const check = window.setInterval(() => {
      void api.getConfig().catch((checkError: unknown) => {
        if (checkError instanceof GeneralChatApiError && checkError.status === 401) expireSession()
      })
    }, 60_000)
    return () => window.clearInterval(check)
  }, [api, expireSession, sessionExpired])

  const lastContent = detail?.messages[detail.messages.length - 1]?.content
  useEffect(() => {
    const node = transcript.current
    if (node) node.scrollTop = node.scrollHeight
  }, [detail?.messages.length, lastContent, progress])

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
    setMode(config?.web_available ? normalizeMode(thread.mode) : 'off')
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
      if (threadLoadSequence.current === requestId) setLoadingThread(false)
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
      setMode(config?.web_available ? normalizeMode(thread.mode) : 'off')
      setDetail({ ...thread, messages: [], files: [] })
      setPendingPlan(null)
      setDraft('')
      setSidebarOpen(false)
      requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('.gc-composer-textarea')?.focus())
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
      const next = threads.filter((item) => item.id !== thread.id)
      setThreads(next)
      if (selectedId === thread.id) {
        const nextThread = [...next].sort((a, b) => b.updated_at - a.updated_at)[0]
        setSelectedId(nextThread?.id ?? null)
        setDetail(null)
        if (nextThread) await selectThread(nextThread)
      }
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
    if (!message || sending || planning || uploading) return
    if (mode === 'deep' && !pendingPlan) {
      await createPlan(message)
      return
    }
    if (mode === 'deep' && pendingPlan) {
      await runTurn(pendingPlan.threadId, pendingPlan.message, 'deep', pendingPlan.plan)
      setPendingPlan(null)
      setDraft('')
      return
    }
    const id = await ensureThread()
    if (!id) return
    await runTurn(id, message, mode)
    setDraft('')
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
      setDraft('')
    } catch (planError: unknown) {
      reportApiError(planError, 'A research plan could not be created.')
    } finally {
      setPlanning(false)
      setProgress('')
    }
  }

  async function runTurn(id: string, message: string, turnMode: GeneralMode, plan?: string) {
    const controller = new AbortController()
    streamController.current = controller
    setSending(true)
    setError('')
    setProgress(turnMode === 'off' ? 'Thinking through your message…' : 'Getting things ready…')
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
        handleTurnEvent(id, answer.key, event)
      })
      if (sessionExpiredRef.current) return
      setDetail((previous) => previous?.id === id
        ? updateAnswer(previous, answer.key, (current) => current.status === 'streaming' ? { ...current, status: 'complete' } : current)
        : previous)
      try {
        const updatedThreads = await api.listThreads()
        if (!sessionExpiredRef.current) setThreads([...updatedThreads].sort((a, b) => b.updated_at - a.updated_at))
      } catch (refreshError: unknown) {
        if (refreshError instanceof GeneralChatApiError && refreshError.status === 401) expireSession()
        // The completed answer remains available even if history refresh fails.
      }
    } catch (turnError: unknown) {
      const stopped = errorName(turnError) === 'AbortError'
      if (turnError instanceof GeneralChatApiError && turnError.status === 401) {
        expireSession()
        return
      }
      setDetail((previous) => previous?.id === id
        ? updateAnswer(previous, answer.key, (current) => ({ ...current, status: stopped ? 'stopped' : 'error' }))
        : previous)
      if (!stopped) setError(errorMessage(turnError, 'The response could not be completed.'))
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
      if (event.type === 'error') return { ...current, content: current.content || event.text, status: 'error' }
      if (event.type === 'done') return { ...current, status: current.status === 'error' ? 'error' : 'complete' }
      return current
    }) : previous)
  }

  function stopTurn() {
    streamController.current?.abort()
  }

  const files = detail?.id === selectedId ? detail.files : []

  if (sessionExpired) {
    return (
      <main className="gc-auth-expired">
        <div className="gc-brand-mark" aria-hidden="true"><Sparkles size={20} /></div>
        <h1>Your General Chat session ended</h1>
        <p>Your conversation data was cleared from this page. Return to your workspace and open General Chat again.</p>
      </main>
    )
  }

  return (
    <div className={`gc-app${sidebarOpen ? ' gc-sidebar-open' : ''}`}>
      <aside className="gc-sidebar" aria-label="General Chat navigation">
        <div className="gc-brand-row">
          <div className="gc-brand-mark" aria-hidden="true"><Sparkles size={18} strokeWidth={2.1} /></div>
          <span className="gc-brand-name">Meridian</span>
          <span className="gc-brand-product">GENERAL</span>
          <button className="gc-icon-button gc-sidebar-collapse" type="button" onClick={() => setSidebarOpen(false)} aria-label="Close conversation list">
            <PanelLeftClose size={17} />
          </button>
        </div>

        <button className="gc-new-chat" type="button" onClick={() => void createConversation()} disabled={sending || planning}>
          <MessageSquarePlus size={17} />
          <span>New conversation</span>
          <span className="gc-new-shortcut">⌘ K</span>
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
              <button type="button" className="gc-thread-select" onClick={() => void selectThread(thread)} disabled={sending || planning || uploading} aria-current={thread.id === selectedId ? 'page' : undefined}>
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

      <main className="gc-main">
        <header className="gc-topbar">
          <div className="gc-topbar-left">
            <button className="gc-icon-button gc-mobile-menu" type="button" onClick={() => setSidebarOpen((open) => !open)} aria-label="Open conversation list" aria-expanded={sidebarOpen}>
              <Menu size={19} />
            </button>
            <div className="gc-title-block">
              <div className="gc-eyebrow"><span className="gc-eyebrow-dot" /> GENERAL CHAT</div>
              <div className="gc-title-line"><h1>{currentThread?.title || 'A space to think out loud'}</h1><span className="gc-private-pill"><ShieldCheck size={13} /> No vaults or memory</span></div>
            </div>
          </div>
          <div className="gc-topbar-right">
            <span className="gc-local-model"><ShieldCheck size={13} /> Local model</span>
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
          {error && <div className="gc-error-banner" role="alert"><span>{error}</span><button type="button" onClick={() => setError('')} aria-label="Dismiss error"><X size={16} /></button></div>}
          <section className={`gc-transcript${messages.length === 0 ? ' is-empty' : ''}`} ref={transcript} aria-label="Conversation" aria-live="polite">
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
                    <button key={starter.title} className="gc-starter-card" type="button" onClick={() => setDraft(starter.prompt)}>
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
                      {message.status === 'streaming' && progress && <div className="gc-progress-line"><span className="gc-progress-pulse" />{progress}</div>}
                      {message.status === 'stopped' && <div className="gc-stopped-note">Response stopped</div>}
                      {message.status === 'error' && !error && <div className="gc-stopped-note">The response ended early.</div>}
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

          <div className="gc-composer-zone">
            {pendingPlan && (
              <section className="gc-plan-panel" aria-label="Research plan">
                <div className="gc-plan-heading"><div className="gc-plan-icon"><Search size={16} /></div><div><strong>Review the research plan</strong><span>Edit the scope before the search begins.</span></div><button className="gc-icon-button" type="button" aria-label="Discard plan" onClick={() => setPendingPlan(null)}><X size={17} /></button></div>
                <textarea aria-label="Edit research plan" value={pendingPlan.plan} onChange={(event) => setPendingPlan({ ...pendingPlan, plan: event.target.value })} rows={4} />
                <div className="gc-plan-actions"><span>Only focused search queries leave this workspace.</span><button type="button" className="gc-plan-start" onClick={() => {
                  void runTurn(pendingPlan.threadId, pendingPlan.message, 'deep', pendingPlan.plan)
                  setPendingPlan(null)
                }}><Search size={15} /> Start research</button></div>
              </section>
            )}

            {files.length > 0 && <div className="gc-file-tray" aria-label="Attachments">
              {files.map((file) => <div className="gc-file-chip" key={file.id}><FileText size={14} /><span title={file.name}>{file.name}</span><button type="button" aria-label={`Remove ${file.name}`} onClick={() => void removeFile(file)} disabled={sending || uploading}><X size={13} /></button></div>)}
            </div>}

            <form className={`gc-composer${sending ? ' is-sending' : ''}`} onSubmit={(event) => void submitMessage(event)}>
              <textarea
                className="gc-composer-textarea"
                aria-label="Message General Chat"
                placeholder={pendingPlan ? 'Ready to start the research…' : 'Ask anything, or attach a file to start…'}
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && !event.shiftKey) {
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
                      setMode(event.target.value as GeneralMode)
                      setPendingPlan(null)
                    }} disabled={sending || planning}>
                      <option value="auto" disabled={!config?.web_available}>Web research on</option>
                      <option value="off">Web off</option>
                      <option value="deep" disabled={!config?.web_available}>Deep research</option>
                    </select><ChevronDown size={13} aria-hidden="true" />
                  </label>
                </div>
                {sending ? <button className="gc-send-button gc-stop-button" type="button" onClick={stopTurn} aria-label="Stop response"><StopCircle size={17} /><span>Stop</span></button> : (
                  <button className="gc-send-button" type="submit" disabled={!draft.trim() || loading || planning || uploading || !config || !model} aria-label="Send message">
                    {planning ? <span className="gc-mini-loader" /> : pendingPlan ? <Search size={17} /> : <ArrowUp size={17} />}
                  </button>
                )}
              </div>
            </form>
            <div className="gc-composer-footnote">
              <span>{config?.web_available && mode !== 'off' ? 'Web searches may include details from messages and files.' : 'Your attachments stay in this conversation.'}</span>
              <span className="gc-footnote-dot">·</span><span>General Chat has no access to vaults or memory.</span>
            </div>
            {config && !config.web_available && <div className="gc-web-unavailable"><Globe2 size={14} /> Web research is currently unavailable.</div>}
          </div>
        </div>
      </main>
      {sidebarOpen && <button className="gc-sidebar-backdrop" type="button" aria-label="Close conversation list" onClick={() => setSidebarOpen(false)} />}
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
