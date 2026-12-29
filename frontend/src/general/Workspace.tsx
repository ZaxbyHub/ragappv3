import { forwardRef, useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import {
  applyTextEditPreservingNewlines, base64ToBytes, bytesToBase64, createWorkspaceDiff, decodeText, encodeText, post, revisionKey,
  type ProjectFile, type ProjectRevision, type ProjectSnapshot, type ProjectSummary,
  type SelectionContext, type WorkspaceDiffResult, type WorkspaceTransport,
} from './workspaceApi'
import type { WorkspaceQuotas } from './types'
import './workspace.css'

export interface WorkspaceHandle {
  addAnswerAsFile(text: string, suggestedPath?: string): Promise<void>
  addArtifact(path: string, blob: Blob): Promise<void>
  importAttachment(threadId: string, fileId: number, path: string): Promise<void>
}

export interface WorkspaceProps {
  transport: WorkspaceTransport
  open: boolean
  onOpenChange(open: boolean): void
  projectId: string | null
  onProjectChange(projectId: string | null): void
  onProjectDeleted?(projectId: string): void
  onSnapshot(snapshot: ProjectSnapshot | null): void
  onSessionError(error: unknown): void
  onUseSelection(selection: SelectionContext): void
  workspaceQuotas?: WorkspaceQuotas
  renderTools?(snapshot: ProjectSnapshot, activePath: string | null, onRevisionChanged: (id: string) => Promise<void>): ReactNode
  railContainer?: HTMLElement | null
}

interface Draft { base: string; files: ProjectFile[]; instructions: string; selected: string[] }

const DEFAULT_QUOTAS: WorkspaceQuotas = {
  projects: 20,
  files_per_project: 100,
  project_bytes: 20 * 1024 * 1024,
  revisions_per_project: 100,
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`
}

function QuotaSummary({ projectCount, fileCount, projectBytes, revisionCount, quotas }: {
  projectCount: number
  fileCount: number
  projectBytes: number
  revisionCount: number
  quotas: WorkspaceQuotas
}) {
  return <p className="workspace-quota" aria-label="Project storage limits">
    <span>Projects {projectCount}/{quotas.projects}</span>
    <span>Files {fileCount}/{quotas.files_per_project}</span>
    <span>Version {formatBytes(projectBytes)} / {formatBytes(quotas.project_bytes)}</span>
    <span>Revisions {revisionCount}/{quotas.revisions_per_project}</span>
  </p>
}

function DiffView({ diff, path }: { diff: WorkspaceDiffResult; path: string }) {
  if (diff.status === 'unchanged') return <p className="workspace-muted">
    {diff.lineEndingsDiffer || diff.finalNewlineDiffers
      ? 'No text changes. The line ending style or final newline differs.'
      : 'No text changes in this file.'}
  </p>
  if (diff.status === 'too-large') return <p className="workspace-muted">This file is too large for an in-browser diff. The original file and draft remain available.</p>

  return <div className="workspace-diff-wrap">
    <p className="workspace-sr" role="status">Showing line changes for {path}.</p>
    {(diff.lineEndingsDiffer || diff.finalNewlineDiffers) && <p className="workspace-muted">
      {diff.lineEndingsDiffer && 'Line ending style differs. '}
      {diff.finalNewlineDiffers && 'The final newline differs.'}
    </p>}
    <ol className="workspace-diff" aria-label={`Line changes for ${path}`}>
      {diff.lines.map((line, index) => {
        const prefix = line.kind === 'added' ? '+' : line.kind === 'removed' ? '−' : ' '
        const number = line.kind === 'removed' ? line.beforeLine : line.afterLine
        const description = line.text || 'blank line'
        return <li key={`${line.kind}-${line.beforeLine ?? ''}-${line.afterLine ?? ''}-${index}`} className={`workspace-diff-${line.kind}`}>
          <span className="workspace-diff-prefix" aria-hidden="true">{prefix}</span>
          <span className="workspace-diff-number" aria-label={`line ${number ?? ''}`}>{number ?? ''}</span>
          <code>{description}</code>
        </li>
      })}
    </ol>
  </div>
}

function fileFromText(path: string, text: string): ProjectFile {
  return { path, media_type: 'text/plain', size: new TextEncoder().encode(text).length, sha256: '', content_base64: encodeText(text) }
}

function draftContentKey(draft: Draft): string {
  return JSON.stringify([
    draft.files.map(({ path, media_type, content_base64 }) => ({ path, media_type, content_base64 })),
    draft.instructions,
    draft.selected,
  ])
}

function downloadBytes(bytes: Uint8Array, name: string) {
  const buffer = new ArrayBuffer(bytes.byteLength)
  new Uint8Array(buffer).set(bytes)
  const url = URL.createObjectURL(new Blob([buffer], { type: 'application/octet-stream' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = name.split('/').pop() || 'download'
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export const Workspace = forwardRef<WorkspaceHandle, WorkspaceProps>(function Workspace({
  transport, open, onOpenChange, projectId, onProjectChange, onProjectDeleted, onSnapshot, onSessionError,
  onUseSelection, workspaceQuotas = DEFAULT_QUOTAS, renderTools, railContainer,
}, ref) {
  const [projects, setProjects] = useState<ProjectSummary[]>([])
  const [snapshot, setSnapshot] = useState<ProjectSnapshot | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [activePath, setActivePath] = useState<string | null>(null)
  const [revisions, setRevisions] = useState<ProjectRevision[]>([])
  const [compare, setCompare] = useState<ProjectSnapshot | null>(null)
  const [newProject, setNewProject] = useState('')
  const [newPath, setNewPath] = useState('')
  const [renamePath, setRenamePath] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [restoreCandidate, setRestoreCandidate] = useState<string | null>(null)
  const [pendingAnswer, setPendingAnswer] = useState<{ text: string; path: string } | null>(null)
  const drafts = useRef(new Map<string, Draft>())
  const draftOwner = useRef<string | null>(null)
  const currentProject = useRef(projectId)
  currentProject.current = projectId
  const latestRequest = useRef(0)
  const projectListRequest = useRef(0)
  const compareRequest = useRef(0)
  const callbacks = useRef({ onSnapshot, onSessionError })
  callbacks.current = { onSnapshot, onSessionError }
  const editor = useRef<HTMLTextAreaElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const projectSelect = useRef<HTMLSelectElement>(null)
  const openTrigger = useRef<HTMLButtonElement>(null)
  const previousOpen = useRef(false)
  const retry = useRef<{ projectId: string; payload: string; key: string } | null>(null)

  const report = useCallback((error: unknown) => {
    callbacks.current.onSessionError(error)
    const status = typeof error === 'object' && error !== null && 'status' in error ? error.status : undefined
    setMessage(status === 409
      ? 'This project changed in another tab. Your edits are still here. Compare the latest version before saving again.'
      : error instanceof Error ? error.message : 'The project could not be updated.')
  }, [])

  const refreshProjects = useCallback(async () => {
    const sequence = ++projectListRequest.current
    try {
      const value = await transport.request<ProjectSummary[]>('/projects')
      if (sequence === projectListRequest.current) setProjects(value)
    } catch (error) {
      if (sequence === projectListRequest.current) report(error)
    }
  }, [transport, report])

  useEffect(() => { void refreshProjects() }, [refreshProjects])
  useEffect(() => {
    if (projectId && projectId === draftOwner.current && draft) drafts.current.set(projectId, draft)
  }, [projectId, draft])
  useEffect(() => {
    const sequence = ++latestRequest.current
    compareRequest.current += 1
    setSnapshot(null); setDraft(null); setCompare(null); setActivePath(null); setRevisions([])
    setRestoreCandidate(null)
    callbacks.current.onSnapshot(null)
    if (!projectId) return
    void Promise.all([
      transport.request<ProjectSnapshot>(`/projects/${projectId}`),
      transport.request<ProjectRevision[]>(`/projects/${projectId}/revisions`),
    ]).then(([value, history]) => {
      if (sequence !== latestRequest.current) return
      setSnapshot(value); callbacks.current.onSnapshot(value); setRevisions(history)
      const cached = drafts.current.get(projectId)
      draftOwner.current = projectId
      setDraft(cached ?? { base: value.revision_id, files: value.files, instructions: value.instructions, selected: value.selected_paths })
      setActivePath((cached?.files ?? value.files)[0]?.path ?? null)
      if (cached && cached.base !== value.revision_id) setMessage('The project changed while you were away. Your unsaved edits are preserved; compare before saving.')
    }).catch((error: unknown) => { if (sequence === latestRequest.current) report(error) })
    return () => { latestRequest.current += 1 }
  }, [projectId, transport, report])

  useEffect(() => {
    if (open) heading.current?.focus()
    else if (previousOpen.current) (openTrigger.current ?? projectSelect.current)?.focus()
    previousOpen.current = open
  }, [open])

  const updateDraft = useCallback((change: (current: Draft) => Draft) => {
    setDraft((current) => {
      if (!current || !projectId || currentProject.current !== projectId || draftOwner.current !== projectId) return current
      const next = change(current)
      drafts.current.set(projectId, next)
      return next
    })
  }, [projectId])
  const active = draft?.files.find((file) => file.path === activePath) ?? null
  const text = active ? decodeText(active.content_base64) : null
  const comparedFile = compare?.files.find((file) => file.path === activePath) ?? null
  const comparedText = comparedFile ? decodeText(comparedFile.content_base64) : compare ? '' : null
  const diff = useMemo(() => text !== null && comparedText !== null
    ? createWorkspaceDiff(comparedText, text)
    : null, [comparedText, text])
  const dirty = Boolean(snapshot && draft && (draft.base !== snapshot.revision_id ||
    draftContentKey(draft) !== draftContentKey({
      base: snapshot.revision_id,
      files: snapshot.files,
      instructions: snapshot.instructions,
      selected: snapshot.selected_paths,
    })))

  const addText = useCallback((content: string, path: string) => {
    if (busy || restoreCandidate !== null) {
      setPendingAnswer({ text: content, path })
      setMessage('The project is updating. Your answer is queued until the update finishes.')
      onOpenChange(true)
      return
    }
    if (!draft || draftOwner.current !== projectId) { setPendingAnswer({ text: content, path }); setMessage('Select or create a project to add this answer.'); onOpenChange(true); return }
    if (!path.trim() || draft.files.some((file) => file.path.toLowerCase() === path.trim().toLowerCase())) {
      setPendingAnswer({ text: content, path }); setMessage('Choose a new, unique file path for this answer.'); return
    }
    const file = fileFromText(path.trim(), content)
    const currentBytes = draft.files.reduce((total, item) => total + item.size, 0)
    if (draft.files.length >= workspaceQuotas.files_per_project || currentBytes + file.size > workspaceQuotas.project_bytes) {
      setPendingAnswer({ text: content, path })
      setMessage('The answer does not fit within this project’s file or storage limit. Remove a file or choose a different project.')
      return
    }
    updateDraft((current) => ({ ...current, files: [...current.files, file] }))
    setActivePath(file.path); setPendingAnswer(null); onOpenChange(true)
    setMessage('Answer added to the draft. Save changes to create a version.')
  }, [busy, draft, workspaceQuotas.files_per_project, workspaceQuotas.project_bytes, onOpenChange, projectId, restoreCandidate, updateDraft])

  const reload = useCallback(async () => {
    const targetProject = projectId
    if (!targetProject) return
    const sequence = ++latestRequest.current
    const [value, history] = await Promise.all([
      transport.request<ProjectSnapshot>(`/projects/${targetProject}`),
      transport.request<ProjectRevision[]>(`/projects/${targetProject}/revisions`),
    ])
    if (sequence !== latestRequest.current || currentProject.current !== targetProject) return
    setSnapshot(value); callbacks.current.onSnapshot(value); setRevisions(history)
    return value
  }, [projectId, transport])

  const refreshRepairedRevision = useCallback(async (revisionId: string) => {
    const targetProject = projectId
    if (!targetProject) throw new Error('Select a project before refreshing its repaired revision.')
    const priorSnapshot = snapshot
    const priorDraft = draft
    const priorDraftKey = priorDraft ? draftContentKey(priorDraft) : null
    const priorCleanKey = priorSnapshot ? draftContentKey({
      base: priorSnapshot.revision_id,
      files: priorSnapshot.files,
      instructions: priorSnapshot.instructions,
      selected: priorSnapshot.selected_paths,
    }) : null
    const hadUnsavedEdits = Boolean(priorDraft && priorCleanKey !== priorDraftKey)
    const sequence = ++latestRequest.current
    const [value, history] = await Promise.all([
      transport.request<ProjectSnapshot>(`/projects/${targetProject}`),
      transport.request<ProjectRevision[]>(`/projects/${targetProject}/revisions`),
    ])
    if (sequence !== latestRequest.current || currentProject.current !== targetProject) {
      throw new Error('The project changed while the repaired revision was loading.')
    }
    if (value.revision_id !== revisionId) throw new Error('The repaired project revision could not be confirmed as the current head.')

    setSnapshot(value)
    callbacks.current.onSnapshot(value)
    setRevisions(history)
    const latestDraft = drafts.current.get(targetProject) ?? priorDraft
    const changedDuringRefresh = Boolean(latestDraft && priorDraftKey !== draftContentKey(latestDraft))
    if (!hadUnsavedEdits && !changedDuringRefresh) {
      const clean = { base: value.revision_id, files: value.files, instructions: value.instructions, selected: value.selected_paths }
      drafts.current.set(targetProject, clean)
      setDraft(clean)
      setMessage('Refreshed the workspace to the new immutable repair version.')
      return
    }

    if (latestDraft) {
      drafts.current.set(targetProject, latestDraft)
      setDraft(latestDraft)
    }
    setMessage('A repair version was saved. Your unsaved editor changes were preserved; automatic repair stopped.')
    throw new Error('Unsaved editor changes were preserved, so the automatic repair chain stopped.')
  }, [draft, projectId, snapshot, transport])

  const save = async () => {
    if (!projectId || !draft) return
    const targetProject = projectId
    const totalBytes = draft.files.reduce((total, file) => total + file.size, 0)
    if (draft.files.length > workspaceQuotas.files_per_project || totalBytes > workspaceQuotas.project_bytes) {
      setMessage('This draft is over the project quota. Remove files until it fits before saving.')
      return
    }
    if (revisions.length >= workspaceQuotas.revisions_per_project) {
      setMessage(`This project has reached its ${workspaceQuotas.revisions_per_project} revision limit. Export or delete the project before saving another version.`)
      return
    }
    const body = { expected_head: draft.base, instructions: draft.instructions, selected_paths: draft.selected,
      files: draft.files.map(({ path, media_type, content_base64 }) => ({ path, media_type, content_base64 })) }
    const contentKey = draftContentKey(draft)
    const payload = JSON.stringify(body)
    if (!retry.current || retry.current.projectId !== targetProject || retry.current.payload !== payload) {
      retry.current = { projectId: targetProject, payload, key: revisionKey() }
    }
    setBusy(true)
    try {
      const requestKey = retry.current.key
      await transport.request(`/projects/${targetProject}/revisions`, post({ ...body, request_key: requestKey }))
      if (currentProject.current !== targetProject) return
      const value = await reload()
      if (value && currentProject.current === targetProject) {
        const latestDraft = drafts.current.get(targetProject) ?? draft
        if (draftContentKey(latestDraft) === contentKey) {
          const clean = { base: value.revision_id, files: value.files, instructions: value.instructions, selected: value.selected_paths }
          drafts.current.set(targetProject, clean)
          setDraft(clean)
          setMessage('Saved a new project version.')
        } else {
          const preserved = { ...latestDraft, base: value.revision_id }
          drafts.current.set(targetProject, preserved)
          setDraft(preserved)
          setMessage('Saved a new version. Changes made while it was saving are still in your draft.')
        }
      }
      if (currentProject.current !== targetProject) return
      retry.current = null
      void refreshProjects()
    } catch (error) { if (currentProject.current === targetProject) report(error) } finally { setBusy(false) }
  }

  const loadComparison = async (revisionId: string) => {
    const sequence = ++compareRequest.current
    const targetProject = projectId
    setRestoreCandidate(null)
    if (!revisionId || !targetProject) { setCompare(null); return }
    try {
      const value = await transport.request<ProjectSnapshot>(`/projects/${targetProject}/revisions/${revisionId}`)
      if (sequence === compareRequest.current && currentProject.current === targetProject) setCompare(value)
    } catch (error) {
      if (sequence === compareRequest.current && currentProject.current === targetProject) report(error)
    }
  }

  const acceptComparedFile = (path: string) => {
    if (!compare) return
    const candidate = compare.files.find((file) => file.path === path)
    updateDraft((current) => ({
      ...current,
      files: candidate
        ? current.files.some((file) => file.path === path)
          ? current.files.map((file) => file.path === path ? candidate : file)
          : [...current.files, candidate]
        : current.files.filter((file) => file.path !== path),
      selected: candidate
        ? current.selected
        : current.selected.filter((selectedPath) => selectedPath !== path),
    }))
    if (!candidate && activePath === path) setActivePath(null)
    setMessage(candidate
      ? `Replaced ${path} in the draft with the selected revision's file.`
      : `Removed ${path} from the draft to match the selected revision.`)
  }

  const confirmRestore = async () => {
    const targetProject = projectId
    if (!targetProject || !snapshot || !restoreCandidate) return
    const revisionId = restoreCandidate
    setBusy(true)
    try {
      await transport.request(`/projects/${targetProject}/restore`, post({
        expected_head: snapshot.revision_id,
        request_key: revisionKey(),
        revision_id: revisionId,
      }))
      if (currentProject.current !== targetProject) return
      const value = await reload()
      if (value && currentProject.current === targetProject) {
        const clean = { base: value.revision_id, files: value.files, instructions: value.instructions, selected: value.selected_paths }
        drafts.current.set(targetProject, clean)
        setDraft(clean)
        setMessage('Restored the selected revision as a new version.')
      }
    } catch (error) {
      if (currentProject.current === targetProject) report(error)
    } finally {
      if (currentProject.current === targetProject) setRestoreCandidate(null)
      setBusy(false)
    }
  }

  useImperativeHandle(ref, () => ({
    async addAnswerAsFile(content, suggestedPath = 'answer.md') { addText(content, suggestedPath) },
    async addArtifact(path, blob) {
      if (!projectId || !draft || draftOwner.current !== projectId) throw new Error('Choose a project first.')
      if (busy || restoreCandidate !== null) throw new Error('Wait for the current project update to finish before adding a file.')
      const targetProject = projectId
      if (blob.size > workspaceQuotas.project_bytes) throw new Error('This file exceeds the project size limit.')
      const encoded = bytesToBase64(new Uint8Array(await blob.arrayBuffer()))
      if (draftOwner.current !== targetProject || currentProject.current !== targetProject) return
      const dot = path.lastIndexOf('.')
      const base = dot > 0 ? path.slice(0, dot) : path
      const extension = dot > 0 ? path.slice(dot) : ''
      const currentFiles = drafts.current.get(targetProject)?.files ?? draft.files
      const currentBytes = currentFiles.reduce((total, item) => total + item.size, 0)
      if (currentFiles.length >= workspaceQuotas.files_per_project || currentBytes + blob.size > workspaceQuotas.project_bytes) {
        throw new Error('This file would exceed the project file or storage limit.')
      }
      let name = path
      for (let n = 2; currentFiles.some((item) => item.path.toLowerCase() === name.toLowerCase()); n++) {
        name = `${base}-${n}${extension}`
      }
      const item = { path: name, media_type: blob.type || 'application/octet-stream', size: blob.size, sha256: '', content_base64: encoded }
      updateDraft((current) => ({ ...current, files: [...current.files, item] }))
      setActivePath(name)
      setMessage('Added a new file to your draft. Save a version to keep it.')
      onOpenChange(true)
    },
    async importAttachment(threadId, fileId, path) {
      if (!projectId || !snapshot || snapshot.project_id !== projectId || !draft || draftOwner.current !== projectId) {
        setMessage('Select a project and wait for it to load before adding an attachment.')
        onOpenChange(true)
        return
      }
      if (dirty) { setMessage('Save your draft before adding an attachment.'); onOpenChange(true); return }
      const targetProject = projectId
      const startingDraftKey = draftContentKey(draft)
      setBusy(true)
      try {
        await transport.request(`/projects/${targetProject}/import-attachment`, post({ expected_head: snapshot.revision_id, request_key: revisionKey(), thread_id: threadId, file_id: fileId, path, selected: false }))
        if (currentProject.current !== targetProject) return
        const value = await reload()
        if (!value || currentProject.current !== targetProject) return
        const latestDraft = drafts.current.get(targetProject) ?? draft
        if (draftContentKey(latestDraft) === startingDraftKey) {
          const clean = { base: value.revision_id, files: value.files, instructions: value.instructions, selected: value.selected_paths }
          drafts.current.set(targetProject, clean)
          setDraft(clean)
        } else {
          const importedFile = value.files.find((file) => file.path === path)
          const files = importedFile && !latestDraft.files.some((file) => file.path === path)
            ? [...latestDraft.files, importedFile]
            : latestDraft.files
          const preserved = { ...latestDraft, base: value.revision_id, files }
          drafts.current.set(targetProject, preserved)
          setDraft(preserved)
        }
        setActivePath(path)
        if (currentProject.current !== targetProject) return
        onOpenChange(true)
        setMessage('Attachment added to the project. Changes made while it was loading are still in your draft.')
      } catch (error) { if (currentProject.current === targetProject) report(error) } finally { setBusy(false) }
    },
  }), [addText, busy, dirty, draft, workspaceQuotas.files_per_project, workspaceQuotas.project_bytes, onOpenChange, projectId, reload, report, restoreCandidate, snapshot, transport, updateDraft])

  const createProject = async () => {
    if (!newProject.trim()) return
    if (projects.length >= workspaceQuotas.projects) {
      setMessage(`Project limit reached (${workspaceQuotas.projects}). Delete a project or export its work before creating another.`)
      return
    }
    const startingProject = currentProject.current
    setBusy(true)
    try {
      const created = await transport.request<ProjectSummary>('/projects', post({ name: newProject.trim() }))
      if (currentProject.current !== startingProject) return
      setNewProject(''); await refreshProjects()
      if (currentProject.current !== startingProject) return
      onProjectChange(created.id); onOpenChange(true)
    } catch (error) { if (currentProject.current === startingProject) report(error) } finally { setBusy(false) }
  }

  const importFile = async (file: File) => {
    const targetProject = projectId
    if (!targetProject || draftOwner.current !== targetProject) {
      setMessage('Choose a project and wait for it to load before importing a file.')
      return
    }
    if (file.size > workspaceQuotas.project_bytes) {
      setMessage(`File exceeds the ${formatBytes(workspaceQuotas.project_bytes)} project limit.`)
      return
    }
    try {
      const buffer = await file.arrayBuffer()
      if (currentProject.current !== targetProject || draftOwner.current !== targetProject) return
      const currentFiles = drafts.current.get(targetProject)?.files ?? draft?.files ?? []
      if (currentFiles.some((item) => item.path.toLowerCase() === file.name.toLowerCase())) {
        setMessage('A file with this name already exists.')
        return
      }
      if (currentFiles.length >= workspaceQuotas.files_per_project) {
        setMessage(`This project already has ${workspaceQuotas.files_per_project} files.`)
        return
      }
      const currentBytes = currentFiles.reduce((total, item) => total + item.size, 0)
      if (currentBytes + file.size > workspaceQuotas.project_bytes) {
        setMessage('This file would exceed the project version size limit. Export or remove another file first.')
        return
      }
      const item = {
        path: file.name,
        media_type: file.type || 'application/octet-stream',
        size: file.size,
        sha256: '',
        content_base64: bytesToBase64(new Uint8Array(buffer)),
      }
      updateDraft((current) => ({ ...current, files: [...current.files, item] }))
      setActivePath(item.path)
      setMessage('Added a new file to your draft. Save a version to keep it.')
    } catch (error) {
      if (currentProject.current === targetProject) report(error)
    }
  }

  const currentDraft = projectId && draftOwner.current === projectId ? draft : null
  const projectBytes = currentDraft?.files.reduce((total, file) => total + file.size, 0) ?? 0
  const editorText = text?.replace(/\r\n?/g, '\n') ?? null

  const deleteProject = async () => {
    const targetProject = projectId
    if (!targetProject) return
    setBusy(true)
    try {
      await transport.request(`/projects/${targetProject}`, { method: 'DELETE' })
      drafts.current.delete(targetProject)
      onProjectDeleted?.(targetProject)
      if (currentProject.current !== targetProject) {
        await refreshProjects()
        return
      }
      setConfirmDelete(false)
      onProjectChange(null)
      onOpenChange(false)
      await refreshProjects()
    } catch (error) {
      if (currentProject.current === targetProject) report(error)
    } finally {
      setBusy(false)
    }
  }

  const rail = (
    <section className="workspace-rail" aria-label="Projects">
      <div className="workspace-rail-title">
        <span>Projects</span>
        <span className="workspace-count">{projects.length}/{workspaceQuotas.projects}</span>
      </div>
      <p>Keep related files and instructions together.</p>
      <label className="workspace-sr" htmlFor="workspace-project">Choose a project</label>
      <select
        id="workspace-project"
        ref={projectSelect}
        disabled={busy}
        value={projectId ?? ''}
        onChange={(event) => onProjectChange(event.target.value || null)}
      >
        <option value="">No project</option>
        {projects.map((project) => <option key={project.id} value={project.id}>{project.name}</option>)}
      </select>
      <QuotaSummary
        projectCount={projects.length}
        fileCount={currentDraft?.files.length ?? 0}
        projectBytes={projectBytes}
        revisionCount={revisions.length}
        quotas={workspaceQuotas}
      />
      <div className="workspace-inline">
        <label className="workspace-sr" htmlFor="workspace-new-project">New project name</label>
        <input
          id="workspace-new-project"
          disabled={busy || projects.length >= workspaceQuotas.projects}
          value={newProject}
          onChange={(event) => setNewProject(event.target.value)}
          placeholder="New project name"
          maxLength={200}
        />
        <button
          type="button"
          disabled={busy || projects.length >= workspaceQuotas.projects || !newProject.trim()}
          onClick={() => void createProject()}
        >Create</button>
      </div>
      {projectId && (
        <button
          ref={openTrigger}
          type="button"
          className="workspace-rail-open"
          onClick={() => onOpenChange(true)}
        >Open canvas <span aria-hidden="true">↗</span></button>
      )}
    </section>
  )

  return <>
    {railContainer ? createPortal(rail, railContainer) : rail}
    <section id="gc-project-canvas" className="workspace" aria-label="Project files, checks, and preview" hidden={!open}>
      <header className="workspace-header">
        <div>
          <span className="workspace-eyebrow">PROJECT CANVAS</span>
          <h2 ref={heading} tabIndex={-1}>{projects.find((project) => project.id === projectId)?.name ?? 'Your workspace'}</h2>
        </div>
        <div className="workspace-actions">
          <span className="workspace-status">{dirty ? 'Unsaved changes' : snapshot ? 'Saved' : 'No project selected'}</span>
          <button type="button" onClick={() => onOpenChange(false)} aria-label="Close project canvas">Close</button>
        </div>
      </header>
      <div className="workspace-notice" role="status" aria-live="polite">{message}</div>
      {!projectId || !snapshot || snapshot.project_id !== projectId || !draft || draftOwner.current !== projectId ? <div className="workspace-empty"><h3>Make room for the work.</h3><p>Select a project or create one to collect files, instructions and versions alongside your conversation.</p></div> : <>
        <div className="workspace-toolbar"><button type="button" className="workspace-primary" disabled={busy || !dirty} onClick={() => void save()}>Save version</button>
          <button type="button" disabled={busy} onClick={() => { void transport.download(`/projects/${projectId}/export`).then((blob) => blob.arrayBuffer()).then((bytes) => downloadBytes(new Uint8Array(bytes), 'project.zip')).catch(report) }}>Download ZIP</button>
          <span>Version {snapshot.revision_id.slice(0, 8)}</span>
          <button type="button" className="workspace-danger" onClick={() => setConfirmDelete(true)}>Delete project</button></div>
        {confirmDelete && (
          <div className="workspace-confirm" role="group" aria-label="Confirm project deletion">
            <span>Delete this project and its versions? Linked chats remain.</span>
            <button type="button" onClick={() => setConfirmDelete(false)}>Cancel</button>
            <button type="button" disabled={busy} onClick={() => void deleteProject()}>Delete project</button>
          </div>
        )}
        <div className="workspace-body"><aside className="workspace-files"><div className="workspace-section-title">Files <span>{draft.files.length}</span></div>
          {draft.files.length === 0 && <p className="workspace-muted">No files yet. Create one or add an attachment from chat.</p>}
          <ul>{draft.files.map((file) => <li key={file.path}><button type="button" className={file.path === activePath ? 'workspace-file active' : 'workspace-file'} onClick={() => { setActivePath(file.path); setRenamePath('') }} aria-current={file.path === activePath ? 'true' : undefined}><span aria-hidden="true">▤</span><span>{file.path}</span>{draft.selected.includes(file.path) && <span title="Included in project context">●</span>}</button></li>)}</ul>
          <label className="workspace-sr" htmlFor="workspace-new-file">New file path</label>
          <input
            id="workspace-new-file"
            disabled={busy || restoreCandidate !== null}
            placeholder="notes.md"
            value={newPath}
            onChange={(event) => setNewPath(event.target.value)}
          />
          <div className="workspace-inline">
            <button
              type="button"
              disabled={busy || restoreCandidate !== null || draft.files.length >= workspaceQuotas.files_per_project}
              onClick={() => {
                const path = newPath.trim()
                if (!path || draft.files.some((file) => file.path.toLowerCase() === path.toLowerCase())) {
                  setMessage('Enter a unique file path.')
                  return
                }
                updateDraft((current) => ({ ...current, files: [...current.files, fileFromText(path, '')] }))
                setActivePath(path)
                setNewPath('')
              }}
            >New file</button>
            <label className="workspace-upload">
              Import file
              <input
                type="file"
                disabled={busy || restoreCandidate !== null}
                aria-label="Import file into project"
                onChange={(event) => {
                  const input = event.currentTarget
                  const file = input.files?.[0]
                  input.value = ''
                  if (file) void importFile(file)
                }}
              />
            </label>
          </div>
          <label className="workspace-label" htmlFor="workspace-instructions">Project instructions</label>
          <textarea
            id="workspace-instructions"
            disabled={busy || restoreCandidate !== null}
            rows={5}
            value={draft.instructions}
            onChange={(event) => updateDraft((current) => ({ ...current, instructions: event.target.value }))}
            placeholder="Guidance shared with selected project context"
          />
        </aside>
        <div className="workspace-editor">
          {active ? (
            <>
              <div className="workspace-file-header">
                <div>
                  <span className="workspace-eyebrow">ACTIVE FILE</span>
                  <h3>{active.path}</h3>
                </div>
                <label>
                  <input
                    type="checkbox"
                    disabled={busy || restoreCandidate !== null}
                    checked={draft.selected.includes(active.path)}
                    onChange={(event) => updateDraft((current) => ({
                      ...current,
                      selected: event.target.checked
                        ? [...current.selected, active.path]
                        : current.selected.filter((path) => path !== active.path),
                    }))}
                  />
                  Include in context
                </label>
              </div>
              <div className="workspace-file-actions">
                <label className="workspace-sr" htmlFor="workspace-rename">Rename file</label>
                <input
                  id="workspace-rename"
                  disabled={busy || restoreCandidate !== null}
                  value={renamePath}
                  onChange={(event) => setRenamePath(event.target.value)}
                  placeholder="Rename path"
                />
                <button type="button" disabled={busy || restoreCandidate !== null} onClick={() => {
                  const path = renamePath.trim()
                  if (!path || draft.files.some((file) => file.path.toLowerCase() === path.toLowerCase())) {
                    setMessage('Enter a unique file path.')
                    return
                  }
                  updateDraft((current) => ({
                    ...current,
                    files: current.files.map((file) => file.path === active.path ? { ...file, path } : file),
                    selected: current.selected.map((value) => value === active.path ? path : value),
                  }))
                  setActivePath(path)
                  setRenamePath('')
                }}>Rename</button>
                <button type="button" onClick={() => downloadBytes(base64ToBytes(active.content_base64), active.path)}>Download</button>
                <button type="button" disabled={busy || restoreCandidate !== null} onClick={() => {
                  updateDraft((current) => ({
                    ...current,
                    files: current.files.filter((file) => file.path !== active.path),
                    selected: current.selected.filter((path) => path !== active.path),
                  }))
                  setActivePath(null)
                }}>Remove</button>
              </div>
          {editorText === null ? (
            <div className="workspace-empty">
              <p>This file is binary and cannot be edited here. Download it to open it in its native app.</p>
            </div>
          ) : (
            <>
              <label className="workspace-sr" htmlFor="workspace-editor">Edit {active.path}</label>
              <textarea
                ref={editor}
                id="workspace-editor"
                className="workspace-code"
                spellCheck={false}
                disabled={busy || restoreCandidate !== null}
                value={editorText}
                onChange={(event) => {
                  const content = applyTextEditPreservingNewlines(text ?? '', event.target.value)
                  const size = new TextEncoder().encode(content).length
                  updateDraft((current) => ({
                    ...current,
                    files: current.files.map((file) => file.path === active.path
                      ? { ...file, content_base64: encodeText(content), size }
                      : file),
                  }))
                }}
              />
              <button type="button" onClick={() => {
                const input = editor.current
                if (!input || input.selectionStart === input.selectionEnd) {
                  setMessage('Select some text in the file first.')
                  return
                }
                const startLine = editorText.slice(0, input.selectionStart).split('\n').length
                const endLine = editorText.slice(0, input.selectionEnd).split('\n').length
                onUseSelection({
                  path: active.path,
                  startLine,
                  endLine,
                  text: editorText.slice(input.selectionStart, input.selectionEnd),
                })
                setMessage('Selection added to the composer.')
              }}>Use selection in chat</button>
            </>
          )}
              {renderTools?.(snapshot, active.path, refreshRepairedRevision)}
            </>
          ) : (
            <div className="workspace-empty">
              <h3>Choose a file</h3>
              <p>Open a file to edit, select a passage, or include it in project context.</p>
            </div>
          )}
          <details className="workspace-history">
            <summary>Version history and compare</summary>
            <p>Compare a saved revision with the current draft. Accept individual files or project settings, or restore the whole revision as a new version.</p>
            <label htmlFor="workspace-revision">Compare with</label>
            <select
              id="workspace-revision"
              value={compare?.revision_id ?? ''}
              onChange={(event) => void loadComparison(event.target.value)}
            >
              <option value="">Choose a version</option>
              {revisions.map((revision) => (
                <option key={revision.id} value={revision.id}>
                  {revision.id.slice(0, 8)} · {new Date(revision.created_at * 1000).toLocaleString()}
                </option>
              ))}
            </select>
            {compare && (
              <section className="workspace-compare-panel" aria-label="Revision comparison and acceptance">
                {activePath && (
                  <div className="workspace-diff-section">
                    <h4>File comparison: {activePath}</h4>
                    {diff
                      ? <DiffView diff={diff} path={activePath} />
                      : <p className="workspace-muted">This file is binary in one of the versions, so text changes cannot be shown.</p>}
                  </div>
                )}
                <div className="workspace-compare-actions">
                  <h4>Files in the selected revision</h4>
                  {compare.files.length === 0 && <p className="workspace-muted">This revision has no files.</p>}
                  {compare.files.map((file) => (
                  <button key={file.path} type="button" disabled={busy || restoreCandidate !== null} onClick={() => {
                      acceptComparedFile(file.path)
                      setActivePath(file.path)
                    }}>Use revision’s file: {file.path}</button>
                  ))}
                  {draft.files
                    .filter((file) => !compare.files.some((candidate) => candidate.path === file.path))
                    .map((file) => (
                      <button key={`remove-${file.path}`} type="button" disabled={busy || restoreCandidate !== null} onClick={() => acceptComparedFile(file.path)}>
                        Remove draft-only file: {file.path}
                      </button>
                    ))}
                </div>
                {compare.instructions !== draft.instructions && (
                  <button type="button" disabled={busy || restoreCandidate !== null} onClick={() => {
                    updateDraft((current) => ({ ...current, instructions: compare.instructions }))
                    setMessage('Replaced project instructions in the draft with the selected revision’s instructions.')
                  }}>Use this revision’s project instructions</button>
                )}
                {JSON.stringify(compare.selected_paths) !== JSON.stringify(draft.selected) && (
                  <button type="button" disabled={busy || restoreCandidate !== null} onClick={() => {
                    updateDraft((current) => ({
                      ...current,
                      selected: compare.selected_paths.filter((path) => current.files.some((file) => file.path === path)),
                    }))
                    setMessage('Updated the draft’s selected context files to match the selected revision.')
                  }}>Use this revision’s context selection</button>
                )}
                <div className="workspace-restore">
                  <button type="button" disabled={busy} onClick={() => setRestoreCandidate(compare.revision_id)}>
                    Restore entire revision as a new version
                  </button>
                  {restoreCandidate === compare.revision_id && (
                    <div className="workspace-confirm" role="group" aria-label="Confirm revision restore">
                      <p>
                        This replaces the current draft with the full selected revision
                        {dirty ? ', including your unsaved changes.' : '.'}
                      </p>
                      <button type="button" disabled={busy} onClick={() => void confirmRestore()}>Confirm restore</button>
                      <button type="button" onClick={() => setRestoreCandidate(null)}>Keep draft</button>
                    </div>
                  )}
                </div>
              </section>
            )}
            {dirty && (
              <div className="workspace-history-actions">
                <button type="button" onClick={() => {
                  void reload().then((value) => {
                    if (value) {
                      setCompare(value)
                      setMessage('Comparing your preserved draft with the latest saved version.')
                    }
                  }).catch(report)
                }}>Compare latest with draft</button>
                <button type="button" onClick={() => {
                  void reload().then((value) => {
                    if (value) {
                      const clean = { base: value.revision_id, files: value.files, instructions: value.instructions, selected: value.selected_paths }
                      drafts.current.set(projectId, clean)
                      setDraft(clean)
                      setMessage('Draft discarded; showing latest version.')
                    }
                  }).catch(report)
                }}>Discard draft and load latest</button>
              </div>
            )}
          </details>
        </div>
      </div>
      </>}
      {pendingAnswer && (
        <section className="workspace-pending" aria-labelledby="workspace-pending-title">
          <h3 id="workspace-pending-title">Answer waiting to be saved</h3>
          <p>
            Choose or create a project to add this answer as a file. You can close the canvas and return later;
            the answer will stay queued until you add or discard it.
          </p>
          {projectId && draft && draftOwner.current === projectId ? (
            <div className="workspace-confirm">
              <label htmlFor="workspace-answer-path">File path for answer</label>
              <input
                id="workspace-answer-path"
                value={pendingAnswer.path}
                onChange={(event) => setPendingAnswer({ ...pendingAnswer, path: event.target.value })}
              />
              <button type="button" onClick={() => addText(pendingAnswer.text, pendingAnswer.path)}>Add answer</button>
            </div>
          ) : (
            <p className="workspace-muted">Select an existing project or create one from the Projects panel while this answer is queued.</p>
          )}
          <div className="workspace-pending-actions">
            <button type="button" onClick={() => onOpenChange(false)}>Close canvas and keep answer queued</button>
            <button type="button" onClick={() => setPendingAnswer(null)}>Discard queued answer</button>
          </div>
        </section>
      )}
    </section>
  </>
})
