export type GeneralMode = 'auto' | 'off' | 'deep'

export interface GeneralConfig {
  models: string[]
  web_available: boolean
  preference_key?: string
}

export interface GeneralThread {
  id: string
  title: string
  mode: string
  updated_at: number
}

export interface GeneralSource {
  id: number
  title: string
  url: string
}

export interface GeneralMessage {
  role: string
  content: string
  sources: GeneralSource[]
  queries: string[]
}

export interface GeneralFile {
  id: number
  name: string
}

export interface GeneralThreadDetails extends GeneralThread {
  messages: GeneralMessage[]
  files: GeneralFile[]
}

export type GeneralTurnEvent =
  | { type: 'progress'; text: string }
  | { type: 'query'; text: string }
  | { type: 'source'; id: number; title: string; url: string }
  | { type: 'warning'; text: string }
  | { type: 'delta'; text: string }
  | { type: 'error'; text: string; code?: 'access_revoked' | 'authorization_unavailable' }
  | { type: 'done' }

export interface GeneralChatClient {
  getConfig(signal?: AbortSignal): Promise<GeneralConfig>
  listThreads(signal?: AbortSignal): Promise<GeneralThread[]>
  createThread(signal?: AbortSignal): Promise<GeneralThread>
  getThread(id: string, signal?: AbortSignal): Promise<GeneralThreadDetails>
  deleteThread(id: string, signal?: AbortSignal): Promise<void>
  setMode?(id: string, mode: GeneralMode): Promise<{ mode: GeneralMode }>
  uploadFile(id: string, file: File): Promise<GeneralFile>
  deleteFile(id: string, fileId: number): Promise<void>
  plan(id: string, message: string, model: string, signal?: AbortSignal): Promise<{ plan: string }>
  turn(
    id: string,
    input: { message: string; model: string; mode: GeneralMode; plan?: string },
    signal: AbortSignal,
    onEvent: (event: GeneralTurnEvent) => void,
  ): Promise<void>
}
