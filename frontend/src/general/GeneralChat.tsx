import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import {
  ArrowDown,
  ArrowUp,
  Blocks,
  Check,
  ChevronDown,
  FileText,
  GitBranch,
  Globe2,
  Menu,
  MessageSquarePlus,
  Paperclip,
  PanelLeftClose,
  Pin,
  PenLine,
  Search,
  ShieldCheck,
  Sparkles,
  StopCircle,
  Trash2,
  X,
} from 'lucide-react'
import type {
  ChatContext,
  GeneralChatClient,
  GeneralChatConfigView,
  GeneralConfig,
  GeneralFile,
  GeneralMessage,
  GeneralMode,
  GeneralPlanScreening,
  GeneralResearchStatus,
  GeneralSource,
  GeneralThread,
  GeneralThreadDetails,
  ChatTurn,
  GeneralTurnEvent,
} from './types'
import { GeneralChatApiError } from './api'
import { clearGeneralChatToken } from './auth'
import { ChatContent, validWebUrl } from './ChatContent'
import { Workspace, type WorkspaceHandle } from './Workspace'
import { post, type ProjectSnapshot, type SelectionContext } from './workspaceApi'
import { RunPanel } from './RunPanel'
import { AnswerTools, AttachmentViewer, MediaComposer, type MediaCapabilities } from './MediaTools'
import { ConversationActions } from './ConversationActions'
import './general.css'
import './chatTools.css'

interface ChatMessage extends GeneralMessage {
  key: string
  status?: 'streaming' | 'complete' | 'stopped' | 'error'
  warnings?: string[]
  failureMessage?: string
  researchStatus?: GeneralResearchStatus
  recoveryText?: string
  recoveryUsed?: boolean
  retry?: { threadId: string; input: ChatTurn; userKey: string }
}

interface PendingRetry {
  threadId: string
  input: ChatTurn
  promptId?: number
}

interface RunTurnOptions {
  input?: ChatTurn
  existingUser?: ChatMessage
  existingAnswer?: ChatMessage
  preserveDraft?: boolean
}

interface PendingPlan {
  threadId: string
  message: string
  model: string
  plan: string
  screening?: GeneralPlanScreening
  context?: ChatContext
}

interface GeneralChatProps {
  api: GeneralChatClient
  embedded?: boolean
  onReopen?: () => void
}

const STARTERS = [
  { title: 'Talk something through', prompt: 'I just want to talk through ' },
  { title: 'Create something', prompt: 'Help me create ' },
]
const RESEARCH_STARTER = { title: 'Check the latest', prompt: 'What’s the latest on ' }
const EXPLAIN_STARTER = { title: 'Explain an idea', prompt: 'Help me understand ' }
const NO_LOOKUP_FALLBACK = "I couldn't prepare a lookup, so no web request was sent."

function toChatMessages(messages: GeneralMessage[]): ChatMessage[] {
  return messages.map((message, index) => ({
    ...message,
    key: `saved-${index}`,
    warnings: message.warnings ?? [],
    researchStatus: message.research_status,
  }))
}

function visibleWarnings(message: ChatMessage): string[] {
  const unique = [...new Set(message.warnings ?? [])]
  if (!message.researchStatus) return unique
  return unique.filter((warning) =>
    warning !== message.researchStatus?.text && warning !== NO_LOOKUP_FALLBACK,
  )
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

function observedGrantDeadline(config: GeneralConfig, requestStartedAt: number, receivedAt = Date.now()): number | null {
  const remainingSeconds = config.grant_expires_in_seconds
  if (typeof remainingSeconds !== 'number' || !Number.isFinite(remainingSeconds) || remainingSeconds < 0) return null
  const networkElapsed = Math.max(0, receivedAt - requestStartedAt)
  return receivedAt + Math.max(0, remainingSeconds * 1000 - networkElapsed)
}

function prefersLocal(config: GeneralConfig | null): boolean {
  if (!config?.web_available || config.web_off) return true
  if (!config.preference_key) return false
  try {
    return localStorage.getItem(`gc-web-off:${config.preference_key}`) === '1'
  } catch {
    // A denied storage read must never silently re-enable web research.
    return true
  }
}

function toGeneralChatConfigView(config: GeneralConfig): GeneralChatConfigView {
  const { limits: wireQuotas, ...settings } = config
  if (!wireQuotas) return settings

  const {
    threads,
    messages,
    attachments,
    attachment_bytes,
    projects,
    files_per_project,
    project_bytes,
    revisions_per_project,
  } = wireQuotas

  return {
    ...settings,
    chatQuotas: { threads, messages, attachments, attachment_bytes },
    workspaceQuotas: { projects, files_per_project, project_bytes, revisions_per_project },
  }
}

function byRecency(a: GeneralThread, b: GeneralThread) {
  return Number(!!b.pinned) - Number(!!a.pinned) || b.updated_at - a.updated_at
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

function sameSelection(left: SelectionContext, right: SelectionContext): boolean {
  return left.path === right.path && left.startLine === right.startLine &&
    left.endLine === right.endLine && left.text === right.text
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
                {source.publisher && <div className="gc-source-attribution">{source.publisher}</div>}
                <div className="gc-source-dates">
                  {source.published_at && <span>Published {source.published_at}</span>}
                  {source.updated_at && <span>Updated {source.updated_at}</span>}
                  {source.event_date && <span>Event {source.event_date}</span>}
                  {source.retrieved_at && <span>Read {source.retrieved_at}</span>}
                </div>
                {source.passage && <details className="gc-source-passage">
                  <summary>Read supporting passage {source.location && `· ${source.location}`}</summary>
                  <blockquote>{source.passage}</blockquote>
                </details>}
              </div>
            </div>
          )
        })}
      </div>
    </details>
  )
}


export function GeneralChat(props: GeneralChatProps) {
  // A replacement client owns a separate grant. It must not inherit the old
  // draft, selected thread, or an in-flight creation lock.
  const [session, setSession] = useState({ api: props.api, generation: 0 })
  if (session.api !== props.api) {
    setSession({ api: props.api, generation: session.generation + 1 })
    return null
  }
  return <GeneralChatWorkspace key={session.generation} {...props} />
}

