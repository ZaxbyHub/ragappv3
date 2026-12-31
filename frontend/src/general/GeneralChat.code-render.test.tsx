import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatContent } from './ChatContent'
import { GeneralChat } from './GeneralChat'
import type { GeneralChatClient, GeneralSource, GeneralThread } from './types'

const thread: GeneralThread = {
  id: 'renderer-thread',
  title: 'Renderer test',
  mode: 'off',
  updated_at: 1_800_000_000,
}

function clientFor(content: string, sources: GeneralSource[] = []): GeneralChatClient {
  return {
    getConfig: vi.fn().mockResolvedValue({ models: ['local-llama'], web_available: true }),
    listThreads: vi.fn().mockResolvedValue([thread]),
    createThread: vi.fn().mockResolvedValue(thread),
    getThread: vi.fn().mockResolvedValue({
      ...thread,
      messages: [{ role: 'assistant', content, sources, queries: [] }],
      files: [],
    }),
    deleteThread: vi.fn().mockResolvedValue(undefined),
    uploadFile: vi.fn().mockResolvedValue({ id: 1, name: 'test.txt' }),
    deleteFile: vi.fn().mockResolvedValue(undefined),
    plan: vi.fn().mockResolvedValue({ plan: '' }),
    turn: vi.fn().mockResolvedValue(undefined),
  }
}

function renderAnswer(content: string, sources: GeneralSource[] = []) {
  return render(<GeneralChat api={clientFor(content, sources)} embedded />)
}

function readBlobAsText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result ?? ''))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
}

const sources: GeneralSource[] = [
  { id: 1, title: 'First source', url: 'https://example.com/source-1' },
  { id: 99, title: 'Ninety ninth source', url: 'https://docs.example.org/source-99' },
]

