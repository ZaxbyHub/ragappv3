import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { createRef } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { Workspace, type WorkspaceHandle } from './Workspace'
import { formatBytes } from './formatBytes'
import { applyTextEditPreservingNewlines, bytesToBase64, createWorkspaceDiff, decodeText } from './workspaceApi'
import type { ProjectSnapshot, WorkspaceTransport } from './workspaceApi'

const snapshot: ProjectSnapshot = {
  project_id: 'project', revision_id: 'revision', parent: null, head: 'revision', manifest_digest: 'digest',
  instructions: '', selected_paths: [],
  files: [{ path: 'notes.txt', media_type: 'text/plain', size: 5, sha256: 'hash', content_base64: 'aGVsbG8=' }],
}

function makeTransport(conflict = false, currentSnapshot = snapshot): WorkspaceTransport & { setSnapshot(value: ProjectSnapshot): void } {
  let latestSnapshot = currentSnapshot
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/projects') return [{ id: 'project', name: 'Research', head: 'revision' }]
    if (path === '/projects/project/revisions' && init?.method === 'POST') {
      if (conflict) throw Object.assign(new Error('Conflict'), { status: 409 })
      return { revision_id: 'revision' }
    }
    if (path === '/projects/project/revisions/older') {
      return {
        ...snapshot,
        revision_id: 'older',
        head: 'older',
        files: [{
          path: 'notes.txt',
          media_type: 'text/plain',
          size: 11,
          sha256: 'older-hash',
          content_base64: 'aGVsbG8Kd29ybGQ=',
        }],
      }
    }
    if (path === '/projects/project/revisions') {
      return [{ id: 'older', parent: null, digest: 'older-hash', created_at: 1 }]
    }
    if (path === '/projects/project') return latestSnapshot
    throw new Error(`Unexpected path ${path}`)
  })
  return { request: request as WorkspaceTransport['request'], download: vi.fn(), setSnapshot: value => { latestSnapshot = value } }
}