function GeneralChatWorkspace({ api, embedded = false, onReopen }: GeneralChatProps) {
  const transport = api.workspace
  const [rail, setRail] = useState<HTMLDivElement | null>(null)
  const [canvasOpen, setCanvasOpen] = useState(false)
  const [projectId, setProjectId] = useState<string | null>(null)
  const [snapshot, setSnapshot] = useState<ProjectSnapshot | null>(null)
  const [selection, setSelection] = useState<SelectionContext | null>(null)
  const [capabilities, setCapabilities] = useState<MediaCapabilities | null>(null)
  const [inspecting, setInspecting] = useState<GeneralFile | null>(null)
  const [failedUploads, setFailedUploads] = useState<File[]>([])
  const [uploadStatus, setUploadStatus] = useState('')
  const [branching, setBranching] = useState(false)
  const continueSelection = useRef<{ threadId: string; answerId: number; selection: SelectionContext } | null>(null)
  const selectionOwnerApi = useRef(api)
  const workspace = useRef<WorkspaceHandle>(null)
  const planController = useRef<AbortController | null>(null)

  useEffect(() => {
    if (selectionOwnerApi.current !== api) {
      selectionOwnerApi.current = api
      continueSelection.current = null
      setSelection(null)
    }
  }, [api])
  const [config, setConfig] = useState<GeneralChatConfigView | null>(null)
  const [threads, setThreads] = useState<GeneralThread[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<GeneralThreadDetails | null>(null)
  const [model, setModel] = useState('')
  const modeRef = useRef<GeneralMode>('auto')
  const [mode, setModeState] = useState<GeneralMode>('auto')
  const setMode = useCallback((next: GeneralMode) => {
    modeRef.current = next
    setModeState(next)
  }, [])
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
  const [desktopCollapsed, setDesktopCollapsed] = useState(false)
  const [mobileViewport, setMobileViewport] = useState(false)
  const [sessionExpired, setSessionExpired] = useState(false)
  const [grantDeadline, setGrantDeadline] = useState<number | null>(null)
  const [sessionNow, setSessionNow] = useState(() => Date.now())
  const [pendingRetries, setPendingRetries] = useState<PendingRetry[]>([])
  const [reconnecting, setReconnecting] = useState(false)
  const sessionExpiredRef = useRef(false)
  const streamController = useRef<AbortController | null>(null)
  const publicTurn = useRef<AbortController | null>(null)
  const threadCreation = useRef<Promise<string | null> | null>(null)
  const conversationCreation = useRef(false)
  const submitInFlight = useRef(false)
  const threadLoadSequence = useRef(0)
  const fileInput = useRef<HTMLInputElement | null>(null)
  const transcript = useRef<HTMLDivElement | null>(null)
  const sidebar = useRef<HTMLElement | null>(null)
  const drawer = useRef<HTMLDialogElement | null>(null)
  const sidebarCloseButton = useRef<HTMLButtonElement | null>(null)
  const menuButton = useRef<HTMLButtonElement | null>(null)
  const desktopSearch = useRef<HTMLInputElement | null>(null)
  const restoreNavigationFocus = useRef(false)
  const nextRowFocus = useRef<string | null>(null)
  const newChatButton = useRef<HTMLButtonElement | null>(null)
  const composer = useRef<HTMLTextAreaElement | null>(null)
  const stopButton = useRef<HTMLButtonElement | null>(null)
  const planPanel = useRef<HTMLElement | null>(null)
  const sessionExpiredHeading = useRef<HTMLHeadingElement | null>(null)
  const threadButtons = useRef(new Map<string, HTMLButtonElement>())
  const restoreComposerFocus = useRef(false)
  const [readingEarlier, setReadingEarlier] = useState<string | null>(null)
  const sidebarInert = mobileViewport ? !sidebarOpen : desktopCollapsed
  const planFocusKey = pendingPlan ? `${pendingPlan.threadId}\u0000${pendingPlan.message}` : ''

  useLayoutEffect(() => {
    if (typeof window.matchMedia !== 'function') return
    const query = window.matchMedia('(max-width: 760px)')
    const update = (change?: MediaQueryListEvent) => {
      // Capture ownership before the current navigation subtree is replaced.
      const active = document.activeElement
      restoreNavigationFocus.current = Boolean(change && active && (
        sidebar.current?.contains(active) || active === menuButton.current
      ))
      setMobileViewport(query.matches)
      if (!query.matches) setSidebarOpen(false)
    }
    update()
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  }, [])

  useLayoutEffect(() => {
    if (sidebar.current) sidebar.current.inert = sidebarInert
  }, [sidebarInert])

  useLayoutEffect(() => {
    const dialog = drawer.current
    if (!dialog) return
    if (mobileViewport && sidebarOpen) {
      if (!dialog.open) dialog.showModal()
      sidebarCloseButton.current?.focus()
    } else if (dialog.open) dialog.close()
  }, [mobileViewport, sidebarOpen])

  useLayoutEffect(() => {
    if (!restoreNavigationFocus.current) return
    restoreNavigationFocus.current = false
    if (mobileViewport || desktopCollapsed) menuButton.current?.focus()
    else desktopSearch.current?.focus()
  }, [mobileViewport, desktopCollapsed, sidebarOpen])

  useLayoutEffect(() => {
    const targetId = nextRowFocus.current
    if (targetId === null || loadingThread) return
    nextRowFocus.current = null
    if (sessionExpired || sidebarInert) return
    const target = threadButtons.current.get(targetId) ?? newChatButton.current
    target?.focus()
  }, [loadingThread, sessionExpired, sidebarInert, threads])

  const closeSidebar = useCallback(() => {
    if (mobileViewport) {
      restoreNavigationFocus.current = true
      setSidebarOpen(false)
    } else {
      restoreNavigationFocus.current = true
      setDesktopCollapsed(true)
    }
  }, [mobileViewport])

  useLayoutEffect(() => {
    const dialog = drawer.current
    if (!dialog || !sidebarOpen) return
    const dismissBackdrop = (event: MouseEvent) => {
      if (event.target === dialog) closeSidebar()
    }
    dialog.addEventListener('click', dismissBackdrop)
    return () => dialog.removeEventListener('click', dismissBackdrop)
  }, [closeSidebar, sidebarOpen])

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

  // Invalidate whichever request is current at teardown, including requests
  // started after this view mounted.
  const invalidateThreadLoads = useCallback(() => {
    threadLoadSequence.current += 1
  }, [])

  const expireSession = useCallback(() => {
    if (sessionExpiredRef.current) return
    sessionExpiredRef.current = true
    invalidateThreadLoads()
    api.setViewActive?.(false)
    if (!embedded) clearGeneralChatToken()
    streamController.current?.abort()
    streamController.current = null
    planController.current?.abort()
    setCanvasOpen(false)
    setProjectId(null)
    setSnapshot(null)
    setSelection(null)
    continueSelection.current = null
    setInspecting(null)
    setFailedUploads([])
    setUploadStatus('')
    setCapabilities(null)
    setSessionExpired(true)
    setGrantDeadline(null)
    setPendingRetries([])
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
  }, [api, embedded, invalidateThreadLoads])

  const reportApiError = useCallback((apiError: unknown, fallback: string) => {
    if (isAuthorizationFailure(apiError)) {
      expireSession()
      return
    }
    setError(errorMessage(apiError, fallback))
  }, [expireSession])

  const handleToolError = useCallback((error: unknown) => {
    if (isAuthorizationFailure(error)) expireSession()
  }, [expireSession])

  useEffect(() => {
    if (!transport || sessionExpired) return
    const controller = new AbortController()
    void transport.request<MediaCapabilities>('/tools', { signal: controller.signal })
      .then((tools) => { if (!controller.signal.aborted && !sessionExpiredRef.current) setCapabilities(tools) })
      .catch(handleToolError)
    return () => controller.abort()
  }, [handleToolError, sessionExpired, transport])

  useLayoutEffect(() => {
    sessionExpiredRef.current = false
    api.setViewActive?.(true)
    return () => {
      sessionExpiredRef.current = true
      invalidateThreadLoads()
      api.setViewActive?.(false)
      streamController.current?.abort()
      planController.current?.abort()
    }
  }, [api, invalidateThreadLoads])

  useEffect(() => {
    const key = config?.preference_key ? `gc-web-off:${config.preference_key}` : null
    const changed = (event: StorageEvent) => {
      if (key && event.key === key && event.newValue === '1') {
        publicTurn.current?.abort()
        planController.current?.abort()
        setMode('off')
        setPendingPlan(null)
      }
    }
    window.addEventListener('storage', changed)
    return () => window.removeEventListener('storage', changed)
  }, [config?.preference_key, setMode])

  useEffect(() => {
    const controller = new AbortController()
    const requestId = ++threadLoadSequence.current
    const configRequestStartedAt = Date.now()
    setLoading(true)
    Promise.all([api.getConfig(controller.signal), api.listThreads(controller.signal)])
      .then(async ([loadedConfig, loadedThreads]) => {
        if (controller.signal.aborted || sessionExpiredRef.current || threadLoadSequence.current !== requestId) return
        const observedDeadline = observedGrantDeadline(loadedConfig, configRequestStartedAt)
        if (observedDeadline !== null) {
          setGrantDeadline((current) => current === null ? observedDeadline : Math.min(current, observedDeadline))
        }
        const sorted = [...loadedThreads].sort(byRecency)
        setConfig(toGeneralChatConfigView(loadedConfig))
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
              setProjectId(loadedDetail.project_id ?? null)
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
  }, [api, reportApiError, setMode])

  useEffect(() => {
    if (sessionExpired) return
    let active = true
    let checking = false
    const checkSession = () => {
      if (!active || checking || sessionExpiredRef.current) return
      checking = true
      const publicTurnAtRequest = publicTurn.current
      const requestStartedAt = Date.now()
      void api.getConfig().then((next) => {
        if (!active || publicTurn.current !== publicTurnAtRequest) return
        const observedDeadline = observedGrantDeadline(next, requestStartedAt)
        if (observedDeadline !== null) {
          setGrantDeadline((current) => current === null ? observedDeadline : Math.min(current, observedDeadline))
        }
        setReconnecting(false)
        setConfig(toGeneralChatConfigView(next))
        if (next.web_off) {
          publicTurn.current?.abort()
          planController.current?.abort()
          setMode('off')
          setPendingPlan(null)
        }
      }).catch((error: unknown) => {
        if (!active || publicTurn.current !== publicTurnAtRequest) return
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
  }, [api, expireSession, sessionExpired, setMode])

  useEffect(() => {
    if (grantDeadline === null || sessionExpired) return
    const checkDeadline = () => {
      const now = Date.now()
      setSessionNow(now)
      if (now >= grantDeadline) expireSession()
    }
    checkDeadline()
    const timer = window.setInterval(checkDeadline, 1000)
    window.addEventListener('focus', checkDeadline)
    document.addEventListener('visibilitychange', checkDeadline)
    return () => {
      window.clearInterval(timer)
      window.removeEventListener('focus', checkDeadline)
      document.removeEventListener('visibilitychange', checkDeadline)
    }
  }, [expireSession, grantDeadline, sessionExpired])

  const lastContent = detail?.messages[detail.messages.length - 1]?.content
  const following = !selectedId || readingEarlier !== selectedId
  const followResizes = following && !!detail?.messages.length
  useLayoutEffect(() => {
    const node = transcript.current
    if (node && following) node.scrollTop = detail?.messages.length ? node.scrollHeight : 0
  }, [selectedId, detail?.messages.length, lastContent, progress, following])

  useLayoutEffect(() => {
    // The dock and multiline composer resize the reading area independently
    // of the response stream. Keep the last line visible only when following.
    const node = transcript.current
    if (!node || !followResizes || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => { node.scrollTop = node.scrollHeight })
    observer.observe(node)
    return () => observer.disconnect()
  }, [followResizes, selectedId])

  function trackTranscriptScroll() {
    const node = transcript.current
    if (node) setReadingEarlier(node.scrollHeight - node.scrollTop - node.clientHeight >= 64 ? selectedId : null)
  }

  const filteredThreads = threads.filter((thread) => thread.title.toLowerCase().includes(search.trim().toLowerCase()))
  const messages = (detail?.id === selectedId ? detail.messages : []) as ChatMessage[]
  const pendingRetry = pendingRetries.find((retry) => retry.threadId === selectedId)
  const cachedContinueSelection = continueSelection.current
  const latestMessage = messages[messages.length - 1]
  const latestIncompleteAnswerId = latestMessage?.role === 'assistant' && latestMessage.incomplete
    ? latestMessage.id : undefined
  const cachedSelectionForLatestIncomplete = cachedContinueSelection && selectedId &&
    cachedContinueSelection.threadId === selectedId && cachedContinueSelection.answerId === latestIncompleteAnswerId
    ? cachedContinueSelection : null
  const currentThread = detail?.id === selectedId && detail.temporary ? detail : threads.find((thread) => thread.id === selectedId)
  const linked = detail?.project_id ?? null
  const project = snapshot?.project_id === projectId ? snapshot : null
  const busy = sending || planning || uploading || loadingThread || savingMode || branching

  function clearThreadTools() {
    setInspecting(null)
    setSelection(null)
    setFailedUploads([])
    setUploadStatus('')
  }

  async function endTemporary() {
    if (!detail?.temporary) return true
    if (!window.confirm('End this temporary chat and delete its messages and attachments?')) return false
    try {
      await api.deleteThread(detail.id)
      if (continueSelection.current?.threadId === detail.id) continueSelection.current = null
      setPendingRetries((current) => current.filter((retry) => retry.threadId !== detail.id))
      clearThreadTools()
      setSelectedId(null)
      setDetail(null)
      setDraft('')
      setPendingPlan(null)
      return !sessionExpiredRef.current
    } catch (failure) {
      reportApiError(failure, 'The temporary conversation could not be closed.')
      return false
    }
  }

  function updateThreadList(thread: GeneralThread) {
    if (thread.temporary) return
    setThreads((previous) => [thread, ...previous.filter((item) => item.id !== thread.id)].sort(byRecency))
  }

  async function selectThread(thread: GeneralThread, initialDraft = '') {
    if (sending || planning || uploading) return
    if (detail?.temporary && !await endTemporary()) return
    if (selectedId !== thread.id) continueSelection.current = null
    const requestId = ++threadLoadSequence.current
    clearThreadTools()
    const pending = pendingRetries.find(item => item.threadId === thread.id)
    setProjectId(thread.project_id ?? null)
    setSidebarOpen(false)
    setReadingEarlier(null)
    setSelectedId(thread.id)
    setMode(prefersLocal(config) ? 'off' : normalizeMode(thread.mode))
    setPendingPlan(null)
    setDraft(initialDraft || pending?.input.message || '')
    setDetail(null)
    setError('')
    setLoadingThread(true)
    try {
      const key = pending?.input.request_key
      const loaded = key ? await api.getThread(thread.id, undefined, key) : await api.getThread(thread.id)
      if (threadLoadSequence.current === requestId && !sessionExpiredRef.current) {
        const match = loaded.reconciled_turn
        if (pending && key && loaded.id === thread.id && match && match.answer !== null
          && loaded.messages.some(item => item.id === match.prompt && item.role === 'user')
          && loaded.messages.some(item => item.id === match.answer && item.role === 'assistant')) {
          // The stream was lost after commit. The saved answer is authoritative.
          setPendingRetries(previous => previous.filter(item => item !== pending))
          setDraft(current => !initialDraft && current === pending.input.message ? '' : current)
        } else if (pending && key && loaded.id === thread.id && match && match.answer === null) {
          setPendingRetries(previous => previous.map(item => item === pending ? { ...item, promptId: match.prompt } : item))
        }
        setDetail({ ...loaded, messages: toChatMessages(loaded.messages) })
        setProjectId(loaded.project_id ?? null)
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

  async function createConversation(temporary = false) {
    if (conversationCreation.current || threadCreation.current || busy) return
    conversationCreation.current = true
    let requestId: number | null = null
    try {
      if (detail?.temporary && !await endTemporary()) return
      if (busy || threadCreation.current) return
      clearThreadTools()
      requestId = ++threadLoadSequence.current
      const requestedMode = modeRef.current
      setError('')
      setSelectedId(null)
      setDetail(null)
      setDraft('')
      setPendingPlan(null)
      setLoadingThread(true)
      const thread = temporary ? await api.createThread(undefined, { temporary: true })
        : projectId ? await api.createThread(undefined, { project_id: projectId }) : await api.createThread()
      if (sessionExpiredRef.current) return
      if (threadLoadSequence.current !== requestId) {
        // The server saved this conversation, but the user is now reading
        // another one. Keep it in history without changing that selection.
        updateThreadList(thread)
        return
      }
      const selectedMode = modeRef.current === requestedMode
        ? prefersLocal(config) ? 'off' : normalizeMode(thread.mode)
        : modeRef.current
      const created = { ...thread, mode: selectedMode }
      updateThreadList(created)
      if (temporary) { setCanvasOpen(false); setProjectId(null); setSnapshot(null) }
      setSelectedId(thread.id)
      setMode(selectedMode)
      setDetail({ ...created, messages: [], files: [] })
      setPendingPlan(null)
      setDraft('')
      setSidebarOpen(false)
      requestAnimationFrame(() => composer.current?.focus())
    } catch (createError: unknown) {
      if (sessionExpiredRef.current || (requestId !== null && threadLoadSequence.current !== requestId)) return
      reportApiError(createError, 'A new conversation could not be created.')
    } finally {
      conversationCreation.current = false
      if (requestId !== null && threadLoadSequence.current === requestId) setLoadingThread(false)
    }
  }

  async function ensureThread(): Promise<string | null> {
    if (conversationCreation.current) return null
    if (selectedId) return selectedId
    if (threadCreation.current) return threadCreation.current
    const requestId = ++threadLoadSequence.current
    const creation = (async () => {
      try {
        const thread = projectId ? await api.createThread(undefined, { project_id: projectId }) : await api.createThread()
        if (sessionExpiredRef.current) return null
        if (threadLoadSequence.current !== requestId) {
          updateThreadList(thread)
          return null
        }
        const created = { ...thread, mode: modeRef.current }
        updateThreadList(created)
        setSelectedId(thread.id)
        setDetail({ ...created, messages: [], files: [] })
        return thread.id
      } catch (createError: unknown) {
        if (sessionExpiredRef.current || threadLoadSequence.current !== requestId) return null
        reportApiError(createError, 'A conversation could not be created.')
        return null
      }
    })()
    threadCreation.current = creation
    try {
      return await creation
    } finally {
      if (threadCreation.current === creation) threadCreation.current = null
    }
  }

  async function removeThread(thread: GeneralThread) {
    if (sending || planning || uploading) return
    if (!window.confirm(`Delete “${thread.title || 'New conversation'}”? This can’t be undone.`)) return
    setError('')
    try {
      await api.deleteThread(thread.id)
      if (sessionExpiredRef.current) return
      if (continueSelection.current?.threadId === thread.id) continueSelection.current = null
      setPendingRetries((current) => current.filter((retry) => retry.threadId !== thread.id))
      const deletedIndex = threads.findIndex((item) => item.id === thread.id)
      const next = threads.filter((item) => item.id !== thread.id)
      const nextByRecent = [...next].sort(byRecency)
      const nextFocusThread = selectedId === thread.id
        ? nextByRecent[0]
        : next[Math.min(deletedIndex, next.length - 1)] ?? next[deletedIndex - 1]
      // Focus after React commits the replacement rows. A frame callback
      // can be suspended in a background tab and later steal focus.
      nextRowFocus.current = nextFocusThread?.id ?? ''
      setThreads(next)
      if (selectedId === thread.id) {
        const nextThread = nextByRecent[0]
        clearThreadTools()
        setDraft('')
        setPendingPlan(null)
        setSelectedId(nextThread?.id ?? null)
        setDetail(null)
        if (nextThread) await selectThread(nextThread)
      }
    } catch (deleteError: unknown) {
      reportApiError(deleteError, 'The conversation could not be deleted.')
    }
  }

  function addToDraft(text: string) {
    if (sessionExpiredRef.current) return
    setDraft((value) => value ? value + '\n' + text : text)
    setPendingPlan(null)
    requestAnimationFrame(() => composer.current?.focus())
  }

  function addAttachment(id: string, uploaded: GeneralFile) {
    if (sessionExpiredRef.current) return
    setDetail((previous) => previous?.id === id && !previous.files.some((item) => item.id === uploaded.id)
      ? { ...previous, files: [...previous.files, uploaded] } : previous)
    setPendingPlan(null)
  }

  async function addFiles(files: FileList | File[] | null) {
    if (!files?.length || busy || pendingRetry || !config) return
    const queue = Array.from(files)
    setUploading(true)
    setError('')
    try {
      const id = await ensureThread()
      if (!id) return
      for (const [index, file] of queue.entries()) {
        setUploadStatus(`Reading ${file.name} · ${index + 1} of ${queue.length}`)
        try {
          const uploaded = await api.uploadFile(id, file)
          if (sessionExpiredRef.current) return
          addAttachment(id, uploaded)
          setFailedUploads((current) => current.filter((item) => item !== file))
        } catch (uploadError: unknown) {
          if (sessionExpiredRef.current) return
          reportApiError(uploadError, 'The file could not be attached.')
          if (isAuthorizationFailure(uploadError) || sessionExpiredRef.current) return
          setFailedUploads((current) => current.includes(file) ? current : [...current, file].slice(-8))
        }
      }
    } finally {
      setUploadStatus('')
      setUploading(false)
      if (fileInput.current) fileInput.current.value = ''
    }
  }

  async function removeFile(file: GeneralFile) {
    if (!selectedId || pendingRetry) return
    try {
      await api.deleteFile(selectedId, file.id)
      if (sessionExpiredRef.current) return
      setPendingPlan(null)
      setDetail((previous) => previous?.id === selectedId
        ? { ...previous, files: previous.files.filter((item) => item.id !== file.id) }
        : previous)
    } catch (deleteError: unknown) {
      reportApiError(deleteError, 'The attachment could not be removed.')
    }
  }

  async function branchFrom(index: number, edit: boolean) {
    if (!transport || busy || !detail?.saved || detail.temporary) return
    const through = edit ? index - 1 : index
    setBranching(true)
    try {
      let prior = through < 0 ? 0 : messages[through].id
      if (through >= 0 && !prior) {
        // Interrupted output is visible locally but was never saved. Never
        // substitute a different server message at the same array position.
        const saved = await api.getThread(detail.id)
        const samePrefix = messages.slice(0, through + 1).every((item, position) => {
          const other = saved.messages[position]
          return other?.role === item.role && other.content === item.content
        })
        if (samePrefix) prior = saved.messages[through]?.id
      }
      if (through >= 0 && !prior) throw new Error('Reopen this conversation to branch from a saved message.')
      if (sessionExpiredRef.current) return
      const result = await transport.request<GeneralThread>(`/threads/${detail.id}/branch`,
        post({ through_message_id: prior, request_key: crypto.randomUUID() }))
      if (sessionExpiredRef.current) return
      const next = { ...result, saved: true, project_id: linked }
      updateThreadList(next)
      await selectThread(next, edit ? messages[index].content : '')
      requestAnimationFrame(() => composer.current?.focus())
    } catch (failure) {
      reportApiError(failure, 'Could not branch from this message.')
    } finally {
      setBranching(false)
    }
  }

  function chatContext(): ChatContext {
    const usingProject = linked || (!selectedId && projectId)
    return {
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      ...(usingProject && project?.project_id === usingProject ? {
        project_revision: project.revision_id, selected_paths: project.selected_paths,
        ...(selection ? { selection } : {}),
      } : {}),
    }
  }

  async function changeMode(next: GeneralMode) {
    if (!config || savingMode || ((sending || planning) && next !== 'off')) return
    if (next === 'off') {
      publicTurn.current?.abort()
      planController.current?.abort()
    }
    setPendingPlan(null)
    setMode(next)
    const key = config.preference_key ? `gc-web-off:${config.preference_key}` : null
    if (key) {
      try {
        localStorage.setItem(key, next === 'off' ? '1' : '0')
      } catch {
        setMode('off')
        setError('Browser storage is unavailable. Web research remains off.')
        if (next !== 'off') return
      }
    }
    setSavingMode(true)
    try {
      if (transport) {
        await transport.request('/preferences', post({ web_off: next === 'off' }))
        if (sessionExpiredRef.current) return
        setConfig((current) => current ? { ...current, web_off: next === 'off' } : current)
      }
      if (selectedId && api.setMode) {
        await api.setMode(selectedId, next)
        setThreads((items) => items.map((item) => item.id === selectedId ? { ...item, mode: next } : item))
      }
    } catch (reason) {
      setMode('off')
      if (key) try { localStorage.setItem(key, '1') } catch { /* The current tab remains local. */ }
      reportApiError(reason, 'Could not save research mode. Web remains off in this tab.')
    } finally {
      setSavingMode(false)
    }
  }

  async function submitMessage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const message = draft
    if (submitInFlight.current || conversationCreation.current || !message.trim() || busy) return
    submitInFlight.current = true
    try {
      if ((linked && project?.project_id !== linked) || (!selectedId && projectId && !project)) {
        setError('Open the linked project or unlink it before sending. No project files were sent.')
        return
      }
      const requestedMode = modeRef.current
      if (!config?.web_available && requestedMode !== 'off') {
        setError('Web research is unavailable right now. Choose Web off or try again later.')
        return
      }
      if (prefersLocal(config) && requestedMode !== 'off') {
        setMode('off')
        setPendingPlan(null)
        setError('Web research was turned off. Send again to continue without search.')
        return
      }
      // Pressing Send on exactly the restored draft has the same meaning as
      // Retry. Never allocate a second request key when delivery was uncertain.
      const latest = messages[messages.length - 1]
      const retry = pendingRetry ?? (latest?.status === 'error' || latest?.status === 'stopped' ? latest.retry : undefined)
      if (retry && retry.threadId === selectedId && retry.input.request_key &&
          !pendingPlan && requestedMode !== 'deep' && retry.input.mode === requestedMode &&
          !retry.input.continue_from && retry.input.message === message && retry.input.model === model) {
        const context = chatContext()
        const unchanged = Object.entries(context).every(([key, value]) =>
          JSON.stringify(retry.input[key as keyof ChatContext]) === JSON.stringify(value))
        if (unchanged && !retry.input.selection && !retry.input.project_revision) {
          if (pendingRetry) await retryUncertainTurn()
          else if (latest) await retryAnswer(latest)
          return
        }
      }
      if (pendingRetry) {
        setError('Retry the earlier request before sending another message.')
        return
      }
      if (pendingPlan) return
      if (requestedMode === 'deep') {
        await createPlan(message)
        return
      }
      const id = await ensureThread()
      if (!id) return
      const turnMode = modeRef.current
      if (turnMode === 'deep') {
        await createPlan(message)
        return
      }
      await runTurn(id, message, turnMode)
    } finally {
      submitInFlight.current = false
    }
  }

  async function createPlan(message: string) {
    if (!config?.web_available) {
      setError('Deep Research is unavailable right now. Choose Web off or try again later.')
      return
    }
    if (planController.current) return
    const controller = new AbortController()
    planController.current = controller
    setPlanning(true)
    setError('')
    setProgress('Preparing a research plan…')
    try {
      const id = await ensureThread()
      if (!id || sessionExpiredRef.current || controller.signal.aborted || modeRef.current !== 'deep') return
      setProgress('Building a research plan…')
      const context = transport ? chatContext() : undefined
      const result = await api.plan(id, message, model, controller.signal, context)
      if (sessionExpiredRef.current || controller.signal.aborted) return
      const plan = typeof result?.plan === 'string' ? result.plan.trim() : ''
      if (/^research:\s*no$/i.test(plan)) {
        setError('The planner found no public lookup to run. Add a public topic or choose Web off to answer locally.')
        return
      }
      const screening = result?.screening
      if (!plan || (screening && (
        !isNonNegativeSafeInteger(screening.changed) ||
        !isNonNegativeSafeInteger(screening.dropped)
      ))) {
        setError('No usable research plan was returned. Edit your question and try again; nothing was sent.')
        return
      }
      setPendingPlan({ threadId: id, message, model, plan, ...(screening ? { screening } : {}), context })
    } catch (planError: unknown) {
      if (!controller.signal.aborted && planError instanceof GeneralChatApiError && planError.status === 422) {
        setError(`${errorMessage(planError, 'The public question could not be screened.')} No search was started.`)
      } else if (!controller.signal.aborted && planError instanceof GeneralChatApiError && planError.status === 502) {
        const detail = errorMessage(planError, 'The research planner could not prepare a plan.')
        const guidance = /response limit|shorter request/i.test(detail)
          ? 'No search was started.'
          : 'Your question is still here. Try planning again later; no search was started.'
        setError(`${detail} ${guidance}`)
      } else if (!controller.signal.aborted) reportApiError(planError, 'A research plan could not be created.')
    } finally {
      if (planController.current === controller) planController.current = null
      setPlanning(false)
      setProgress('')
    }
  }

  async function runTurn(id: string, message: string, turnMode: GeneralMode, plan?: string, options: RunTurnOptions = {}) {
    if (sessionExpiredRef.current || streamController.current || sending || planning || savingMode) return
    if (turnMode === 'deep' && !plan?.trim()) {
      setError('Add a research plan before starting research. Edit the plan or try planning again; nothing was sent.')
      return
    }
    if (!config?.web_available && turnMode !== 'off') {
      setError('Web research is unavailable right now. Choose Web off or try again later.')
      return
    }
    if (turnMode !== 'off' && prefersLocal(config)) {
      if (options.input) {
        setError('This turn cannot be retried while web research is turned off.')
        return
      }
      setMode('off')
      setPendingPlan(null)
      return
    }
    setPendingPlan(null)
    if (!options.preserveDraft) setDraft('')
    setPendingRetries((current) => current.filter((retry) => retry.threadId !== id))
    const turnInput = options.input ?? {
      message, model: pendingPlan?.model ?? model, mode: turnMode, ...(plan ? { plan } : {}),
      ...(transport ? { ...(pendingPlan?.context ?? chatContext()), request_key: crypto.randomUUID() } : {}),
    }
    const preserveSelectionDraft = options.input?.continue_from !== undefined && selection !== null &&
      (turnInput.selection === undefined || !sameSelection(selection, turnInput.selection))
    const controller = new AbortController()
    streamController.current = controller
    publicTurn.current = turnMode === 'off' ? null : controller
    restoreComposerFocus.current = true
    setResponseComplete(false)
    setSending(true)
    setError('')
    setProgress(turnMode === 'off' ? 'Thinking through your message…' : 'Getting things ready…')
    let receivedTurnEvent = false
    let streamReportedError = false
    let receivedIncomplete = false
    let incompleteAnswerId: number | undefined
    let turnCompleted = false
    const userMessage: ChatMessage = options.existingUser ?? {
      key: `user-${Date.now()}`,
      role: 'user',
      content: message,
      sources: [],
      queries: [],
      status: 'complete',
    }
    const answer: ChatMessage = options.existingAnswer ? {
      ...options.existingAnswer,
      content: '',
      sources: [],
      queries: [],
      warnings: [],
      status: 'streaming',
      failureMessage: undefined,
      incomplete: undefined,
      researchStatus: undefined,
      recoveryText: undefined,
      recoveryUsed: undefined,
    } : {
      key: `assistant-${Date.now()}`,
      role: 'assistant',
      content: '',
      sources: [],
      queries: [],
      warnings: [],
      status: 'streaming',
      retry: { threadId: id, input: turnInput, userKey: userMessage.key },
    }
    setDetail((previous) => previous?.id === id
      ? options.existingAnswer
        ? updateAnswer(previous, options.existingAnswer.key, () => answer)
        : { ...previous, messages: [...previous.messages, ...(options.existingUser ? [] : [userMessage]), answer] }
      : { ...(threads.find((thread) => thread.id === id) ?? { id, title: 'New conversation', mode: turnMode, updated_at: Date.now() / 1000 }), messages: [userMessage, answer], files: [] })
    try {
      await api.turn(id, turnInput, controller.signal, (event) => {
        if (sessionExpiredRef.current || controller.signal.aborted) return
        receivedTurnEvent = true
        if (event.type === 'incomplete') {
          receivedIncomplete = true
          incompleteAnswerId = event.message_id ?? answer.id ?? incompleteAnswerId
        }
        if (event.type === 'incomplete' || event.type === 'done') turnCompleted = true
        if (event.type === 'error') {
          if (event.code === 'access_revoked' || event.code === 'authorization_unavailable') {
            expireSession()
            return
          }
          streamReportedError = true
        }
        handleTurnEvent(id, answer.key, event, message)
      })
      if (sessionExpiredRef.current) return
      setDetail((previous) => previous?.id === id
        ? updateAnswer(previous, answer.key, (current) => current.status === 'streaming' ? { ...current, status: 'complete' } : current)
        : previous)
      if (streamReportedError) {
        if (!options.preserveDraft) setDraft((current) => current || message)
        setPendingPlan(pendingPlan)
        return
      }
      setResponseComplete(turnCompleted && !receivedIncomplete)
      if (!preserveSelectionDraft) setSelection(null)
      continueSelection.current = receivedIncomplete && turnInput.selection && incompleteAnswerId !== undefined
        ? { threadId: id, answerId: incompleteAnswerId, selection: turnInput.selection }
        : null
      if (receivedIncomplete) {
        try {
          const savedDetail = await api.getThread(id)
          if (!sessionExpiredRef.current) {
            const latestIncomplete = [...savedDetail.messages].reverse().find((item) => item.role === 'assistant' && item.incomplete)
            continueSelection.current = turnInput.selection && latestIncomplete?.continue_requires_selection === true &&
              latestIncomplete.id !== undefined
              ? { threadId: id, answerId: latestIncomplete.id, selection: turnInput.selection }
              : null
            setDetail({ ...savedDetail, messages: toChatMessages(savedDetail.messages) })
          }
        } catch (refreshError: unknown) {
          if (isAuthorizationFailure(refreshError)) expireSession()
          // The streamed incomplete answer remains visible even if its saved ID
          // cannot be refreshed yet.
        }
      }
      if (detail?.temporary) return
      try {
        const updatedThreads = await api.listThreads()
        if (!sessionExpiredRef.current) setThreads([...updatedThreads].sort(byRecency))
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
      const activeTurn = turnError instanceof GeneralChatApiError && turnError.status === 409 && turnError.code === 'turn_active'
      const retryBusy = pendingRetry?.input === turnInput &&
        turnError instanceof GeneralChatApiError && turnError.status === 409
      // Continuation conflicts include permanent evidence changes. Only a
      // recognized busy response can safely keep retrying a continuation.
      const legacyBusyRetry = retryBusy && turnInput.continue_from === undefined &&
        turnError instanceof GeneralChatApiError && turnError.code === undefined
      const rejectedSelectionContinue = options.input?.continue_from !== undefined && turnInput.selection !== undefined &&
        turnError instanceof GeneralChatApiError && turnError.status >= 400 && turnError.status < 500 &&
        !activeTurn && !legacyBusyRetry
      if (rejectedSelectionContinue && turnInput.selection !== undefined) {
        const submittedSelection = turnInput.selection
        setSelection((current) => current && sameSelection(current, submittedSelection) ? null : current)
        const cached = continueSelection.current
        if (cached && cached.threadId === id && cached.answerId === turnInput.continue_from &&
          sameSelection(cached.selection, submittedSelection)) continueSelection.current = null
      }
      if (!stopped && turnCompleted && !streamReportedError) return
      // A monitor or relay can close an active stream before its terminal
      // event arrives. Check now instead of waiting for the visibility poll.
      if (!stopped && !controller.signal.aborted && (receivedTurnEvent ||
        !(turnError instanceof GeneralChatApiError) || turnError.status === 200)) {
        void api.getConfig().catch((error: unknown) => {
          if (!sessionExpiredRef.current && isAuthorizationFailure(error)) expireSession()
        })
      }
      const failureMessage = activeTurn
        ? 'A response is already running in this conversation. Retry in a moment.'
        : errorMessage(turnError, 'The response could not be completed.')
      if (!stopped && !receivedTurnEvent) {
        // A rejected request never started streaming. Roll back only this pair.
        setDetail((previous) => previous?.id === id
          ? { ...previous, messages: previous.messages.filter((item) =>
            (options.existingUser !== undefined || item !== userMessage) && item !== answer) }
          : previous)
        if (!options.preserveDraft) setDraft((current) => current || message)
        setPendingPlan(pendingPlan)
        // A 409 while replaying an uncertain request can mean the original
        // generation is still in progress. Keep its identity for the next retry.
        const retryAllowed = activeTurn || legacyBusyRetry ||
          !(turnError instanceof GeneralChatApiError && turnError.status >= 400 && turnError.status < 500)
        if (retryAllowed) {
          setPendingRetries((current) => [
            ...current.filter((retry) => retry.threadId !== id),
            { threadId: id, input: turnInput, promptId: options.existingUser?.id },
          ])
        }
        setError(failureMessage)
        return
      }
      if (!options.preserveDraft) {
        setDraft((current) => current || message)
        setPendingPlan(pendingPlan)
      }
      setDetail((previous) => previous?.id === id
        ? updateAnswer(previous, answer.key, (current) => ({
          ...current,
          ...(current.incomplete ? {} : {
            content: '',
            sources: [],
            queries: [],
            segments: undefined,
            incomplete: undefined,
            continue_available: undefined,
          }),
          status: stopped ? 'stopped' : 'error',
          ...(stopped ? { failureMessage: undefined } : { failureMessage }),
        }))
        : previous)
      if (!stopped) setError(failureMessage)
    } finally {
      if (streamController.current === controller) streamController.current = null
      if (publicTurn.current === controller) publicTurn.current = null
      setSending(false)
      setProgress('')
    }
  }

  async function retryAnswer(answer: ChatMessage) {
    const retry = answer.retry
    if (sessionExpiredRef.current || !retry || busy || selectedId !== retry.threadId) return
    const userMessage = messages.find((message) => message.key === retry.userKey)
    if (!userMessage) {
      setError('Reopen this conversation before retrying the answer.')
      return
    }
    await runTurn(retry.threadId, retry.input.message, retry.input.mode, retry.input.plan, {
      input: retry.input,
      existingUser: userMessage,
      existingAnswer: answer,
      preserveDraft: draft !== retry.input.message,
    })
  }

  async function retryUncertainTurn() {
    const retry = pendingRetry
    if (sessionExpiredRef.current || !retry || busy || selectedId !== retry.threadId) return
    const promptId = retry.promptId
    const existingUser = promptId === undefined ? undefined
      : messages.find(item => item.id === promptId && item.role === 'user' && item.content === retry.input.message)
    await runTurn(retry.threadId, retry.input.message, retry.input.mode, retry.input.plan, {
      input: retry.input,
      existingUser,
      preserveDraft: draft !== retry.input.message,
    })
  }

  async function continueAnswer(answer: ChatMessage) {
    if (!selectedId || answer.id === undefined || answer.id !== latestIncompleteAnswerId || busy || pendingRetry) return
    const savedSelection = continueSelection.current?.threadId === selectedId &&
      continueSelection.current.answerId === answer.id ? continueSelection.current.selection : undefined
    const continuationSelection = answer.continue_requires_selection === true
      ? savedSelection ?? selection ?? undefined
      : undefined
    if (answer.continue_requires_selection === true && !continuationSelection) {
      setError('Open the linked project editor, select the exact original range, and choose “Use selection in chat” before continuing.')
      return
    }
    const input: ChatTurn = {
      message: 'Continue the interrupted answer.',
      model,
      mode: 'off',
      request_key: crypto.randomUUID(),
      continue_from: answer.id,
      ...(continuationSelection ? { selection: continuationSelection } : {}),
    }
    await runTurn(selectedId, input.message, 'off', undefined, { input, preserveDraft: true })
  }

  function handleTurnEvent(id: string, key: string, event: GeneralTurnEvent, originalMessage?: string) {
    if (event.type === 'progress') {
      setProgress(event.text)
      return
    }
    setDetail((previous) => previous?.id === id ? updateAnswer(previous, key, (current) => {
      if (event.type === 'delta') return { ...current, content: current.content + event.text }
      if (event.type === 'query') return { ...current, queries: current.queries.includes(event.text) ? current.queries : [...current.queries, event.text] }
      if (event.type === 'source') {
        const source: GeneralSource = { ...event }
        return { ...current, sources: current.sources.some((item) => item.id === source.id) ? current.sources : [...current.sources, source] }
      }
      if (event.type === 'warning') return current.warnings?.includes(event.text)
        ? current
        : { ...current, warnings: [...(current.warnings ?? []), event.text] }
      if (event.type === 'research_status') return {
        ...current,
        researchStatus: event,
        ...(event.retryable && originalMessage && !current.recoveryUsed
          ? { recoveryText: current.recoveryText ?? originalMessage }
          : {}),
      }
      if (event.type === 'error') return {
        ...current,
        ...(current.incomplete ? {} : {
          content: '',
          sources: [],
          queries: [],
          segments: undefined,
          incomplete: undefined,
          continue_available: undefined,
        }),
        status: 'error',
        failureMessage: event.text || 'The response could not be completed.',
      }
      if (event.type === 'incomplete') return {
        ...current,
        ...(event.message_id !== undefined ? { id: event.message_id } : {}),
        status: 'complete',
        incomplete: true,
      }
      if (event.type === 'done') return {
        ...current,
        ...(event.segments ? { segments: event.segments } : {}),
        status: current.status === 'error' ? 'error' : 'complete',
      }
      return current
    }) : previous)
  }

  function restoreResearchQuestion(key: string, originalMessage: string) {
    if (draft.trim() && draft.trim() !== originalMessage.trim()) {
      setError('Your draft is still here. Copy or clear it before editing the earlier question.')
      composer.current?.focus()
      return
    }
    setError('')
    setDraft(originalMessage)
    setDetail((previous) => previous?.id === selectedId
      ? updateAnswer(previous, key, (current) => ({ ...current, recoveryUsed: true }))
      : previous)
    requestAnimationFrame(() => composer.current?.focus())
  }

  function stopTurn() {
    restoreComposerFocus.current = true
    streamController.current?.abort()
  }

  function toggleCanvas(open: boolean) {
    setCanvasOpen(open)
    if (open) setSidebarOpen(false)
    if (!open) requestAnimationFrame(() => composer.current?.focus())
  }

  function openInCanvas(value: string, name = 'answer.md') {
    if (detail?.temporary) return
    void workspace.current?.addAnswerAsFile(value, name)
    if (!projectId) {
      if (mobileViewport) setSidebarOpen(true)
      else setDesktopCollapsed(false)
      requestAnimationFrame(() => sidebar.current?.querySelector<HTMLInputElement>('#workspace-new-project')?.focus())
    } else toggleCanvas(true)
  }

  function updateCurrentThread(update: Partial<GeneralThread>) {
    if (!currentThread || sessionExpiredRef.current) return
    updateThreadList({ ...currentThread, ...update })
    setDetail((current) => current?.id === currentThread.id ? { ...current, ...update } : current)
    if ('project_id' in update) {
      setSelection(null)
      setPendingPlan(null)
      if (update.project_id) setProjectId(update.project_id)
    }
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

  const navigation = (
    <aside ref={sidebar} className="gc-sidebar" aria-label="General Chat navigation"
      hidden={!mobileViewport && desktopCollapsed} aria-hidden={sidebarInert}>
      <div className="gc-brand-row">
        <div className="gc-brand-mark" aria-hidden="true"><Sparkles size={18} strokeWidth={2.1} /></div>
        <span className="gc-brand-name">Meridian</span>
        <span className="gc-brand-product">GENERAL</span>
        <button ref={sidebarCloseButton} className="gc-icon-button gc-sidebar-collapse" type="button" onClick={closeSidebar} aria-label="Close conversation list">
          <PanelLeftClose size={17} />
        </button>
      </div>

      <button ref={newChatButton} className="gc-new-chat" type="button" onClick={() => void createConversation()} disabled={!config || loading || busy}>
        <MessageSquarePlus size={17} />
        <span>{projectId ? 'New chat in project' : 'New conversation'}</span>
      </button>
      {transport && !detail?.temporary && <details className="gc-temp-option">
        <summary>Temporary chat</summary>
        <p>Kept in memory only. Ends when you close the chat, sign out, or the session expires. Maximum 24 hours.</p>
        <button type="button" onClick={() => void createConversation(true)} disabled={!config || busy}>Start temporary chat</button>
      </details>}
      {transport && <div className="gc-project-slot" ref={setRail} hidden={detail?.temporary} />}
      {config?.chatQuotas && !detail?.temporary && <details className="gc-temp-option">
        <summary>{threads.length} of {config.chatQuotas.threads} chats</summary>
        <p>Each chat holds {config.chatQuotas.messages} messages and {config.chatQuotas.attachments} attachments
          of up to {config.chatQuotas.attachment_bytes / 1024 ** 2} MiB each. Export work before deleting it.</p>
      </details>}

      <label className="gc-search-field">
        <Search size={16} aria-hidden="true" />
        <span className="gc-visually-hidden">Search conversations</span>
        <input ref={desktopSearch} value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search conversations" />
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
              disabled={sending || planning || uploading || branching}
              aria-current={thread.id === selectedId ? 'page' : undefined}
            >
              <span className="gc-thread-icon">{thread.pinned ? <Pin size={15} aria-label="Pinned" /> : <MessageSquarePlus size={15} />}</span>
              <span className="gc-thread-text"><span>{thread.title || 'New conversation'}</span><small>{displayDate(thread.updated_at)}{thread.project_id && ' · Project'}{thread.saved === false && ' · Expires'}</small></span>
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
  )

  return (
    <div className={`gc-app${embedded ? ' gc-embedded' : ''}${canvasOpen ? ' gc-canvas-open' : ''}${transport ? ' gc-has-tools' : ''}`}>
      {mobileViewport ? (
        <dialog ref={drawer} className="gc-navigation-dialog" aria-label="Conversations"
          onCancel={(event) => { event.preventDefault(); closeSidebar() }}>
          {navigation}
        </dialog>
      ) : navigation}
      <Main className="gc-main" onDragOver={(event) => {
        if (event.dataTransfer.types.includes('Files')) event.preventDefault()
      }} onDrop={(event) => {
        if (event.dataTransfer.files?.length) {
          event.preventDefault()
          void addFiles(event.dataTransfer.files)
        }
      }}>
        <header className="gc-topbar">
          <div className="gc-topbar-left">
            {(mobileViewport || desktopCollapsed) && (
              <button ref={menuButton} className="gc-icon-button gc-mobile-menu" type="button"
                aria-label="Open conversation list" aria-expanded={!sidebarInert}
                onClick={() => {
                  if (mobileViewport) setSidebarOpen(true)
                  else {
                    restoreNavigationFocus.current = true
                    setDesktopCollapsed(false)
                  }
                }}>
                <Menu size={19} />
              </button>
            )}
            <div className="gc-title-block">
              <div className="gc-eyebrow"><span className="gc-eyebrow-dot" /> GENERAL CHAT</div>
              <div className="gc-title-line"><h1>{currentThread?.title || 'A space to think out loud'}</h1><span className="gc-private-pill"><ShieldCheck size={13} /> No vaults or memory</span></div>
            </div>
          </div>
          <div className="gc-topbar-right">
            {transport && currentThread && <ConversationActions key={currentThread.id} thread={currentThread}
              transport={transport} projectId={projectId} disabled={busy} onError={handleToolError}
              onCloseTemporary={async () => { await endTemporary() }} onUpdated={updateCurrentThread} />}
            {transport && projectId && !detail?.temporary && (
              <button type="button" className="gc-project-tools-button" aria-label={canvasOpen ? 'Close project checks and preview' : 'Open project checks and preview'}
                aria-expanded={canvasOpen} aria-controls="gc-project-canvas" title="Project files, checks, and preview"
                onClick={() => toggleCanvas(!canvasOpen)}><Blocks size={16} /><span>Checks &amp; preview</span></button>
            )}
            <span className="gc-local-model"><ShieldCheck size={13} /> {embedded ? 'Meridian model' : 'Local model'}</span>
            <div className="gc-model-select-wrap">
              <span className="gc-model-caption">MODEL</span>
              <select aria-label="Model" value={model} onChange={(event) => setModel(event.target.value)} disabled={!config?.models.length || sending || planning}>
                {!config?.models.length && <option value="">Loading models</option>}
                {config?.models.map((name) => <option value={name} key={name}>{name}</option>)}
              </select>
              <ChevronDown size={14} aria-hidden="true" />
            </div>
            {!following && messages.length > 0 && (
              <button className="gc-jump-latest" type="button" aria-label="Jump to latest message" onClick={() => {
                setReadingEarlier(null)
                transcript.current?.focus({ preventScroll: true })
              }}>
                <ArrowDown size={16} aria-hidden="true" /><span>Latest</span>
              </button>
            )}
          </div>
        </header>

        <div className="gc-content-shell">
          {grantDeadline !== null && sessionNow < grantDeadline && grantDeadline - sessionNow <= 5 * 60_000 && (
            <div className="gc-context-line" role="status" aria-live="polite">
              Your session ends soon. A running answer will stop when it ends. Copy any unsent text before then.
            </div>
          )}
          {reconnecting && <div className="gc-reconnect-status" role="status" aria-live="polite">Connection interrupted. Reconnecting…</div>}
          {error && <div className="gc-error-banner" role="alert"><span>{error}</span>
            {pendingRetry?.threadId === selectedId && <button type="button" className="gc-inline-button" disabled={busy} onClick={() => void retryUncertainTurn()}>Retry</button>}
            {!pendingRetry && <button type="button" onClick={() => setError('')} aria-label="Dismiss error"><X size={16} /></button>}
          </div>}
          <section className={`gc-transcript${messages.length === 0 ? ' is-empty' : ''}`} ref={transcript} onScroll={trackTranscriptScroll} aria-label="Conversation" tabIndex={-1}>
            {loadingThread ? (
              <div className="gc-loading-state"><span className="gc-loader" /> Opening conversation…</div>
            ) : messages.length === 0 ? (
              <div className="gc-welcome">
                <div className="gc-welcome-orbit"><div className="gc-welcome-core"><Sparkles size={28} /></div><span className="gc-orbit-dot gc-orbit-dot-one" /><span className="gc-orbit-dot gc-orbit-dot-two" /><span className="gc-orbit-dot gc-orbit-dot-three" /></div>
                <h2>What’s on your mind?</h2>
                <p>
                  {mode === 'auto' && 'Start a conversation, write, or build something. I’ll check the web when fresh information would help.'}
                  {mode === 'off' && 'We can talk, write, or work through a problem together. Web search is off.'}
                  {mode === 'deep' && 'Ask a research question. You’ll be able to review the plan before I search.'}
                </p>
                <div className="gc-starter-grid">
                  {[...STARTERS, mode === 'off' ? EXPLAIN_STARTER : RESEARCH_STARTER].map((starter, index) => (
                    <button key={starter.title} className="gc-starter-card" type="button" onClick={() => {
                      setDraft((current) => current.trim() ? current : starter.prompt)
                      setPendingPlan(null)
                      composer.current?.focus()
                    }}>
                      <span className={`gc-starter-icon starter-${index}`} aria-hidden="true">{index === 0 ? <Sparkles size={17} /> : index === 1 ? <PenLine size={17} /> : mode === 'off' ? <FileText size={17} /> : <Globe2 size={17} />}</span>
                      <span>{starter.title}</span>
                      <ArrowUp className="gc-starter-arrow" size={14} />
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <div className="gc-message-list">
                {messages.map((message, index) => message.role === 'user' ? (
                  <article className="gc-user-message" key={message.key}>
                    <div className="gc-user-bubble">{message.content}</div>
                    {transport && detail?.saved && <button type="button" className="gc-inline-button"
                      disabled={busy} onClick={() => void branchFrom(index, true)}><PenLine size={12} /> Edit in a new chat</button>}
                  </article>
                ) : (
                  <article className="gc-assistant-message" key={message.key}>
                    <div className="gc-assistant-mark"><Sparkles size={16} /></div>
                    <div className="gc-assistant-body">
                      {message.content ? <ChatContent content={message.content} sources={message.sources} segments={message.segments} streaming={message.status === 'streaming'}
                        onOpenCode={transport && !detail?.temporary && (!message.status || message.status === 'complete') ? openInCanvas : undefined}
                      /> : message.status === 'streaming' ? (
                        <div className="gc-thinking"><span /><span /><span /> <span className="gc-thinking-label">Thinking</span></div>
                      ) : null}
                      {message.status === 'streaming' && progress && <div className="gc-progress-line" role="status" aria-live="polite"><span className="gc-progress-pulse" />{progress}</div>}
                      {message.status === 'stopped' && <div className="gc-stopped-note" role="status" aria-live="polite">Response stopped.</div>}
                      {message.status === 'error' && <div className="gc-stopped-note" role="status" aria-live="polite">{message.failureMessage || 'The response ended early. You can try again.'}</div>}
                      {message.incomplete && <div className="gc-warning-note" role="status">This answer is incomplete because it reached a response limit.</div>}
                      {(message.status === 'error' || message.status === 'stopped') && message.retry && message.retry.threadId === selectedId && (
                        <button className="gc-inline-button" type="button" disabled={busy || !!pendingRetry} onClick={() => void retryAnswer(message)}>Retry</button>
                      )}
                      {message.incomplete && message.continue_available === true && message.id !== undefined && message.id === latestIncompleteAnswerId && selectedId && (
                        <button className="gc-inline-button" type="button" disabled={busy || !!pendingRetry} onClick={() => void continueAnswer(message)}>Continue</button>
                      )}
                      {message.incomplete && message.continue_available === true && message.continue_requires_selection === true &&
                        message.id !== undefined && message.id === latestIncompleteAnswerId && selectedId &&
                        !cachedSelectionForLatestIncomplete && (
                          <div className="gc-warning-note" role="status">
                            Select the exact original range in the linked project, then choose “Use selection in chat” before continuing.
                            {transport && projectId && <button className="gc-inline-button" type="button" onClick={() => setCanvasOpen(true)}>Open linked project editor</button>}
                          </div>
                        )}
                      {message.incomplete && message.continue_available === true && message.continue_requires_selection === true &&
                        message.id !== undefined && message.id === latestIncompleteAnswerId && selection &&
                        cachedSelectionForLatestIncomplete && !sameSelection(cachedSelectionForLatestIncomplete.selection, selection) && (
                          <div className="gc-warning-note" role="status">
                            Continue uses the original range. Your current selection remains available for your next message.
                          </div>
                        )}
                       {visibleWarnings(message).map((warning, index) => <div className="gc-warning-note" role="status" aria-live="polite" aria-atomic="true" key={`${warning}-${index}`}>{warning}</div>)}
                      {message.researchStatus && <div className="gc-research-status" role="status" aria-live="polite">
                        <p>{message.researchStatus.text || 'No web lookup was performed.'}</p>
                        {(isNonNegativeSafeInteger(message.researchStatus.changed) || isNonNegativeSafeInteger(message.researchStatus.dropped)) && (
                           <p className="gc-research-screening">{message.researchStatus.code === 'plan_declined' ? 'Plan screening' : 'Search screening'} · {isNonNegativeSafeInteger(message.researchStatus.changed) ? `${message.researchStatus.changed} changed` : 'change count unavailable'} · {isNonNegativeSafeInteger(message.researchStatus.dropped) ? `${message.researchStatus.dropped} removed` : 'removal count unavailable'}. Removed text is not shown.</p>
                        )}
                        {(message.researchStatus.since || message.researchStatus.until) && (
                          <p className="gc-research-window">Coverage window: {message.researchStatus.since || 'unknown'} – {message.researchStatus.until || 'now'}.</p>
                        )}
                        {message.researchStatus.retryable === true && message.recoveryText && !message.recoveryUsed && (
                           <>
                             <button className="gc-inline-button gc-research-recover" type="button" disabled={busy || !!pendingPlan}
                               aria-describedby={busy || pendingPlan ? `gc-research-recover-reason-${message.key}` : undefined}
                               onClick={() => restoreResearchQuestion(message.key, message.recoveryText!)}>
                               <PenLine size={12} /> Edit original question
                             </button>
                             {(busy || pendingPlan) && <p id={`gc-research-recover-reason-${message.key}`} className="gc-context-line" role="status">
                               {busy ? 'Wait for the current response to finish before editing the earlier question.' : 'Discard the pending research plan before editing the earlier question.'}
                             </p>}
                           </>
                        )}
                      </div>}
                      {message.queries.length > 0 && <details className="gc-research-activity">
                        <summary><span className="gc-activity-pulse" /> Research activity <span className="gc-activity-count">{message.queries.length} {message.queries.length === 1 ? 'query' : 'queries'}</span><ChevronDown size={14} className="gc-details-chevron" /></summary>
                        <div className="gc-query-list">{message.queries.map((query, index) => <div className="gc-query-row" key={`${query}-${index}`}><Search size={13} /><span>{query}</span></div>)}</div>
                      </details>}
                      <MessageSources sources={message.sources} />
                      {transport && selectedId && message.content && (!message.status || message.status === 'complete') && (
                        <div className="gc-answer-actions">
                          <AnswerTools key={selectedId} transport={transport} threadId={selectedId} message={message}
                            capabilities={capabilities} disabled={busy} onError={handleToolError}
                            onSaveArtifact={project && !detail?.temporary ? async (name, blob) => {
                              await workspace.current?.addArtifact(name, blob)
                            } : undefined} />
                          {!detail?.temporary && <button className="gc-inline-button" type="button" disabled={busy}
                            onClick={() => openInCanvas(message.content)}><Blocks size={13} /> Canvas</button>}
                          {detail?.saved && <button className="gc-inline-button" type="button" disabled={busy}
                            onClick={() => void branchFrom(index, false)}><GitBranch size={13} /> Branch</button>}
                        </div>
                      )}
                    </div>
                  </article>
                ))}
              </div>
            )}
          </section>

          <div className="gc-visually-hidden" role="status" aria-live="polite">{responseComplete ? 'Response complete.' : ''}</div>
          <div className="gc-composer-zone">
            {pendingRetry && !error && <div className="gc-context-line" role="status">
              This turn may have reached the server. Retry it to safely continue.
              <button type="button" disabled={busy} onClick={() => void retryUncertainTurn()}>Retry</button>
            </div>}
            {config?.chatQuotas && messages.length >= config.chatQuotas.messages - 10 && (
              <div className="gc-context-line" role="status">
                {Math.max(0, Math.floor((config.chatQuotas.messages - messages.length) / 2))} replies left in this chat.
                Start a new conversation to continue.
              </div>
            )}
            {detail?.temporary && <div className="gc-context-line" role="status">Temporary · No saved history · Ends with this session</div>}
            {currentThread?.saved === false && !currentThread.temporary && <div className="gc-context-line">
              {currentThread.expires_at
                ? `Expires ${new Date(currentThread.expires_at * 1000).toLocaleString()}.`
                : 'This older chat has a 24-hour limit.'} Save it in conversation options to keep it.
            </div>}
            {linked && project?.project_id !== linked && <div className="gc-context-line">
              <button type="button" onClick={() => setProjectId(linked)}>Return to linked project</button>
            </div>}
            {project && !detail?.temporary && <div className="gc-context-line">
              {(linked === projectId || !selectedId) ? <>
                <button type="button" onClick={() => toggleCanvas(true)} title={project.selected_paths.join(', ')}>
                  Project · {project.selected_paths.length} selected {project.selected_paths.length === 1 ? 'file' : 'files'}
                  {project.instructions && ' + instructions'} · {project.revision_id.slice(0, 8)}
                </button>
                {selection && <button type="button" onClick={() => setSelection(null)}>
                  {selection.path} · lines {selection.startLine}–{selection.endLine} <X size={13} aria-label="Remove selection" />
                </button>}
              </> : <span>Project files stay out of this chat until you link it in conversation options.</span>}
            </div>}
            {uploadStatus && <div role="status" className="gc-context-line">{uploadStatus}</div>}
            {failedUploads.map((file, index) => <div key={index} className="gc-context-line">
              <span>Couldn’t read {file.name}</span>
              <button type="button" disabled={busy} onClick={() => void addFiles([file])}>Retry</button>
              <button type="button" onClick={() => setFailedUploads((items) => items.filter((item) => item !== file))}>Dismiss</button>
            </div>)}
            {pendingPlan && (
              <section ref={planPanel} className="gc-plan-panel" aria-label="Research plan" tabIndex={-1}>
                <div className="gc-plan-heading"><div className="gc-plan-icon"><Search size={16} /></div><div><strong>Review the research plan</strong><span>Edit the scope before the search begins.</span></div><button className="gc-icon-button" type="button" aria-label="Discard plan" onClick={() => {
                  setPendingPlan(null)
                  requestAnimationFrame(() => composer.current?.focus())
                }}><X size={17} /></button></div>
                <textarea aria-label="Edit research plan" value={pendingPlan.plan} onChange={(event) => setPendingPlan({ ...pendingPlan, plan: event.target.value })} rows={4} />
                {pendingPlan.screening && <p className="gc-plan-screening" role="status" aria-live="polite">
                  Plan screening · {pendingPlan.screening.changed} changed · {pendingPlan.screening.dropped} removed. Removed text is not shown.
                </p>}
                {(!config?.web_available || mode !== 'deep' || !pendingPlan.plan.trim()) && <p id="gc-plan-start-reason" className="gc-context-line" role="status" aria-live="polite">
                  {!config?.web_available ? 'Web research is unavailable right now. Keep this plan and try again when it returns.'
                    : mode !== 'deep' ? 'Choose Deep research to start this plan.' : 'Add a search step to start this plan.'}
                </p>}
                <div className="gc-plan-actions"><span>Only focused search queries leave this workspace.</span><button type="button" className="gc-plan-start" disabled={!config?.web_available || mode !== 'deep' || !pendingPlan.plan.trim()}
                  aria-describedby={!config?.web_available || mode !== 'deep' || !pendingPlan.plan.trim() ? 'gc-plan-start-reason' : undefined} onClick={() => {
                  void runTurn(pendingPlan.threadId, pendingPlan.message, 'deep', pendingPlan.plan)
                }}><Search size={15} /> Start research</button></div>
              </section>
            )}

            {files.length > 0 && <div className="gc-file-tray" aria-label="Attachments">
              {files.map((file) => <div className="gc-file-chip" key={file.id}><FileText size={14} />
                {transport ? <button className="gc-inspect-file" type="button" title={file.name} onClick={() => setInspecting(file)}>{file.name}</button>
                  : <span title={file.name}>{file.name}</span>}
                <button type="button" aria-label={`Remove ${file.name}`} onClick={() => void removeFile(file)} disabled={busy || !!pendingRetry}><X size={13} /></button></div>)}
            </div>}

            <form className={`gc-composer${sending ? ' is-sending' : ''}`} onSubmit={(event) => void submitMessage(event)}>
              <textarea
                ref={composer}
                className="gc-composer-textarea"
                aria-label="Message General Chat"
                placeholder={pendingPlan ? 'Ready to start the research…' : 'Ask anything, or attach a file to start…'}
                value={draft}
                onPaste={(event) => {
                  if (event.clipboardData.files.length) {
                    event.preventDefault()
                    void addFiles(event.clipboardData.files)
                  }
                }}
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
                <button className="gc-tool-button" type="button" onClick={() => fileInput.current?.click()} disabled={uploading || sending || planning || !!pendingRetry || !config} aria-label="Attach files">
                    {uploading ? <span className="gc-mini-loader" /> : <Paperclip size={16} />}<span>{uploading ? 'Adding…' : 'Attach files'}</span>
                  </button>
                  {transport && <MediaComposer transport={transport} capabilities={capabilities} disabled={!config || busy || !!pendingRetry}
                    threadId={selectedId} ensureThread={ensureThread} onDraft={addToDraft}
                    onFile={addAttachment} onError={handleToolError} />}
                  <span className="gc-tool-divider" />
                  <label className="gc-mode-control"><Globe2 size={15} aria-hidden="true" /><span className="gc-visually-hidden">Web research mode</span>
                    <select aria-label="Web research mode" value={mode} onChange={(event) => void changeMode(event.target.value as GeneralMode)}
                      disabled={!config || loading || loadingThread || savingMode || ((sending || planning) && mode === 'off')}>
                      <option value="auto" disabled={!config?.web_available || sending || planning}>Web · Auto</option>
                      <option value="off">Web off</option>
                      <option value="deep" disabled={!config?.web_available || sending || planning}>Deep research</option>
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
              <span>{config?.web_available && mode !== 'off' ? 'Public searches can use topics from this chat and its files. Files stay local.' : embedded ? 'The local model receives messages and selected files.' : 'Your attachments stay in this conversation.'}</span>
              <span className="gc-footnote-dot">·</span><span>General Chat has no access to vaults or memory.</span>
            </div>
            {config && !config.web_available && <div className="gc-web-unavailable"><Globe2 size={14} /> Web research is currently unavailable.</div>}
          </div>
        </div>
      </Main>
        {transport && config && rail && <Workspace ref={workspace} transport={transport} railContainer={rail} workspaceQuotas={config.workspaceQuotas}
        open={canvasOpen && !detail?.temporary} onOpenChange={toggleCanvas} projectId={projectId}
        onProjectChange={(id) => {
          setProjectId(id)
          setSelection(null)
          setPendingPlan(null)
          if (!id) setCanvasOpen(false)
        }}
        onProjectDeleted={(deletedId) => {
          if (sessionExpiredRef.current) return
          continueSelection.current = null
          setThreads((items) => items.map((item) => item.project_id === deletedId
            ? { ...item, project_id: null } : item))
          setDetail((current) => current?.project_id === deletedId
            ? { ...current, project_id: null } : current)
          setSnapshot((current) => current?.project_id === deletedId ? null : current)
        }}
        onSnapshot={setSnapshot} onSessionError={handleToolError}
        onUseSelection={(item) => {
          if (detail?.temporary || (selectedId && linked !== projectId)) {
            setError('Link this chat to the project in conversation options or start a new chat in the project.')
            return
          }
          setSelection(item)
          setPendingPlan(null)
          if (mobileViewport) toggleCanvas(false)
          requestAnimationFrame(() => composer.current?.focus())
        }}
        renderTools={(saved, activePath, onRevisionChanged) => (
          <RunPanel key={saved.project_id} transport={transport} snapshot={saved} activePath={activePath}
            model={model} onRevisionChanged={onRevisionChanged}
            onSessionError={handleToolError} onRepair={(prompt) => {
              if (selectedId && linked !== saved.project_id) {
                setError('Link this conversation to the project before requesting a repair.')
                return
              }
              void changeMode('off')
              addToDraft(prompt)
              if (mobileViewport) toggleCanvas(false)
            }} />
        )} />}
      {transport && inspecting && selectedId && <AttachmentViewer key={`${selectedId}-${inspecting.id}`}
        transport={transport} threadId={selectedId} file={inspecting} capabilities={capabilities}
        disabled={busy} onError={handleToolError} onClose={() => setInspecting(null)} onFile={addAttachment}
        onDraft={(text) => { void changeMode('off'); addToDraft(text) }}
        onImport={project && !detail?.temporary ? async (path) => {
          await workspace.current?.importAttachment(selectedId, inspecting.id, path)
          setInspecting(null)
        } : undefined} />}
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

function isNonNegativeSafeInteger(value: unknown): value is number {
  return Number.isSafeInteger(value) && (value as number) >= 0
}
