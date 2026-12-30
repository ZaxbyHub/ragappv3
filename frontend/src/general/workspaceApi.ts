import { diffLines } from 'diff'

export interface WorkspaceTransport {
  request<T>(path: string, init?: RequestInit): Promise<T>
  download(path: string, init?: RequestInit): Promise<Blob>
}

export interface ProjectSummary { id: string; name: string; head: string; created_at?: number }
export interface ProjectFile { path: string; media_type: string; size: number; sha256: string; content_base64: string }
export interface ProjectSnapshot {
  project_id: string
  revision_id: string
  parent: string | null
  head: string
  manifest_digest: string
  instructions: string
  selected_paths: string[]
  files: ProjectFile[]
}
export interface ProjectRevision { id: string; parent: string | null; digest: string; created_at: number }
export interface SelectionContext { path: string; startLine: number; endLine: number; text: string }

export interface WorkspaceDiffLine {
  kind: 'context' | 'added' | 'removed'
  beforeLine?: number
  afterLine?: number
  text: string
}

export type WorkspaceDiffResult =
  | { status: 'unchanged'; lines: []; lineEndingsDiffer: boolean; finalNewlineDiffers: boolean }
  | { status: 'too-large'; lines: [] }
  | { status: 'ready'; lines: WorkspaceDiffLine[]; lineEndingsDiffer: boolean; finalNewlineDiffers: boolean }

const MAX_DIFF_CHARACTERS = 250_000
const MAX_DIFF_LINES = 2_000
const MAX_DIFF_ROWS = 2_400

function normalizeNewlines(text: string): string {
  return text.replace(/\r\n?/g, '\n')
}

function diffPartLines(value: string): string[] {
  if (!value) return []
  const lines = value.split('\n')
  if (value.endsWith('\n')) lines.pop()
  return lines
}

function rawLines(text: string): string[] {
  const lines: string[] = []
  let start = 0
  for (let index = 0; index < text.length; index += 1) {
    const character = text[index]
    if (character === '\n') {
      lines.push(text.slice(start, index + 1))
      start = index + 1
    } else if (character === '\r') {
      const end = text[index + 1] === '\n' ? index + 2 : index + 1
      lines.push(text.slice(start, end))
      start = end
      if (end === index + 2) index += 1
    }
  }
  if (start < text.length) lines.push(text.slice(start))
  return lines
}

function lineEnding(text: string): string {
  return text.match(/\r\n|\r|\n/)?.[0] ?? '\n'
}

/** Apply textarea edits while retaining untouched source line terminators byte-for-byte. */
export function applyTextEditPreservingNewlines(original: string, edited: string): string {
  const before = normalizeNewlines(original)
  const after = normalizeNewlines(edited)
  if (before === after) return original

  const defaultEnding = lineEnding(original)
  if (before.length > MAX_DIFF_CHARACTERS || after.length > MAX_DIFF_CHARACTERS ||
    before.split('\n').length > MAX_DIFF_LINES || after.split('\n').length > MAX_DIFF_LINES) {
    return after.replace(/\n/g, defaultEnding)
  }

  const sourceLines = rawLines(original)
  let sourceIndex = 0
  let output = ''

  for (const part of diffLines(before, after)) {
    const lines = diffPartLines(part.value)
    if (part.removed) {
      sourceIndex += lines.length
    } else if (part.added) {
      output += lines.map((line, index) => {
        const hasTerminator = index < lines.length - 1 || part.value.endsWith('\n')
        return line + (hasTerminator ? defaultEnding : '')
      }).join('')
    } else {
      for (let index = 0; index < lines.length; index += 1) {
        output += sourceLines[sourceIndex] ?? `${lines[index]}${index < lines.length - 1 ? defaultEnding : ''}`
        sourceIndex += 1
      }
    }
  }
  return output
}

/** Build a small, line-numbered diff. Oversized files are intentionally not diffed. */
export function createWorkspaceDiff(beforeText: string, afterText: string): WorkspaceDiffResult {
  const before = normalizeNewlines(beforeText)
  const after = normalizeNewlines(afterText)
  if (before === after) {
    return {
      status: 'unchanged',
      lines: [],
      lineEndingsDiffer: lineEnding(beforeText) !== lineEnding(afterText),
      finalNewlineDiffers: beforeText.endsWith('\n') !== afterText.endsWith('\n'),
    }
  }
  if (before.length > MAX_DIFF_CHARACTERS || after.length > MAX_DIFF_CHARACTERS) return { status: 'too-large', lines: [] }
  if (before.split('\n').length > MAX_DIFF_LINES || after.split('\n').length > MAX_DIFF_LINES) return { status: 'too-large', lines: [] }

  const lines: WorkspaceDiffLine[] = []
  let beforeLine = 1
  let afterLine = 1
  for (const part of diffLines(before, after)) {
    const values = diffPartLines(part.value)
    for (const text of values) {
      if (part.removed) {
        lines.push({ kind: 'removed', beforeLine, text })
        beforeLine += 1
      } else if (part.added) {
        lines.push({ kind: 'added', afterLine, text })
        afterLine += 1
      } else {
        lines.push({ kind: 'context', beforeLine, afterLine, text })
        beforeLine += 1
        afterLine += 1
      }
      if (lines.length > MAX_DIFF_ROWS) return { status: 'too-large', lines: [] }
    }
  }

  return {
    status: 'ready',
    lines,
    lineEndingsDiffer: lineEnding(beforeText) !== lineEnding(afterText),
    finalNewlineDiffers: beforeText.endsWith('\n') !== afterText.endsWith('\n'),
  }
}

export function encodeText(text: string): string {
  return bytesToBase64(new TextEncoder().encode(text))
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = ''
  for (let index = 0; index < bytes.length; index += 8192) {
    binary += String.fromCharCode(...bytes.subarray(index, index + 8192))
  }
  return btoa(binary)
}

export function base64ToBytes(value: string): Uint8Array {
  const binary = atob(value)
  return Uint8Array.from(binary, (character) => character.charCodeAt(0))
}

export function decodeText(value: string): string | null {
  try {
    const bytes = base64ToBytes(value)
    if (bytes.includes(0)) return null
    return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes)
  } catch {
    return null
  }
}

export function post(body: unknown): RequestInit {
  return { method: 'POST', body: JSON.stringify(body) }
}

export function revisionKey(): string {
  return crypto.randomUUID()
}
