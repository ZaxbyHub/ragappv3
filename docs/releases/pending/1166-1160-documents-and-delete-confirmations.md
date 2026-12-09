# 1166 / 1160: Documents page state and delete confirmations

Issues: #1166 AC1 to AC4, #1160 AC1 to AC3.

## What changed

- **The upload queue, the documents table (and its mobile card layout),
  the Activity tray and the global upload indicator show the same stage
  label (#1166 AC1).**
  `documentProgress.tsx` now holds the single stage vocabulary
  (`stageLabel`, `uploadStageLabel`, and the phase names in
  `phaseLabelFor`, which the upload store re-exports). Every one of those
  surfaces reads it. Before this change the queue showed the store's label
  ("Embedding", "Processing", "Error"), the table showed the server message
  ("Embedding 12 chunks", "Waiting", "Parsing failed"), the mobile
  document card showed the raw phase name and "Waiting" for a `partial`
  document, and the upload indicator showed "Done" or "Error". The queue and the indicator keep their
  own words only for states that have no document row yet: "Pending",
  "Uploading" (the indicator adds the percentage) and a queue-only
  "Cancelled".
- **Phase names are shown as words.** When the server sends a phase without
  a message, every surface shows a label instead of the raw phase name:
  `embedding` shows as "Embedding", `writing_index` as "Writing index",
  `extracting_text` as "Extracting text". A server message still takes
  precedence. An unknown phase is shown as sent.
- **A partially indexed upload is finished in the queue too.** A document
  whose status is `partial` (indexed, but some chunks failed to embed) used
  to stay "processing" in the upload store, so the queue disagreed with the
  table and kept polling it. The store now has a terminal `partial` status:
  the queue and the indicator show the same "completed with failures" text
  as the table (the server's error message when it sent one), the status
  monitor stops polling (unless a wiki compile is still running), a warning
  toast says the file was indexed with failures, the table refetches, and a
  chat attachment chip counts it as indexed (chat retrieval includes
  `partial` documents).
- **The stat tiles update as soon as the server confirms a delete (#1166
  AC2).** After a confirmed single-document delete, the page removes that
  document's count, chunks, size and status from the tiles, then refetches
  the server stats. It uses the document's status from the latest list at
  the moment the server confirms, so a document that finished indexing
  while the dialog was open is taken off Indexed, not Processing. If a
  poll already loaded newer stats while the delete request was in flight
  (they may already leave the document out), the page does not subtract it
  again and relies on the refetch. Before
  this change the only update path was the refetch, so if it failed the
  tiles kept counting the deleted document until the page was reloaded.
- **The Total Documents, Indexed, Processing and Failed tiles filter the
  table (#1166 AC3).** Each tile is a toggle button with `aria-pressed`. It
  can be reached by keyboard and its accessible name starts with the tile's
  label. Indexed lists `status=indexed`, Processing lists
  `status=processing` and Failed lists `status=error` (the documents
  table's failure status). Each uses the same exact-status equality as the
  server stats, so a tile's number is the number of rows it shows. Queued
  (`pending`), partial and cancelled documents count only in Total
  Documents. Total Documents lists every status. Activating a pressed
  status tile again returns to every document. Total Chunks and Total Size
  do not count documents, so they are not filters.
- **A tile is pressed only when the table shows exactly what it counts.**
  The tiles count the whole vault. Activating one clears the search, tag
  and folder filters, and the cleared search applies at once rather than
  after the 300 ms search debounce, so the first list request carries no
  old search. Typing a search, picking a tag or picking a folder clears the
  status filter, and while any of those filters is active no tile is
  pressed. "Clear filters" also clears the status filter.
- **A status-filtered table still sees ingests finish.** The list poll used
  to run only while a visible row was pending or processing, so with the
  Indexed tile pressed a finishing upload never appeared until a reload.
  The poll now also runs while the server stats count pending or processing
  documents in the vault. Each poll refreshes the stats, so it stops when
  the server reports none. Only a successful stats read counts: when a
  stats read fails, the last stats no longer keep the poll running (before
  this, the poll ran forever and showed the stats-failure toast on every
  tick). A visible pending or processing row still keeps a backed-off poll
  (up to every 30 seconds) for as long as it stays in flight.
- **With no single vault selected, the page says a vault is needed to
  upload or compile (#1166 AC4).** The upload area says "Select a vault to
  upload or compile documents". The table's Compile control says "Select a
  vault to compile the wiki". The upload guard says "Select a vault to
  upload documents". The write-access messages appear only when a vault is
  selected and the user cannot write to it.
- **A document delete is not reported as done until the server confirms it
  (#1160 AC1).** During the 3-second undo window the toast says
  `Deleting "<name>"` and offers Undo. While the request is in flight, the
  same toast says it is waiting for the server and has no Undo. Only a
  successful response turns it into `Deleted "<name>"`. If the server
  rejects the delete, the row comes back and the toast says
  `Failed to delete "<name>"` and "The document was not deleted.".
- **Undo is never offered for a delete that was already sent.** The
  pending-delete flush on leaving the page, on logout and on pagehide
  (#766) sends the DELETE before the undo window closes. The same toast now
  drops its Undo action and says "Delete sent. Waiting for the server to
  confirm.", then turns into `Deleted "<name>"` when the server confirms (a
  failure is reported by the existing "Failed to delete document" toast).
  An Undo click that races the flush says "Delete already sent — the
  document will be removed" instead of closing silently. Before this
  change, after leaving the page or logging out, Undo closed the toast and
  implied the document was kept while the delete went ahead.
- **Wiki and KMS deletes use the in-app confirmation dialog (#1160 AC3).**
  The wiki list bulk delete, the wiki page delete and the KMS entry delete
  now open the shared `components/documents/ConfirmDialog`, which the
  Documents and Canvas pages already use. They no longer call
  `window.confirm`. A failed wiki page delete now shows an error toast.
  Before this change it was an unhandled rejection.
- **A wiki bulk delete deletes the pages you confirmed.** The dialog
  captures the selected pages when it opens and deletes exactly those, even
  if the list refreshes in the background while it is open (a refresh
  clears the list's selection, which used to turn the confirmed delete into
  a silent no-op). If some of those pages were already gone, a warning says
  how many were not deleted.
- **The document detail page shows the vault and the uploader.** The
  Details card adds "Vault" (the document's vault name) and "Uploaded by"
  (the uploader's full name and username, or "Not recorded").
  `GET /api/documents/{id}` adds `vault_name` and `uploaded_by`
  (`{username, full_name}` or `null`). Both are read only after the
  existing vault read check, so a caller who cannot read the vault still
  gets the 403 and neither value. Documents have no uploader column; the
  uploader is the user on the document's first successful upload audit row
  (`document_actions`). A document ingested without that row (directory
  scan, audit unavailable) or uploaded by a service account reports
  `uploaded_by: null`. The documents list does not return these fields.

## Tests

- `frontend/src/components/documents/stageVocabulary.issue1166.test.tsx` (AC1,
  phase words, upload indicator, `partial` in the store)
- `frontend/src/pages/DocumentsPage.issue1166.test.tsx` (AC2, AC3, AC4; tile
  exactness under other filters, immediate search clear, polling under a
  status filter, Processing and Failed tiles, reconciliation by current
  status, no double subtraction when a poll lands during the delete)
- `frontend/src/components/shared/DocumentCard.stage-label.test.tsx` (AC1 on
  the mobile card: phase words and `partial`)
- `frontend/src/components/documents/useDocumentPolling.statsArm.test.ts`
  (the stats-armed poll stops at zero in flight and after a failed stats
  read, with one toast)
- `frontend/src/pages/DocumentsPage.issue1160.test.tsx` (#1160 AC1, including
  Undo after an unmount or logout flush)
- `frontend/src/pages/deleteConfirm.issue1160.test.tsx` (#1160 AC3)
- `frontend/src/pages/WikiPageList.test.tsx` (bulk delete across a refresh)
- `frontend/src/pages/DocumentDetailPage.issue1166.test.tsx` (vault and
  uploader)
- `backend/tests/test_issue1166_document_detail_vault_uploader.py` (detail
  response fields and authorization)
- `frontend/src/components/documents/useDocumentPolling.k766.test.ts`
  (refetch when an upload finishes `partial`)
- `frontend/src/components/documents/DocumentStatsCards.test.tsx` (six tiles)
- `frontend/src/hooks/useJobStatus.m04.test.ts` now expects "Embedding" for
  a bare `embedding` phase in the Activity tray (it used to pin the raw
  name).
- `frontend/src/pages/DocumentsPage.k766.test.tsx` (#1160 AC2 regression
  floor, unchanged)
