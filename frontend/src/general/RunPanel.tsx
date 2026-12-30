import { useCallback, useEffect, useRef, useState } from 'react'
import { GeneralChatApiError } from './api'
import { runApi, type RunProfile, type RunRecord } from './runApi'
import type { ProjectSnapshot, WorkspaceTransport } from './workspaceApi'
import './runs.css'

function isLive(run: RunRecord) {
  return ['queued', 'running', 'preview'].includes(run.state)
}

interface Props {
  transport: WorkspaceTransport
  snapshot: ProjectSnapshot
  activePath: string | null
  onSessionError: (error: unknown) => void
  onRepair: (prompt: string) => void
  model?: string
  onRevisionChanged?: (id: string) => Promise<void>
}

export function RunPanel({ transport, snapshot, activePath, onSessionError, onRepair, model, onRevisionChanged }: Props) {
  const [profiles, setProfiles] = useState<RunProfile[]>([])
  const [profile, setProfile] = useState('')
  const [runs, setRuns] = useState<RunRecord[]>([])
  const [selected, setSelected] = useState<string | null>(null)
  const [frame, setFrame] = useState<{ id: string; url: string } | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [repairs, setRepairs] = useState<{ digest: string; failure: string }[]>([])
  const [repairOf, setRepairOf] = useState<string | null>(null)
  const [repairPath, setRepairPath] = useState('')
  const [autoRepairEnabled, setAutoRepairEnabled] = useState(false)
  const [autoRepairBusy, setAutoRepairBusy] = useState(false)
  const [autoRepairMessage, setAutoRepairMessage] = useState('')
  const api = runApi(transport)
  const request = useRef<symbol | null>(null)
  const sessionError = useRef(onSessionError)
  sessionError.current = onSessionError
  const autoEnabled = useRef(false)
  const autoAttempted = useRef(new Set<string>())
  const autoFailureSets = useRef(new Set<string>())
  const autoAbort = useRef<AbortController | null>(null)
  const autoCurrentRun = useRef<RunRecord | null>(null)
  const cancelling = useRef<string | null>(null)
  const autoHandoff = useRef<{
    run: RunRecord
    transport: WorkspaceTransport
    cancelRequested: boolean
  } | null>(null)
  useEffect(() => () => {
    autoEnabled.current = false
    const controller = autoAbort.current
    autoAbort.current = null
    cancelling.current = null
    controller?.abort()
    const handoff = autoHandoff.current
    autoHandoff.current = null
    if (handoff && !handoff.cancelRequested && isLive(handoff.run)) {
      handoff.cancelRequested = true
      void runApi(handoff.transport).cancel(handoff.run.id).catch(() => undefined)
    }
  }, [])
  const refresh = useCallback(async () => {
    const ticket = Symbol()
    request.current = ticket
    try {
      const records = await runApi(transport).list(snapshot.project_id)
      if (ticket !== request.current) return
      setRuns(records)
      setError('')
    } catch (err) {
      if (ticket !== request.current) return
      setError('Run history unavailable.')
      sessionError.current(err)
    }
  }, [transport, snapshot.project_id])

  useEffect(() => {
    let live = true
    setRuns([]); setSelected(null); setRepairs([]); setRepairOf(null); setFrame(null)
    runApi(transport).profiles().then(items => {
      if (live) { setProfiles(items); setProfile(items[0]?.id ?? '') }
    }).catch(err => { if (live) { setProfiles([]); sessionError.current(err) } })
    void refresh()
    return () => { live = false; request.current = null }
  }, [transport, refresh])

  const run = runs.find(item => item.id === selected) ?? runs[0]
  const failure = run?.checks.filter(check => check.outcome === 'failed').map(check => check.id).sort().join('|') ?? ''
  const repairStopped = repairs.length >= 2 || repairs.some(item => item.digest === run?.manifest_digest || item.failure === failure)
  const remainingAutoRepairs = Math.max(0, 2 - (run?.attempt ?? 0))
  const autoRepairEligible = Boolean(run && run.state === 'failed' && run.cleanup_verified &&
    run.duration_ms !== null && failure && run.profile.id !== 'browser-preview-v1')
  useEffect(() => {
    if (!runs.some(isLive)) return
    let live = true
    let timer = window.setTimeout(poll, 2000)
    function poll() {
      void refresh().finally(() => {
        if (live) timer = window.setTimeout(poll, 2000)
      })
    }
    return () => { live = false; window.clearTimeout(timer) }
  }, [runs, refresh])

  const previewId = run?.state === 'preview' ? run.id : null
  useEffect(() => {
    setFrame(null)
    if (!previewId) return
    let disposed = false
    let url: string | null = null
    let timer: number | undefined
    const load = async () => {
      try {
        const blob = await runApi(transport).frame(previewId)
        if (disposed) return
        const next = URL.createObjectURL(new Blob([blob], { type: 'image/png' }))
        if (url) URL.revokeObjectURL(url)
        url = next
        setFrame({ id: previewId, url: next })
        timer = window.setTimeout(() => { void load() }, 300)
      } catch (err) {
        if (disposed) return
        setFrame(null)
        onSessionError(err)
        timer = window.setTimeout(() => { void load() }, 1500)
      }
    }
    void load()
    return () => { disposed = true; window.clearTimeout(timer); if (url) URL.revokeObjectURL(url) }
  }, [previewId, transport, onSessionError])

  const start = async () => {
    if (autoEnabled.current) return
    const paths = snapshot.selected_paths.length ? snapshot.selected_paths : activePath ? [activePath] : []
    if (!paths.length) { setError('Select files before starting a run.'); return }
    if (profile === 'browser-preview-v1' && !paths.includes('index.html')) {
      setError('Select index.html and the files used by this preview.')
      return
    }
    setBusy(true)
    try {
      const result = await api.start(snapshot.project_id, snapshot.revision_id, profile, paths, repairOf)
      setRepairOf(null); setSelected(result.id); await refresh()
    } catch (err) { setError('Could not start the isolated run.'); onSessionError(err) }
    finally { setBusy(false) }
  }
  const cancel = async () => {
    if (!run) return
    setBusy(true)
    try { await api.cancel(run.id); await refresh() }
    catch (err) { setError('Cancellation could not be confirmed.'); onSessionError(err) }
    finally { setBusy(false) }
  }
  const cancelRun = useCallback(async (id: string) => {
    // A Stop can outlive the revision refresh that triggered it. Its own
    // request owns the busy flag until it finishes or the panel unmounts.
    if (cancelling.current === id) return
    cancelling.current = id
    setBusy(true)
    try {
      await runApi(transport).cancel(id)
      if (cancelling.current !== id) return
      await refresh()
    } catch (err) {
      const isCurrent = cancelling.current === id
      if (isCurrent) {
        setAutoRepairMessage('Stop was requested, but cancellation of the active rerun could not be confirmed. Check run history.')
      }
      if (isCurrent || err instanceof GeneralChatApiError) onSessionError(err)
    } finally {
      if (cancelling.current === id) {
        cancelling.current = null
        setBusy(false)
      }
    }
  }, [transport, refresh, onSessionError])
  const submitAutoRepair = useCallback(async (source: RunRecord, path: string) => {
    const selectedModel = model?.trim()
    if (!autoEnabled.current || autoAttempted.current.has(source.id)) return
    if (!selectedModel || !onRevisionChanged) {
      autoEnabled.current = false
      setAutoRepairEnabled(false)
      setAutoRepairMessage('Automatic repair is unavailable because the local model or revision refresh callback is missing.')
      return
    }
    const failedSet = source.checks.filter(check => check.outcome === 'failed').map(check => check.id).sort().join('|')
    if (!failedSet || autoFailureSets.current.has(failedSet)) {
      autoEnabled.current = false
      setAutoRepairEnabled(false)
      setAutoRepairMessage('Automatic repair stopped because the same failed checks returned again.')
      return
    }
    if (source.attempt >= 2) {
      autoEnabled.current = false
      setAutoRepairEnabled(false)
      setAutoRepairMessage('Automatic repair stopped because the server repair limit was reached.')
      return
    }

    autoAttempted.current.add(source.id)
    autoFailureSets.current.add(failedSet)
    autoCurrentRun.current = source
    const controller = new AbortController()
    autoAbort.current = controller
    setAutoRepairBusy(true)
    setAutoRepairMessage(`Repairing only ${path} with the selected local model…`)
    let created: RunRecord | null = null
    try {
      created = await runApi(transport).repair(source.id, selectedModel, path, source.revision_id, controller.signal)
      if (autoAbort.current !== controller) {
        if (isLive(created)) await runApi(transport).cancel(created.id)
        return
      }
      autoCurrentRun.current = created
      const handoff = { run: created, transport, cancelRequested: false }
      autoHandoff.current = handoff
      if (controller.signal.aborted && isLive(created)) {
        handoff.cancelRequested = true
        void cancelRun(created.id)
      }
      setRuns(current => [created!, ...current.filter(item => item.id !== created!.id)])
      setSelected(created.id)
      try {
        await onRevisionChanged(created.revision_id)
      } catch {
        if (autoAbort.current !== controller) return
        if (handoff.cancelRequested) {
          if (autoHandoff.current === handoff) autoHandoff.current = null
          return
        }
        autoEnabled.current = false
        setAutoRepairEnabled(false)
        setAutoRepairMessage(`A new immutable version was saved, but the workspace kept your unsaved edits. Automatic repair stopped; the new run was cancelled where possible.`)
        if (isLive(handoff.run)) {
          handoff.cancelRequested = true
          await cancelRun(created.id)
        }
        if (autoHandoff.current === handoff) autoHandoff.current = null
        return
      }
      if (autoAbort.current !== controller) return
      if (autoHandoff.current === handoff) autoHandoff.current = null
      if (!autoEnabled.current) {
        if (autoCurrentRun.current?.verified || handoff.cancelRequested) return
        setAutoRepairMessage(`The repair request finished after Stop was pressed. Revision ${created.revision_id.slice(0, 8)} is saved; the returned run was cancelled where possible.`)
        if (isLive(handoff.run)) {
          handoff.cancelRequested = true
          await cancelRun(created.id)
        }
        return
      }
      setAutoRepairMessage(`Created immutable revision ${created.revision_id.slice(0, 8)} and started the same checks on ${path}.`)
    } catch (err) {
      if (autoAbort.current !== controller || controller.signal.aborted) {
        // Real authorization failures still invalidate the parent session.
        if (err instanceof GeneralChatApiError) onSessionError(err)
        return
      }
      autoEnabled.current = false
      setAutoRepairEnabled(false)
      setAutoRepairMessage('Automatic repair did not complete. The server may have saved a new version before denying the launch; refresh the workspace before another run.')
      onSessionError(err)
    } finally {
      if (autoAbort.current === controller) {
        autoAbort.current = null
        setAutoRepairBusy(false)
      }
    }
  }, [cancelRun, model, onRevisionChanged, onSessionError, transport])

  useEffect(() => {
    const handoff = autoHandoff.current
    if (handoff && run?.id === handoff.run.id) {
      handoff.run = run
      autoCurrentRun.current = run
    }
    if (!autoRepairEnabled || !run || autoCurrentRun.current?.id !== run.id) return
    if (run.verified) {
      autoCurrentRun.current = run
      autoEnabled.current = false
      setAutoRepairEnabled(false)
      setAutoRepairMessage('Automatic repair stopped after the checks passed.')
      return
    }
    if (run.state === 'failed') {
      const failedSet = run.checks.filter(check => check.outcome === 'failed').map(check => check.id).sort().join('|')
      if (!run.cleanup_verified || run.duration_ms === null || !failedSet) {
        autoEnabled.current = false
        setAutoRepairEnabled(false)
        setAutoRepairMessage('Automatic repair stopped because this run did not produce a cleaned failed-test receipt.')
        return
      }
      if (autoFailureSets.current.has(failedSet) && !autoAttempted.current.has(run.id)) {
        autoEnabled.current = false
        setAutoRepairEnabled(false)
        setAutoRepairMessage('Automatic repair stopped because the same failed checks returned again.')
        return
      }
      if (run.attempt >= 2) {
        autoEnabled.current = false
        setAutoRepairEnabled(false)
        setAutoRepairMessage('Automatic repair stopped because the server repair limit was reached.')
        return
      }
      if (!autoAttempted.current.has(run.id)) void submitAutoRepair(run, repairPath)
      return
    }
    if (['cancelled', 'completed', 'preview_finished'].includes(run.state)) {
      autoEnabled.current = false
      setAutoRepairEnabled(false)
      setAutoRepairMessage('Automatic repair stopped because the rerun ended without a passing result.')
    }
  }, [autoRepairEnabled, repairPath, run, submitAutoRepair])

  const startAutoRepair = () => {
    if (!run || !autoRepairEligible || remainingAutoRepairs <= 0 || !repairPath || !model?.trim() || !onRevisionChanged) return
    autoAttempted.current.delete(run.id)
    autoEnabled.current = true
    setAutoRepairMessage('')
    setAutoRepairEnabled(true)
    void submitAutoRepair(run, repairPath)
  }
  const stopAutoRepair = () => {
    autoEnabled.current = false
    setAutoRepairEnabled(false)
    autoAbort.current?.abort()
    setAutoRepairMessage('Stop requested. No further automatic repair will start.')
    const activeRun = autoCurrentRun.current
    if (activeRun && isLive(activeRun)) {
      const handoff = autoHandoff.current
      if (handoff?.cancelRequested) return
      if (handoff?.run.id === activeRun.id) handoff.cancelRequested = true
      void cancelRun(activeRun.id)
    }
  }
  const repair = () => {
    if (!run || repairStopped) return
    setRepairs(current => [...current, { digest: run.manifest_digest, failure }])
    setRepairOf(run.id)
    onRepair(`Review the failed run ${run.id} for revision ${run.revision_id}. Preserve independent tests. Make a narrow change, then ask me to run the same checks again. Do not claim success without a new receipt. Checks: ${run.checks.map(c => `${c.id}: ${c.outcome}`).join(', ')}.`)
  }

  return <section className="gc-runs" aria-label="Isolated runs">
    <h3>Run and preview</h3>
    {!profiles.length ? <p>Isolated execution is unavailable. You can still edit, review and export.</p> : <>
      <label>Profile <select disabled={autoRepairEnabled} value={profile} onChange={event => setProfile(event.target.value)}>{profiles.map(item => <option key={item.id} value={item.id}>{item.label} ({item.platform})</option>)}</select></label>
      <p>{profile === 'browser-preview-v1'
        ? 'Select index.html and its local assets for a short, offline browser preview. This does not run tests.'
        : 'Runs the selected files, or the active file, in an isolated guest.'}</p>
      {repairOf && <p>The next run will continue repair chain {repairOf.slice(0, 8)} after you save a changed revision.</p>}
      <button type="button" disabled={busy || autoRepairEnabled || !profile} onClick={() => { void start() }}>Run current revision</button>
    </>}
    {error && <p role="alert">{error}</p>}
    {runs.length > 0 && <label>Run history <select disabled={autoRepairEnabled} value={run?.id ?? ''} onChange={event => setSelected(event.target.value)}>{runs.map(item => <option key={item.id} value={item.id}>{item.revision_id.slice(0, 8)} · {item.state}</option>)}</select></label>}
    {run && <div>
      <p>{run.state === 'preview_finished' ? 'Preview finished' : run.verified ? 'Passed' : run.state} on revision {run.revision_id.slice(0, 8)}{run.manifest_digest !== snapshot.manifest_digest && ' — changed since this run'}</p>
      <p>{run.profile.platform} · image {run.profile.image} · fixture {run.profile.fixture} · dependencies {run.profile.dependencies}</p>
      <p>Files: {run.paths.join(', ')}</p>
      <p>{run.profile.id === 'browser-preview-v1' || run.state === 'preview_finished'
        ? 'Manual preview only. No tests ran.'
        : `${run.checks.length} checks collected, ${run.profile.required_checks.length} required.`} Cleanup {run.cleanup_verified ? 'verified' : 'not verified'}.</p>
      {run.duration_ms !== null && <p>Runtime: {run.duration_ms} ms.</p>}
      <ul>{run.checks.map(check => <li key={check.id}>{check.id}: {check.outcome}</li>)}</ul>
      {isLive(run) && <button type="button" disabled={busy} onClick={() => {
        if ((autoRepairEnabled || autoRepairBusy) && autoCurrentRun.current?.id === run.id) stopAutoRepair()
        else void cancel()
      }}>Cancel run</button>}
      {!run.verified && ['failed', 'completed'].includes(run.state) && <><button type="button" disabled={repairStopped || autoRepairEnabled} onClick={repair}>Ask for a repair ({2 - repairs.length} left in this session)</button>{repairStopped && <p>Repair stopped: the attempt limit, unchanged revision, or repeated failure was reached.</p>}</>}
      {run.state === 'failed' && <section className="gc-auto-repair" aria-label="Autonomous repair and rerun">
        <h4>Autonomous local repair</h4>
        <p>After you approve, the selected local model may change only one chosen file, save an immutable project version, and rerun this run’s same files, profile, and checks. It can use up to {remainingAutoRepairs} repair{remainingAutoRepairs === 1 ? '' : 's'}; it will not resume automatically after you leave.</p>
        <label>Repair target file <select disabled={autoRepairEnabled || autoRepairBusy} value={repairPath} onChange={event => setRepairPath(event.target.value)}>
          <option value="">Choose one file</option>{run.paths.map(path => <option key={path} value={path}>{path}</option>)}
        </select></label>
        {!model?.trim() && <p>Choose a local model in chat to enable automatic repair.</p>}
        {!run.cleanup_verified && <p>Automatic repair requires verified cleanup.</p>}
        {run.duration_ms === null && <p>Automatic repair requires a completed run receipt.</p>}
        {!failure && <p>Automatic repair requires at least one failed check.</p>}
        {!onRevisionChanged && <p>Automatic repair needs the workspace revision refresh callback.</p>}
        {!autoRepairEnabled && <button type="button" disabled={!autoRepairEligible || remainingAutoRepairs <= 0 || !repairPath || !model?.trim() || !onRevisionChanged || busy || autoRepairBusy}
            onClick={startAutoRepair}>Approve and start automatic repair</button>}
      </section>}
      {(autoRepairEnabled || autoRepairBusy || autoRepairMessage) && <div className="gc-auto-repair-status">
        {autoRepairBusy && <p role="status">Automatic repair request in progress.</p>}
        {autoRepairMessage && <p role="status">{autoRepairMessage}</p>}
        {(autoRepairEnabled || autoRepairBusy) && <button type="button" disabled={autoRepairBusy && !autoCurrentRun.current}
          onClick={stopAutoRepair}>Stop automatic repair</button>}
      </div>}
      {frame && frame.id === previewId && <>
        <p>Click the preview or focus it and use the arrow keys, Enter, Escape or Space.</p>
        <button type="button" className="gc-preview" aria-label="Isolated guest preview" onClick={event => {
          const { width, height, left, top } = event.currentTarget.getBoundingClientRect()
          if (!width || !height) return
          const coord = (offset: number, dimension: number) => event.detail === 0
            ? 2048 : Math.max(0, Math.min(4096, Math.round(4096 * offset / dimension)))
          void api.input(frame.id, { kind: 'click', x: coord(event.clientX - left, width), y: coord(event.clientY - top, height) }).catch(onSessionError)
        }} onKeyDown={event => {
        if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Enter', 'Escape', ' '].includes(event.key)) {
          event.preventDefault()
          if (!event.repeat) void api.input(frame.id, { kind: 'keydown', key: event.key }).catch(onSessionError)
        }
      }} onKeyUp={event => {
        if (['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Enter', 'Escape', ' '].includes(event.key)) {
          event.preventDefault(); void api.input(frame.id, { kind: 'keyup', key: event.key }).catch(onSessionError)
        }
      }}>
          <img src={frame.url} alt="" draggable={false} />
        </button>
      </>}
    </div>}
  </section>
}
