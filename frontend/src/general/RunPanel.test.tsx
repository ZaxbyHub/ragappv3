import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RunPanel } from './RunPanel'
import type { RunProfile, RunRecord } from './runApi'
import type { ProjectSnapshot, WorkspaceTransport } from './workspaceApi'

const snapshot: ProjectSnapshot = {
  project_id: 'project', revision_id: 'revision', parent: null, head: 'revision', manifest_digest: 'digest',
  instructions: '', selected_paths: ['index.html', 'main.mjs'], files: [],
}
const profile: RunProfile = {
  id: 'browser-preview-v1', label: 'Web preview', platform: 'guest',
  image: 'image-id', fixture: 'pinned', dependencies: 'offline', required_checks: ['manual-preview'],
}
const localProfile: RunProfile = {
  id: 'python-offline-v1', label: 'Python offline', platform: 'guest',
  image: 'image-id', fixture: 'pinned', dependencies: 'offline', required_checks: ['unit'],
}

function fixture(state: string, options: {
  profile?: RunProfile
  checks?: RunRecord['checks']
  cleanupVerified?: boolean
  durationMs?: number | null
  attempt?: number
  nextState?: string
  nextVerified?: boolean
} = {}) {
  const inputs: unknown[] = []
  const repairRequests: { path: string; init?: RequestInit }[] = []
  const selectedProfile = options.profile ?? profile
  const run: RunRecord = {
    id: 'run', project_id: 'project', revision_id: 'revision', manifest_digest: 'digest',
    state, verified: false, profile: selectedProfile, paths: snapshot.selected_paths,
    chain_root: 'run', repair_of: null, attempt: options.attempt ?? 0,
    checks: options.checks ?? [], cleanup_verified: options.cleanupVerified ?? state === 'preview_finished',
    exit_code: null, created_at: null, finished_at: null, duration_ms: options.durationMs ?? null,
  }
  let records = [run]
  const nextRun: RunRecord = {
    ...run, id: 'repair-run', revision_id: 'next-revision', manifest_digest: 'next-digest',
    state: options.nextState ?? 'running', verified: options.nextVerified ?? false,
    checks: options.nextVerified ? run.checks.map(check => ({ ...check, outcome: 'passed' as const })) : run.checks,
    repair_of: run.id, attempt: run.attempt + 1,
  }
  const request = vi.fn(async (path: string, init?: RequestInit) => {
    if (path === '/tools') return { execution: [selectedProfile] }
    if (path === '/projects/project/runs') return records
    if (path === '/runs/run/repair') {
      repairRequests.push({ path, init })
      records = [nextRun]
      return nextRun
    }
    if (path === '/runs/repair-run/cancel') {
      records = [{ ...nextRun, state: 'cancelled' }]
      return records[0]
    }
    if (path === '/runs/run/input') {
      inputs.push(JSON.parse(String(init?.body)))
      return { accepted: true }
    }
    throw new Error('Unexpected request')
  })
  const transport: WorkspaceTransport = {
    request: request as WorkspaceTransport['request'],
    download: vi.fn(async () => new Blob(['frame'])),
  }
  return { inputs, repairRequests, transport }
}

afterEach(() => { vi.unstubAllGlobals() })