describe('General Chat Markdown and code blocks', () => {
  afterEach(() => vi.restoreAllMocks())

  it('keeps numeric markers inert when a message has no sources', async () => {
    renderAnswer('This answer has no citation target: [1] or [99].')

    expect(await screen.findByText('This answer has no citation target: [1] or [99].')).toBeInTheDocument()
    expect(screen.queryAllByRole('link')).toHaveLength(0)
  })

  it('links only prose citations and leaves code, links, escaped markers, indexes, arrays, and math literal', async () => {
    const content = [
      'Prose cites [1] and [99], while [88] has no source.',
      'An index items[1], array [1, 99], inline `items[1] [99]`, escaped \\[1], and math $[99]$ plus \\([99]\\) stay literal.',
      '[1, 99] is a pair; [guide](https://example.com/source-1) is already a link.',
      '',
      '| Fact | Source |',
      '| --- | --- |',
      '| Example | [99] |',
      '',
      '```javascript',
      'const ids = [1, 99]',
      'console.log("[1] [99]")',
      '```',
    ].join('\n')
    renderAnswer(content, sources)

    const sourceOneLinks = await screen.findAllByRole('link', { name: '1' })
    const sourceNinetyNineLinks = screen.getAllByRole('link', { name: '99' })
    expect(sourceOneLinks).toHaveLength(1)
    expect(sourceNinetyNineLinks).toHaveLength(2) // prose citation and table cell
    expect(sourceOneLinks[0]).toHaveAttribute('href', sources[0].url)
    expect(screen.getByRole('link', { name: 'guide' })).toHaveAttribute('href', sources[0].url)

    const code = screen.getByText(/const ids = \[1, 99\]/).closest('code')
    expect(code).not.toBeNull()
    expect(within(code as HTMLElement).queryByRole('link')).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: '88' })).not.toBeInTheDocument()
    expect(document.querySelector('.gc-markdown')).toHaveTextContent(/items\[1\].*array \[1, 99\].*items\[1\] \[99\].*math \$\[99\]\$/)
  })

  it('keeps escapes, prices and math separate from neighboring prose citations', () => {
    const content = String.raw`An escaped \[1] costs $4. See [1]. Use \([99]\) and \[a = [99]\].`
    render(<ChatContent content={content} sources={sources} />)
    expect(screen.getAllByRole('link')).toHaveLength(1)
    expect(screen.getByRole('link', { name: '1' })).toHaveAttribute('href', sources[0].url)
    expect(document.querySelector('.gc-markdown')).toHaveTextContent('An escaped [1] costs $4.')
    expect(document.querySelector('.gc-markdown')).toHaveTextContent('Use ([99]) and [a = [99]].')
  })

  it('copies and downloads the same code string without trimming its final whitespace', async () => {
    const rawCode = 'print("[1] [99]")  \n\n'
    const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })

    const originalCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL')
    const originalRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL')
    const createObjectURL = vi.fn((_blob: Blob) => 'blob:code-block')
    const revokeObjectURL = vi.fn()
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: createObjectURL })
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: revokeObjectURL })

    let downloadedName = ''
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloadedName = this.download
    })

    try {
      renderAnswer(`\`\`\`python\n${rawCode}\`\`\``, [sources[0]])
      fireEvent.click(await screen.findByRole('button', { name: 'Copy code' }))
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(rawCode))
      expect(await screen.findByText('Code copied.')).toHaveAttribute('role', 'status')

      fireEvent.click(screen.getByRole('button', { name: 'Download code' }))
      expect(createObjectURL).toHaveBeenCalledTimes(1)
      const downloadedBlob = createObjectURL.mock.calls[0][0]
      expect(downloadedBlob).toBeInstanceOf(Blob)
      expect(await readBlobAsText(downloadedBlob)).toBe(rawCode)
      expect(downloadedName).toBe('code.py')
      await waitFor(() => expect(revokeObjectURL).toHaveBeenCalledWith('blob:code-block'))
      expect(click).toHaveBeenCalledTimes(1)
    } finally {
      if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
      else Reflect.deleteProperty(navigator, 'clipboard')
      if (originalCreate) Object.defineProperty(URL, 'createObjectURL', originalCreate)
      else Reflect.deleteProperty(URL, 'createObjectURL')
      if (originalRevoke) Object.defineProperty(URL, 'revokeObjectURL', originalRevoke)
      else Reflect.deleteProperty(URL, 'revokeObjectURL')
    }
  })

  it('uses a fixed safe PowerShell extension for downloads', async () => {
    const originalCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL')
    const originalRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL')
    Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: vi.fn(() => 'blob:powershell') })
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: vi.fn() })
    let downloadedName = ''
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloadedName = this.download
    })

    try {
      renderAnswer('~~~powershell\nWrite-Output "[1] [99]"\n~~~', sources)
      fireEvent.click(await screen.findByRole('button', { name: 'Download code' }))
      expect(downloadedName).toBe('code.ps1')
      expect(screen.queryByRole('link', { name: '1' })).not.toBeInTheDocument()
      expect(screen.queryByRole('link', { name: '99' })).not.toBeInTheDocument()
    } finally {
      if (originalCreate) Object.defineProperty(URL, 'createObjectURL', originalCreate)
      else Reflect.deleteProperty(URL, 'createObjectURL')
      if (originalRevoke) Object.defineProperty(URL, 'revokeObjectURL', originalRevoke)
      else Reflect.deleteProperty(URL, 'revokeObjectURL')
    }
  })

  it('keeps unfamiliar and unspecified fence labels fully copyable and downloadable', async () => {
    const rawCode = 'echo "[1] [99]"  \r\n\r\n'
    const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    const originalCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL')
    const originalRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL')
    const downloadBlobs: Blob[] = []
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      value: vi.fn((blob: Blob) => {
        downloadBlobs.push(blob)
        return `blob:unclassified-${downloadBlobs.length}`
      }),
    })
    Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: vi.fn() })
    const downloadedNames: string[] = []
    const renderedCode: string[] = []
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      downloadedNames.push(this.download)
    })

    try {
      for (const markdown of [
        `~~~unlisted-fence\n${rawCode}~~~`,
        `~~~\n${rawCode}~~~`,
      ]) {
        const view = renderAnswer(markdown, sources)
        fireEvent.click(await screen.findByRole('button', { name: 'Copy code' }))
        await waitFor(() => expect(writeText).toHaveBeenCalledWith(rawCode))
        renderedCode.push(document.querySelector('.gc-markdown pre code')?.textContent ?? '')
        fireEvent.click(screen.getByRole('button', { name: 'Download code' }))
        view.unmount()
      }

      expect(renderedCode[0]).toBe(renderedCode[1])
      expect(renderedCode[0]).toContain('echo "[1] [99]"')
      expect(downloadBlobs).toHaveLength(2)
      expect(await Promise.all(downloadBlobs.map(readBlobAsText))).toEqual([rawCode, rawCode])
      expect(downloadedNames).toEqual(['code.txt', 'code.txt'])
    } finally {
      if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
      else Reflect.deleteProperty(navigator, 'clipboard')
      if (originalCreate) Object.defineProperty(URL, 'createObjectURL', originalCreate)
      else Reflect.deleteProperty(URL, 'createObjectURL')
      if (originalRevoke) Object.defineProperty(URL, 'revokeObjectURL', originalRevoke)
      else Reflect.deleteProperty(URL, 'revokeObjectURL')
    }
  })

  it('uses the parsed code text for copy when Markdown uses an indented block', async () => {
    const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    try {
      renderAnswer('    print("indented [1]")\n')
      const code = await screen.findByText(/print\("indented \[1\]"\)/)
      const expectedCode = code.closest('code')?.textContent ?? ''
      fireEvent.click(screen.getByRole('button', { name: 'Copy code' }))
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(expectedCode))
    } finally {
      if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
      else Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  it('reports clipboard failures with an accessible status', async () => {
    const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockRejectedValue(new Error('clipboard denied')) },
    })
    try {
      renderAnswer('```text\nhello\n```')
      fireEvent.click(await screen.findByRole('button', { name: 'Copy code' }))
      expect(await screen.findByText('Could not copy code. Try downloading it instead.')).toHaveAttribute('role', 'status')
    } finally {
      if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
      else Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  it('keeps an open fence pending during generation and allows partial recovery after interruption', async () => {
    const content = '```example\nreturn items[1]'
    const view = render(<ChatContent content={content} sources={sources} streaming />)

    expect(await screen.findByText('This code block is still being written.')).toHaveAttribute('role', 'status')
    expect(screen.getByRole('button', { name: 'Copy code' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Download code' })).toBeDisabled()
    expect(screen.queryByRole('link', { name: '1' })).not.toBeInTheDocument()
    view.rerender(<ChatContent content={content} sources={sources} />)
    expect(screen.getByText(/incomplete code block/i)).toBeInTheDocument()
    expect(screen.queryByText(/still being written/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Copy partial code' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Download partial text' })).toBeEnabled()
    expect(document.querySelector('pre code')?.textContent).toBe('return items[1]')
  })

  it('preserves a literal quote-prefixed fence inside unfinished top-level code', () => {
    render(<ChatContent content={'~~~custom\nvalue[0]\n> ~~~'} sources={sources} />)
    expect(screen.getByRole('button', { name: 'Copy partial code' })).toBeEnabled()
    expect(document.querySelector('pre code')?.textContent).toBe('value[0]\n> ~~~')
  })

  it('keeps earlier complete code actions enabled while the final fence is unfinished', async () => {
    const content = '```js\nconst ready = true\n```\n\n```js\nconst pending ='
    render(<ChatContent content={content} sources={[]} streaming />)

    const copyButtons = await screen.findAllByRole('button', { name: 'Copy code' })
    expect(copyButtons).toHaveLength(2)
    expect(copyButtons[0]).toBeEnabled()
    expect(copyButtons[1]).toBeDisabled()
  })

  it.each([
    ['- ```F#\r\n  let a = values[1]  \r\n  \r\n  ```', 'F#'],
    ['> ~~~hypothetical\r\n> let a = values[1]  \r\n> \r\n> ~~~', 'hypothetical'],
  ])('keeps nested blocks and their line endings intact with %s', (content, language) => {
    render(<ChatContent content={content} sources={sources} />)
    expect(screen.getByRole('button', { name: 'Copy code' })).toBeEnabled()
    expect(screen.getByText(language)).toBeVisible()
    expect(document.querySelector('pre code')?.textContent).toBe('let a = values[1]  \r\n\r\n')
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
  })
})
