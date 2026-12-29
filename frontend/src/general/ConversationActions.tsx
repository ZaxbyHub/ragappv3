import { useRef, useState } from 'react'
import { Ellipsis, Pin, X } from 'lucide-react'
import type { GeneralThread } from './types'
import { post, type WorkspaceTransport } from './workspaceApi'

interface ConversationActionsProps {
  thread: GeneralThread
  transport: WorkspaceTransport
  disabled: boolean
  projectId: string | null
  onUpdated: (update: Partial<GeneralThread>) => void
  onCloseTemporary: () => Promise<void>
  onError: (error: unknown) => void
}

function saveJson(data: unknown) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = 'conversation.json'
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function ConversationActions({ thread, transport, disabled, projectId, onUpdated, onCloseTemporary, onError }: ConversationActionsProps) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [title, setTitle] = useState(thread.title)
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const path = `/threads/${thread.id}`
  async function apply(operation: string, update: Partial<GeneralThread>, body: unknown = update) {
    if (busy) return
    setBusy(true)
    setFailure('')
    try {
      await transport.request(path + '/' + operation, post(body))
      if (!dialog.current) return
      onUpdated(update)
      dialog.current.close()
    } catch (error) {
      setFailure(error instanceof Error ? error.message : 'Could not update this conversation.')
      onError(error)
    } finally {
      setBusy(false)
    }
  }
  async function exportConversation() {
    setBusy(true)
    try {
      const data = await transport.request(path + '/export')
      if (dialog.current?.open) saveJson(data)
    } catch (error) {
      setFailure('Could not export this conversation.')
      onError(error)
    } finally {
      setBusy(false)
    }
  }

  if (thread.temporary) return (
    <button type="button" className="gc-close-temporary" disabled={disabled} onClick={() => void onCloseTemporary()}>End temporary chat</button>
  )
  return <>
    <button className="gc-icon-button" type="button" disabled={disabled} aria-label="Conversation options"
      onClick={() => { setTitle(thread.title); setFailure(''); dialog.current?.showModal() }}>
      <Ellipsis size={18} aria-hidden />
    </button>
    <dialog ref={dialog} className="gc-dialog gc-conversation-options" aria-labelledby="gc-conversation-options-heading">
      <header><h2 id="gc-conversation-options-heading">Conversation options</h2>
        <button className="gc-icon-button" type="button" onClick={() => dialog.current?.close()} aria-label="Close conversation options"><X size={18} aria-hidden /></button>
      </header>
      {thread.saved === false && <>
        <p>This earlier chat expires 24 hours after its last activity. Save it to keep its messages and any extracted file text.</p>
        <button type="button" disabled={busy} onClick={() => void apply('save', { saved: true }, {})}>Keep this conversation</button>
      </>}
      <form onSubmit={(event) => { event.preventDefault(); void apply('details', { title: title.trim() }) }}>
        <label htmlFor="gc-thread-name">Conversation name</label>
        <div><input id="gc-thread-name" value={title} onChange={(event) => setTitle(event.target.value)} maxLength={200} required />
          <button type="submit" disabled={busy || !title.trim() || title.trim() === thread.title}>Rename</button></div>
      </form>
      <div className="gc-action-row">
        <button type="button" disabled={busy} onClick={() => void apply('details', { pinned: !thread.pinned })}>
          <Pin size={14} aria-hidden />{thread.pinned ? 'Unpin' : 'Pin to top'}
        </button>
        <button type="button" disabled={busy} onClick={() => void exportConversation()}>Export messages</button>
        {thread.saved && projectId && thread.project_id !== projectId &&
          <button type="button" disabled={busy} onClick={() => void apply('project', { project_id: projectId })}>
            Link to selected project
          </button>}
        {thread.project_id && <button type="button" disabled={busy} onClick={() => void apply('project', { project_id: null })}>Unlink project</button>}
      </div>
      <p>Linked conversations use the project’s saved instructions and selected files. Other conversations stay separate.</p>
      {failure && <p role="alert">{failure}</p>}
    </dialog>
  </>
}
