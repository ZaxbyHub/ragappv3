# 1166 / 1160: Documents page state and delete confirmations

Issues: #1166 AC1 to AC4, #1160 AC1 to AC3.

## What changed

- **The upload queue and the documents table show the same stage label
  (#1166 AC1).** `documentProgress.tsx` now holds the single stage
  vocabulary (`stageLabel`, `uploadStageLabel`). The table row, the upload
  queue and the Activity tray all read it. Before this change the queue
  showed the store's label ("Embedding", "Processing", "Error") while the
  table showed the server message ("Embedding 12 chunks", "Waiting",
  "Parsing failed"). The queue keeps its own words only for states that have
  no document row yet: "Pending", "Uploading" and a queue-only "Cancelled".
- **The stat tiles update as soon as the server confirms a delete (#1166
  AC2).** After a confirmed single-document delete, the page removes that
  document's count, chunks, size and status from the tiles, then refetches
  the server stats. Before this change the only update path was the
  refetch, so if it failed the tiles kept counting the deleted document
  until the page was reloaded.
- **The Total Documents and Indexed tiles filter the table (#1166 AC3).**
  Each tile is a toggle button with `aria-pressed`. It can be reached by
  keyboard and its accessible name starts with the tile's label. Indexed
  lists `status=indexed`, using the same exact-status equality as the
  server stats. Total Documents lists every status. The tiles count the
  whole vault, so activating one also clears the search, tag and folder
  filters, and the table then shows exactly the documents the tile counts.
  "Clear filters" also clears the status filter. Total Chunks and Total
  Size do not count documents, so they are not filters.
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
  `Failed to delete "<name>"` and "The document was not deleted.". The
  pending-delete flush on unmount, pagehide and logout (#766) is unchanged.
- **Wiki and KMS deletes use the in-app confirmation dialog (#1160 AC3).**
  The wiki list bulk delete, the wiki page delete and the KMS entry delete
  now open the shared `components/documents/ConfirmDialog`, which the
  Documents and Canvas pages already use. They no longer call
  `window.confirm`. A failed wiki page delete now shows an error toast.
  Before this change it was an unhandled rejection.

## Tests

- `frontend/src/components/documents/stageVocabulary.issue1166.test.tsx` (AC1)
- `frontend/src/pages/DocumentsPage.issue1166.test.tsx` (AC2, AC3, AC4)
- `frontend/src/pages/DocumentsPage.issue1160.test.tsx` (#1160 AC1)
- `frontend/src/pages/deleteConfirm.issue1160.test.tsx` (#1160 AC3)
- `frontend/src/pages/DocumentsPage.k766.test.tsx` (#1160 AC2 regression
  floor, unchanged)

## Known limits

- The stage label repeats the server's raw phase (for example `embedding`)
  when there is no phase message. This is the existing documentProgress
  vocabulary, and `hooks/useJobStatus.m04.test.ts` asserts it for the
  Activity tray.
- The global upload indicator (`components/shared/UploadIndicator.tsx`)
  still reads the store's `phaseLabel`, so it can show a different label.
