import type { WorkspaceTransport } from './workspaceApi'

export type GeneralMode = 'auto' | 'off' | 'deep'

export interface GeneralConfig {
  models: string[]
  web_available: boolean
  grant_expires_in_seconds?: number
  preference_key?: string
  web_off?: boolean
  limits?: GeneralChatQuotas & WorkspaceQuotas
}

export interface GeneralChatQuotas {
  threads: number
  messages: number
  attachments: number
  attachment_bytes: number
}

export interface WorkspaceQuotas {
  projects: number
  files_per_project: number
  project_bytes: number
  revisions_per_project: number
}

export type GeneralChatConfigView = Omit<GeneralConfig, 'limits'> & {
  chatQuotas?: GeneralChatQuotas
  workspaceQuotas?: WorkspaceQuotas
}

export interface GeneralThread {
  id: string
  title: string
  mode: string
  updated_at: number
  saved?: boolean
  pinned?: boolean
  project_id?: string | null
  temporary?: boolean
  expires_at?: number
}

export interface GeneralSource {
  id: number
  stable_id?: string
  title: string
  url: string
  published_at?: string
  retrieved_at?: string
  publisher?: string
  passage?: string
  location?: string
  updated_at?: string
  event_date?: string
  content_digest?: string
  source_group?: string
}

export type GeneralSegmentKind = 'prose' | 'code' | 'citation' | 'mixed'

export interface GeneralSegmentSpan {
  id: string
  kind: GeneralSegmentKind
  start: number
  end: number
  reference_id?: string
}

export interface GeneralClaimSpan {
  id: string
  start: number
  end: number
  source_ids: string[]
}

export interface GeneralSourceReference {
  id: string
  claim_id: string
  source_id: string
  start: number
  end: number
}

export interface GeneralSegmentIndex {
  version: 1
  message_id: string
  spans: GeneralSegmentSpan[]
  claims: GeneralClaimSpan[]
  references: GeneralSourceReference[]
}

export interface GeneralMessage {
  id?: number
  role: string
  content: string
  sources: GeneralSource[]
  queries: string[]
  segments?: GeneralSegmentIndex
  research_status?: GeneralResearchStatus
  warnings?: string[]
  incomplete?: boolean
  continue_available?: boolean
  continue_requires_selection?: boolean
}

export interface GeneralFile {
  id: number
  name: string
}

export interface GeneralThreadDetails extends GeneralThread {
  reconciled_turn?: { prompt: number; answer: number | null }
  messages: GeneralMessage[]
  files: GeneralFile[]
}

export interface GeneralResearchStatus {
  type: 'research_status'
  code: string
  text: string
  changed?: number
  dropped?: number
  since?: string
  until?: string
  retryable?: boolean
}

export type GeneralTurnEvent = ({ seq?: number; turn_id?: string } & (
  | { type: 'progress'; text: string }
  | { type: 'query'; text: string }
  | ({ type: 'source' } & GeneralSource)
  | { type: 'warning'; text: string }
  | GeneralResearchStatus
  | { type: 'delta'; text: string }
  | { type: 'error'; text: string; code?: 'access_revoked' | 'authorization_unavailable' }
  | { type: 'incomplete'; reason: 'length'; message_id?: number }
  | { type: 'done'; segments?: GeneralSegmentIndex }
))

export interface GeneralPlanScreening {
  changed: number
  dropped: number
}

export interface GeneralPlanResult {
  plan: string
  screening?: GeneralPlanScreening
}

export interface ChatContext {
  project_revision?: string
  selected_paths?: string[]
  selection?: { path: string; startLine: number; endLine: number; text: string }
  timezone?: string
  as_of?: string
}

export interface ThreadOptions { project_id?: string; temporary?: boolean }
export interface ChatTurn extends ChatContext {
  message: string
  model: string
  mode: GeneralMode
  plan?: string
  request_key?: string
  continue_from?: number
  after_event?: number
}

export interface GeneralChatClient {
  readonly workspace?: WorkspaceTransport
  /** The view owns all outstanding work on its scoped transport. */
  setViewActive?(active: boolean): void
  getConfig(signal?: AbortSignal): Promise<GeneralConfig>
  listThreads(signal?: AbortSignal): Promise<GeneralThread[]>
  createThread(signal?: AbortSignal, options?: ThreadOptions): Promise<GeneralThread>
  getThread(id: string, signal?: AbortSignal, reconcileKey?: string): Promise<GeneralThreadDetails>
  deleteThread(id: string, signal?: AbortSignal): Promise<void>
  setMode?(id: string, mode: GeneralMode): Promise<{ mode: GeneralMode }>
  uploadFile(id: string, file: File): Promise<GeneralFile>
  deleteFile(id: string, fileId: number): Promise<void>
  plan(id: string, message: string, model: string, signal?: AbortSignal, context?: ChatContext): Promise<GeneralPlanResult>
  turn(
    id: string,
    input: ChatTurn,
    signal: AbortSignal,
    onEvent: (event: GeneralTurnEvent) => void,
  ): Promise<void>
}
