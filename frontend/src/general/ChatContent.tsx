import { createContext, isValidElement, useContext, useState, type ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import type { GeneralSegmentIndex, GeneralSource, GeneralSourceReference } from './types'

interface MarkdownPosition {
  start?: { offset?: number }
  end?: { offset?: number }
}

interface MarkdownNode {
  type: string
  value?: string
  url?: string
  children?: MarkdownNode[]
  position?: MarkdownPosition
}

interface SourceRange {
  start: number
  end: number
}

interface MarkdownRenderContextValue {
  source: string
  verifiedUrls: Set<string>
  streaming: boolean
  onOpenCode?: (code: string, name: string) => void
}

const MarkdownRenderContext = createContext<MarkdownRenderContextValue>({
  source: '',
  verifiedUrls: new Set(),
  streaming: false,
})

const PROTECTED_MARKDOWN_TYPES = new Set([
  'code', 'inlineCode', 'html', 'link', 'linkReference', 'image', 'imageReference',
  'definition', 'math', 'inlineMath', 'footnoteDefinition', 'footnoteReference',
])

export function validWebUrl(value: string): string | null {
  try {
    const url = new URL(value)
    return (url.protocol === 'https:' || url.protocol === 'http:') &&
      !url.username && !url.password && url.hostname !== window.location.hostname ? url.href : null
  } catch {
    return null
  }
}

function isEscapedAt(source: string, offset: number): boolean {
  let slashes = 0
  for (let index = offset - 1; index >= 0 && source[index] === '\\'; index -= 1) slashes += 1
  return slashes % 2 === 1
}

function runLength(source: string, offset: number, character: string): number {
  let end = offset
  while (end < source.length && source[end] === character) end += 1
  return end - offset
}

function protectedInlineRanges(source: string): SourceRange[] {
  const ranges: SourceRange[] = []
  let active: { start: number; kind: 'ticks' | 'dollars' | 'math'; length: number; closing?: string } | null = null
  // An unmatched currency sign or Markdown escape must not swallow a later
  // formula. Check the last possible close once, not on every opener.
  const lastDollar = source.lastIndexOf('$')
  const lastSingleClose = source.lastIndexOf('\\)')
  const lastBlockClose = source.lastIndexOf('\\]')

  for (let index = 0; index < source.length;) {
    if (active?.kind === 'ticks') {
      if (source[index] === '`' && !isEscapedAt(source, index)) {
        const length = runLength(source, index, '`')
        if (length === active.length) {
          ranges.push({ start: active.start, end: index + length })
          active = null
        }
        index += length
      } else {
        index += 1
      }
      continue
    }

    if (active?.kind === 'dollars') {
      if (source[index] === '$' && !isEscapedAt(source, index)) {
        const length = runLength(source, index, '$')
        if (length === active.length) {
          ranges.push({ start: active.start, end: index + length })
          active = null
        }
        index += length
      } else {
        index += 1
      }
      continue
    }

    if (active?.kind === 'math') {
      if (active.closing && source.startsWith(active.closing, index) && !isEscapedAt(source, index)) {
        ranges.push({ start: active.start, end: index + active.closing.length })
        index += active.closing.length
        active = null
      } else {
        index += 1
      }
      continue
    }

    if (source[index] === '`' && !isEscapedAt(source, index)) {
      const length = runLength(source, index, '`')
      active = { start: index, kind: 'ticks', length }
      index += length
      continue
    }

    if (source[index] === '$' && !isEscapedAt(source, index)) {
      const length = runLength(source, index, '$')
      if (length <= 2 && index + length <= lastDollar) active = { start: index, kind: 'dollars', length }
      index += length
      continue
    }

    if (index < lastBlockClose && source.startsWith('\\[', index) && !isEscapedAt(source, index) &&
        !/^\\\[\d+\]/.test(source.slice(index, index + 24))) {
      active = { start: index, kind: 'math', length: 2, closing: '\\]' }
      index += 2
      continue
    }
    if (index < lastSingleClose && source.startsWith('\\(', index) && !isEscapedAt(source, index)) {
      active = { start: index, kind: 'math', length: 2, closing: '\\)' }
      index += 2
      continue
    }

    index += 1
  }

  if (active?.kind === 'ticks') ranges.push({ start: active.start, end: source.length })
  return ranges
}

function isInsideRange(offset: number, ranges: SourceRange[]): boolean {
  let low = 0
  let high = ranges.length - 1
  while (low <= high) {
    const middle = Math.floor((low + high) / 2)
    const range = ranges[middle]
    if (offset < range.start) high = middle - 1
    else if (offset >= range.end) low = middle + 1
    else return true
  }
  return false
}

function citationHasProseBoundaries(value: string, start: number, end: number): boolean {
  const before = value[start - 1] ?? ''
  const after = value[end] ?? ''
  if (before && (/\w/.test(before) || '$?.[]'.includes(before))) return false
  if (after && (/\w/.test(after) || '$['.includes(after))) return false

  const prefix = value.slice(Math.max(0, start - 48), start)
  return !/(?:=|=>)\s*$/.test(prefix)
}

function citationTextNodes(
  node: MarkdownNode,
  source: string,
  sourceUrls: Map<number, string>,
  stableSourceUrls: Map<string, string>,
  storedReferences: Map<number, GeneralSourceReference> | null,
): MarkdownNode[] {
  const value = node.value ?? ''
  const startOffset = node.position?.start?.offset
  const endOffset = node.position?.end?.offset
  if (!value || startOffset === undefined || endOffset === undefined) return [node]

  const rawSource = source.slice(startOffset, endOffset)
  const protectedRanges = protectedInlineRanges(rawSource)
  let rawCursor = 0
  let valueCursor = 0
  let changed = false
  const result: MarkdownNode[] = []
  const markers = /\[(\d+)\]/g
  let match: RegExpExecArray | null
  while ((match = markers.exec(value)) !== null) {
    const marker = match[0]
    const valueIndex = match.index
    const rawIndex = rawSource.indexOf(marker, rawCursor)
    if (rawIndex < 0) break
    rawCursor = rawIndex + marker.length

    const stored = storedReferences?.get(startOffset + rawIndex)
    const url = storedReferences
      ? stored && stored.end === startOffset + rawIndex + marker.length
        ? stableSourceUrls.get(stored.source_id)
        : undefined
      : sourceUrls.get(Number(match[1]))
    if (!url || isEscapedAt(rawSource, rawIndex) || isInsideRange(rawIndex, protectedRanges)) continue
    if (!citationHasProseBoundaries(value, valueIndex, valueIndex + marker.length)) continue

    if (valueIndex > valueCursor) result.push({ type: 'text', value: value.slice(valueCursor, valueIndex) })
    result.push({ type: 'link', url, children: [{ type: 'text', value: match[1] }] })
    valueCursor = valueIndex + marker.length
    changed = true
  }

  if (!changed) return [node]
  if (valueCursor < value.length) result.push({ type: 'text', value: value.slice(valueCursor) })
  return result
}

function citationRemarkPlugin(
  source: string,
  sourceUrls: Map<number, string>,
  stableSourceUrls: Map<string, string>,
  storedReferences: Map<number, GeneralSourceReference> | null,
) {
  return () => (tree: unknown) => {
    const visit = (candidate: unknown): void => {
      if (!candidate || typeof candidate !== 'object') return
      const node = candidate as MarkdownNode
      if (PROTECTED_MARKDOWN_TYPES.has(node.type) || !node.children) return

      const children: MarkdownNode[] = []
      for (const child of node.children) {
        if (child.type === 'text') {
          children.push(...citationTextNodes(child, source, sourceUrls, stableSourceUrls, storedReferences))
        }
        else {
          visit(child)
          children.push(child)
        }
      }
      node.children = children
    }
    visit(tree)
  }
}

// These suffixes are download hints only. Every label uses the same renderer.
// Never let arbitrary model text choose an executable extension or a file path.
const CODE_EXTENSIONS = new Map<string, string>([
  ['bash', 'sh'], ['c', 'c'], ['c++', 'cpp'], ['csharp', 'cs'], ['css', 'css'], ['go', 'go'],
  ['html', 'html'], ['java', 'java'], ['javascript', 'js'], ['js', 'js'], ['json', 'json'],
  ['jsx', 'jsx'], ['kotlin', 'kt'], ['markdown', 'md'], ['md', 'md'], ['php', 'php'],
  ['plaintext', 'txt'], ['powershell', 'ps1'], ['py', 'py'], ['python', 'py'], ['ruby', 'rb'],
  ['rust', 'rs'], ['shell', 'sh'], ['sh', 'sh'], ['sql', 'sql'], ['swift', 'swift'],
  ['text', 'txt'], ['toml', 'toml'], ['ts', 'ts'], ['tsx', 'tsx'], ['typescript', 'ts'],
  ['yaml', 'yml'], ['yml', 'yml'],
])

function languageFromClassName(className?: string): string {
  return className?.match(/(?:^|\s)language-(\S{1,80})(?:\s|$)/)?.[1] ?? ''
}

function codeText(children: ReactNode): string {
  if (typeof children === 'string' || typeof children === 'number') return String(children)
  if (Array.isArray(children)) return children.map(codeText).join('')
  if (isValidElement(children)) return codeText((children.props as { children?: ReactNode }).children ?? '')
  return ''
}

// Use the parser's actual block boundaries, including inside lists and quotes.
// It has already removed Markdown indentation. Keep that payload, but take
// the exact line endings and final blank lines from the source, not HAST's
// synthetic final newline.
function sourceCodeForNode(source: string, position: MarkdownPosition | undefined, parsed: string) {
  const start = position?.start?.offset
  const end = position?.end?.offset
  if (start === undefined || end === undefined) return { code: parsed, unfinished: false }
  const block = source.slice(start, end)
  const opening = /^ {0,3}(`{3,}|~{3,})[^\r\n]*(?:\r\n?|\n|$)/.exec(block)
  if (!opening) return { code: parsed, unfinished: false } // Indented code.
  const body = block.slice(opening[0].length)
  const last = Math.max(body.lastIndexOf('\n'), body.lastIndexOf('\r')) + 1
  const closing = /^[ \t>]*(`+|~+)[ \t]*$/.exec(body.slice(last))
  const rendered = parsed.split(/\r\n?|\n/)
  // A final line like "> ~~~" closes a quoted block, but is literal text
  // in a top-level block. Only remove it if Markdown did too.
  const closed = !!closing && closing[1].startsWith(opening[1]) &&
    !rendered[(body.match(/\r\n?|\n/g) ?? []).length]?.includes(closing[1])
  const payload = closed ? body.slice(0, last) : body
  let line = 0
  const code = payload.replace(/([^\r\n]*)(\r\n?|\n|$)/g, (_, raw: string, ending: string) => {
    const content = rendered[line++]
    // A nested block contains list indentation or quote markers in the source.
    // Strip only a structural prefix the Markdown parser also removed.
    if (content !== undefined && raw.endsWith(content) &&
      /^[ \t>]*$/.test(raw.slice(0, raw.length - content.length))) return content + ending
    return raw + ending
  })
  return { code, unfinished: !closed }
}

function CodeBlock({ code, language, unfinished }: {
  code: string
  language: string
  unfinished: boolean
}) {
  const [feedback, setFeedback] = useState('')
  const { streaming, onOpenCode } = useContext(MarkdownRenderContext)
  const label = language || 'Code'
  const pending = unfinished && streaming
  const partial = unfinished && !streaming

  async function copyCode() {
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable')
      await navigator.clipboard.writeText(code)
      setFeedback('Code copied.')
    } catch {
      setFeedback('Could not copy code. Try downloading it instead.')
    }
  }

  function downloadCode() {
    let objectUrl: string | null = null
    let anchor: HTMLAnchorElement | null = null
    try {
      const extension = partial ? 'partial.txt' : CODE_EXTENSIONS.get(language.toLowerCase()) ?? 'txt'
      objectUrl = URL.createObjectURL(new Blob([code], { type: 'text/plain;charset=utf-8' }))
      anchor = document.createElement('a')
      anchor.href = objectUrl
      anchor.download = `code.${extension}`
      anchor.hidden = true
      document.body.append(anchor)
      anchor.click()
      setFeedback(`Download started as code.${extension}.`)
    } catch {
      setFeedback('Could not download this code. Please try again.')
    } finally {
      anchor?.remove()
      if (objectUrl) window.setTimeout(() => URL.revokeObjectURL(objectUrl as string), 0)
    }
  }

  return (
    <div className="gc-code-block">
      <div className="gc-code-toolbar">
        <span className="gc-code-language">{label}</span>
        <div className="gc-code-actions">
          <button className="gc-code-action" type="button" onClick={() => void copyCode()} disabled={pending}>
            {partial ? 'Copy partial code' : 'Copy code'}
          </button>
          <button className="gc-code-action" type="button" onClick={downloadCode} disabled={pending}>
            {partial ? 'Download partial text' : 'Download code'}
          </button>
          {onOpenCode && !unfinished && !streaming && (
            <button className="gc-code-action" type="button"
              onClick={() => onOpenCode(code, `code.${CODE_EXTENSIONS.get(language.toLowerCase()) ?? 'txt'}`)}>
              Open in canvas
            </button>
          )}
        </div>
      </div>
      <pre><code>{code}</code></pre>
      {partial && <span className="gc-code-feedback">Incomplete code block. The response ended before the closing fence.</span>}
      {pending ? (
        <span className="gc-code-feedback" role="status">This code block is still being written.</span>
      ) : feedback ? (
        <span className="gc-code-feedback" role="status">{feedback}</span>
      ) : null}
    </div>
  )
}