describe('Isolated run panel', () => {
  it('delivers only deliberate controls, normalizes clicks and releases the image on close', async () => {
    const revoke = vi.fn()
    class PreviewURL extends URL {
      static createObjectURL = vi.fn(() => 'blob:frame')
      static revokeObjectURL = revoke
    }
    vi.stubGlobal('URL', PreviewURL)
    const { transport, inputs } = fixture('preview')
    const panel = render(<RunPanel transport={transport} snapshot={snapshot} activePath={null}
      onSessionError={vi.fn()} onRepair={vi.fn()} />)
    const controls = await screen.findByRole('button', { name: 'Isolated guest preview' })
    vi.spyOn(controls, 'getBoundingClientRect').mockReturnValue({
      width: 320, height: 180, left: 20, top: 40, bottom: 220, right: 340,
      x: 20, y: 40, toJSON: () => ({}),
    })
    fireEvent.click(controls, { detail: 1, clientX: 100, clientY: 130 })
    fireEvent.keyDown(controls, { key: 'ArrowLeft' })
    fireEvent.keyDown(controls, { key: 'ArrowLeft', repeat: true })
    fireEvent.keyUp(controls, { key: 'ArrowLeft' })
    fireEvent.keyDown(controls, { key: 'a' })
    expect(inputs).toEqual([
      { kind: 'click', x: 1024, y: 2048 },
      { kind: 'keydown', key: 'ArrowLeft' },
      { kind: 'keyup', key: 'ArrowLeft' },
    ])
    panel.unmount()
    expect(revoke).toHaveBeenCalledWith('blob:frame')
  })

  it('distinguishes normal preview completion from test success and requires an entry file', async () => {
    const { transport } = fixture('preview_finished')
    render(<RunPanel transport={transport} snapshot={{ ...snapshot, selected_paths: ['main.mjs'] }} activePath={null}
      onSessionError={vi.fn()} onRepair={vi.fn()} />)
    expect(await screen.findByText(/Preview finished on revision/)).toBeInTheDocument()
    expect(screen.getByText(/No tests ran/)).toBeInTheDocument()
    expect(screen.queryByText(/Passed/)).toBeNull()
    expect(transport.download).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Run current revision' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Select index.html')
    expect(transport.request).not.toHaveBeenCalledWith('/runs', expect.anything())
  })

  it('requires an explicit target and refreshes the saved head after an approved local repair', async () => {
    const { transport, repairRequests } = fixture('failed', {
      profile: localProfile,
      checks: [{ id: 'unit', outcome: 'failed' }],
      cleanupVerified: true,
      durationMs: 18,
      nextState: 'running',
    })
    const onRevisionChanged = vi.fn(async () => undefined)
    render(<RunPanel transport={transport} snapshot={snapshot} activePath={null} model="local-chat"
      onRevisionChanged={onRevisionChanged} onSessionError={vi.fn()} onRepair={vi.fn()} />)

    expect(await screen.findByText(/save an immutable project version/)).toBeInTheDocument()
    const approve = screen.getByRole('button', { name: 'Approve and start automatic repair' })
    expect(approve).toBeDisabled()
    fireEvent.change(await screen.findByLabelText('Repair target file'), { target: { value: 'main.mjs' } })
    fireEvent.click(approve)

    await waitFor(() => expect(repairRequests).toHaveLength(1))
    expect(JSON.parse(String(repairRequests[0].init?.body))).toEqual({
      model: 'local-chat', path: 'main.mjs', revision_id: 'revision',
    })
    await waitFor(() => expect(onRevisionChanged).toHaveBeenCalledWith('next-revision'))
    expect(await screen.findByText(/Created immutable revision/)).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: 'Stop automatic repair' })).toBeEnabled()
    fireEvent.click(screen.getByRole('button', { name: 'Stop automatic repair' }))
    await waitFor(() => expect(transport.request).toHaveBeenCalledWith('/runs/repair-run/cancel', expect.anything()))
  })

  it('keeps the passed repair status visible after the rerun finishes', async () => {
    const { transport } = fixture('failed', {
      profile: localProfile,
      checks: [{ id: 'unit', outcome: 'failed' }],
      cleanupVerified: true,
      durationMs: 18,
      nextState: 'completed',
      nextVerified: true,
    })
    render(<RunPanel transport={transport} snapshot={snapshot} activePath={null} model="local-chat"
      onRevisionChanged={vi.fn(async () => undefined)} onSessionError={vi.fn()} onRepair={vi.fn()} />)

    fireEvent.change(await screen.findByLabelText('Repair target file'), { target: { value: 'main.mjs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Approve and start automatic repair' }))

    expect(await screen.findByText('Automatic repair stopped after the checks passed.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Stop automatic repair' })).not.toBeInTheDocument()
  })

  it('stops after the same failed check set returns and does not issue another repair', async () => {
    const { transport, repairRequests } = fixture('failed', {
      profile: localProfile,
      checks: [{ id: 'unit', outcome: 'failed' }],
      cleanupVerified: true,
      durationMs: 18,
      nextState: 'failed',
    })
    render(<RunPanel transport={transport} snapshot={snapshot} activePath={null} model="local-chat"
      onRevisionChanged={vi.fn(async () => undefined)} onSessionError={vi.fn()} onRepair={vi.fn()} />)
    await screen.findByText(/save an immutable project version/)
    fireEvent.change(screen.getByLabelText('Repair target file'), { target: { value: 'main.mjs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Approve and start automatic repair' }))

    expect(await screen.findByText(/same failed checks returned again/)).toBeInTheDocument()
    expect(repairRequests).toHaveLength(1)
  })
})