describe('Workspace', () => {
  it('saves edited bytes and explicitly selected context against the expected revision', async () => {
    const transport = makeTransport()
    render(<Workspace transport={transport} open onOpenChange={vi.fn()} projectId="project" onProjectChange={vi.fn()} onSnapshot={vi.fn()} onSessionError={vi.fn()} onUseSelection={vi.fn()} />)
    const editor = await screen.findByLabelText('Edit notes.txt')
    fireEvent.change(editor, { target: { value: 'hello again' } })
    fireEvent.click(screen.getByLabelText('Include in context'))
    fireEvent.click(screen.getByRole('button', { name: 'Save version' }))
    await waitFor(() => expect(transport.request).toHaveBeenCalledWith('/projects/project/revisions', expect.objectContaining({ method: 'POST' })))
    const calls = vi.mocked(transport.request).mock.calls
    const call = calls.find(([path, init]) => path === '/projects/project/revisions' && init?.method === 'POST')
    const body = JSON.parse(String(call?.[1]?.body)) as { expected_head: string; selected_paths: string[]; files: { content_base64: string }[] }
    expect(body.expected_head).toBe('revision')
    expect(body.selected_paths).toEqual(['notes.txt'])
    expect(atob(body.files[0].content_base64)).toBe('hello again')
  })

  it('keeps the draft visible after a concurrent write conflict', async () => {
    const transport = makeTransport(true)
    render(<Workspace transport={transport} open onOpenChange={vi.fn()} projectId="project" onProjectChange={vi.fn()} onSnapshot={vi.fn()} onSessionError={vi.fn()} onUseSelection={vi.fn()} />)
    const editor = await screen.findByLabelText('Edit notes.txt')
    fireEvent.change(editor, { target: { value: 'my changes' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save version' }))
    expect(await screen.findByText(/Your edits are still here/)).toBeTruthy()
    expect((editor as HTMLTextAreaElement).value).toBe('my changes')
  })

  it('preserves a dirty editor when an automatic repair revision refreshes the saved head', async () => {
    const transport = makeTransport()
    render(<Workspace
      transport={transport}
      open
      onOpenChange={vi.fn()}
      projectId="project"
      onProjectChange={vi.fn()}
      onSnapshot={vi.fn()}
      onSessionError={vi.fn()}
      onUseSelection={vi.fn()}
      renderTools={(_current, _path, onRevisionChanged) => <button type="button" onClick={() => { void onRevisionChanged('repair-head').catch(() => undefined) }}>Refresh repaired head</button>}
    />)
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    fireEvent.change(editor, { target: { value: 'unsaved editor text' } })
    transport.setSnapshot({
      ...snapshot,
      revision_id: 'repair-head',
      head: 'repair-head',
      files: [{ ...snapshot.files[0], content_base64: btoa('model repair text'), size: 17 }],
    })

    fireEvent.click(screen.getByRole('button', { name: 'Refresh repaired head' }))
    expect(await screen.findByText(/unsaved editor changes were preserved/)).toBeTruthy()
    expect(editor.value).toBe('unsaved editor text')
  })

  it('shows normalized text in the editor but saves the original CRLF convention', async () => {
    const crlfSnapshot: ProjectSnapshot = {
      ...snapshot,
      files: [{
        ...snapshot.files[0],
        size: new TextEncoder().encode('first\r\nsecond\r\n').length,
        content_base64: btoa('first\r\nsecond\r\n'),
      }],
    }
    const transport = makeTransport(false, crlfSnapshot)
    render(<Workspace transport={transport} open onOpenChange={vi.fn()} projectId="project" onProjectChange={vi.fn()} onSnapshot={vi.fn()} onSessionError={vi.fn()} onUseSelection={vi.fn()} />)
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement

    expect(editor.value).toBe('first\nsecond\n')
    fireEvent.change(editor, { target: { value: 'first\nchanged\n' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save version' }))
    await waitFor(() => expect(transport.request).toHaveBeenCalledWith('/projects/project/revisions', expect.objectContaining({ method: 'POST' })))
    const call = vi.mocked(transport.request).mock.calls.find(([path, init]) => path === '/projects/project/revisions' && init?.method === 'POST')
    const body = JSON.parse(String(call?.[1]?.body)) as { files: { content_base64: string }[] }
    expect(atob(body.files[0].content_base64)).toBe('first\r\nchanged\r\n')
  })

  it('places the project selector in the provided rail and passes only an explicit selection', async () => {
    const transport = makeTransport()
    const rail = document.createElement('aside')
    document.body.appendChild(rail)
    const onUseSelection = vi.fn()
    const view = render(<Workspace transport={transport} open onOpenChange={vi.fn()} projectId="project" onProjectChange={vi.fn()} onSnapshot={vi.fn()} onSessionError={vi.fn()} onUseSelection={onUseSelection} railContainer={rail} />)
    const projectSelector = within(rail).getByRole('combobox', { name: 'Choose a project' })
    expect(within(projectSelector).getByRole('option', { name: 'No project' })).toBeInTheDocument()
    expect(await within(projectSelector).findByRole('option', { name: 'Research' })).toBeInTheDocument()
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    editor.setSelectionRange(1, 4)
    fireEvent.click(screen.getByRole('button', { name: 'Use selection in chat' }))
    expect(onUseSelection).toHaveBeenCalledWith({ path: 'notes.txt', startLine: 1, endLine: 1, text: 'ell' })
    view.unmount()
    rail.remove()
  })

  it('shows a line diff and applies only the explicitly accepted revision file', async () => {
    const transport = makeTransport()
    render(<Workspace transport={transport} open onOpenChange={vi.fn()} projectId="project" onProjectChange={vi.fn()} onSnapshot={vi.fn()} onSessionError={vi.fn()} onUseSelection={vi.fn()} />)
    const editor = await screen.findByLabelText('Edit notes.txt') as HTMLTextAreaElement
    fireEvent.change(screen.getByLabelText('Compare with'), { target: { value: 'older' } })

    const diff = await screen.findByRole('list', { name: 'Line changes for notes.txt' })
    expect(diff.textContent).toContain('hello')
    expect(diff.textContent).toContain('world')
    expect(screen.getByRole('button', { name: 'Use revision’s file: notes.txt' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Use revision’s file: notes.txt' }))
    await waitFor(() => expect(editor.value).toBe('hello\nworld'))
    expect(screen.getByText(/Replaced notes.txt in the draft/)).toBeTruthy()
  })

  it('keeps a pending answer understandable and closable when no project is selected', async () => {
    const ref = createRef<WorkspaceHandle>()
    const onOpenChange = vi.fn()
    render(<Workspace ref={ref} transport={makeTransport()} open onOpenChange={onOpenChange} projectId={null} onProjectChange={vi.fn()} onSnapshot={vi.fn()} onSessionError={vi.fn()} onUseSelection={vi.fn()} />)

    await act(async () => {
      await ref.current?.addAnswerAsFile('Draft answer', 'answer.md')
    })
    expect(await screen.findByRole('heading', { name: 'Answer waiting to be saved' })).toBeTruthy()
    expect(screen.getByText(/Select an existing project or create one/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Close canvas and keep answer queued' }))
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })

  it('shows the supplied owner and project quotas', async () => {
    render(<Workspace
      transport={makeTransport()}
      open
      onOpenChange={vi.fn()}
      projectId="project"
      onProjectChange={vi.fn()}
      onSnapshot={vi.fn()}
      onSessionError={vi.fn()}
      onUseSelection={vi.fn()}
      workspaceQuotas={{ projects: 3, files_per_project: 7, project_bytes: 2048, revisions_per_project: 9 }}
    />)

    expect(await screen.findByText('Projects 1/3')).toBeTruthy()
    expect(screen.getByText('Files 1/7')).toBeTruthy()
    expect(screen.getByText(`Version 5 B / ${formatBytes(2 * 1024)}`)).toBeTruthy()
    expect(screen.getByText('Revisions 1/9')).toBeTruthy()
  })
})

describe('workspace text helpers', () => {
  it('keeps a UTF-8 byte-order mark when opening a text file', () => {
    const source = '\uFEFF#!/usr/bin/env node\r\nconsole.log("ok")\r\n'
    const encoded = bytesToBase64(new TextEncoder().encode(source))
    expect(decodeText(encoded)).toBe(source)
  })

  it('preserves untouched mixed newline sequences while applying a line edit', () => {
    const original = 'first\r\nsecond\nthird\r\n'
    const edited = 'first\nsecond changed\nthird\n'
    expect(applyTextEditPreservingNewlines(original, edited)).toBe('first\r\nsecond changed\r\nthird\r\n')
    expect(applyTextEditPreservingNewlines(original, 'first\nsecond\nthird\n')).toBe(original)
  })

  it('returns accessible line entries for changes and skips oversized comparisons', () => {
    const result = createWorkspaceDiff('alpha\nbeta\n', 'alpha\ngamma\n')
    expect(result.status).toBe('ready')
    if (result.status === 'ready') {
      expect(result.lines.some((line) => line.kind === 'removed' && line.text === 'beta')).toBe(true)
      expect(result.lines.some((line) => line.kind === 'added' && line.text === 'gamma')).toBe(true)
    }
    const newlineOnly = createWorkspaceDiff('alpha\r\n', 'alpha\n')
    expect(newlineOnly.status).toBe('unchanged')
    if (newlineOnly.status === 'unchanged') expect(newlineOnly.lineEndingsDiffer).toBe(true)
    expect(createWorkspaceDiff('a'.repeat(250_001), 'b'.repeat(250_001)).status).toBe('too-large')
  })
})