function MarkdownPre({ children, node }: { children?: ReactNode; node?: { position?: MarkdownPosition } }) {
  const { source } = useContext(MarkdownRenderContext)
  const codeChild = isValidElement(children) && children.type === 'code' ? children : null
  if (!codeChild) return <pre>{children}</pre>

  const codeProps = codeChild.props as { children?: ReactNode; className?: string }
  const language = languageFromClassName(codeProps.className)
  const parsedCode = codeText(codeProps.children ?? '')
  const sourceCode = sourceCodeForNode(source, node?.position, parsedCode)
  return <CodeBlock code={sourceCode.code} language={language} unfinished={sourceCode.unfinished} />
}

function MarkdownAnchor({ href, children }: { href?: string; children?: ReactNode }) {
  const { verifiedUrls } = useContext(MarkdownRenderContext)
  const safeHref = href ? validWebUrl(href) : null
  return safeHref && verifiedUrls.has(safeHref)
    ? <a href={safeHref} target="_blank" rel="noreferrer noopener">{children}</a>
    : <>{children}</>
}

function MarkdownImage({ alt }: { alt?: string }) {
  return <span className="gc-image-omitted">{alt ? `[Image omitted: ${alt}]` : '[Image omitted]'}</span>
}

const MARKDOWN_COMPONENTS = { a: MarkdownAnchor, img: MarkdownImage, pre: MarkdownPre }

export function ChatContent({ content, sources, segments, streaming = false, onOpenCode }: {
  content: string
  sources: GeneralSource[]
  segments?: GeneralSegmentIndex
  streaming?: boolean
  onOpenCode?: (code: string, name: string) => void
}) {
  const sourceUrls = new Map<number, string>()
  const stableSourceUrls = new Map<string, string>()
  for (const source of sources) {
    const href = validWebUrl(source.url)
    if (href) {
      sourceUrls.set(source.id, href)
      if (source.stable_id) stableSourceUrls.set(source.stable_id, href)
    }
  }
  const storedReferences = segments?.version === 1
    ? new Map<number, GeneralSourceReference>(
      segments.references.map((reference): [number, GeneralSourceReference] => [reference.start, reference]),
    )
    : null
  const renderContext: MarkdownRenderContextValue = {
    source: content,
    verifiedUrls: new Set(sourceUrls.values()),
    streaming,
    onOpenCode,
  }

  return (
    <MarkdownRenderContext.Provider value={renderContext}>
      <div className="gc-markdown">
        <ReactMarkdown
          remarkPlugins={[remarkGfm, citationRemarkPlugin(content, sourceUrls, stableSourceUrls, storedReferences)]}
          components={MARKDOWN_COMPONENTS}
        >
          {content}
        </ReactMarkdown>
      </div>
    </MarkdownRenderContext.Provider>
  )
}
