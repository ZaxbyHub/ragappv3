# fix(chat): stream the first message of a new chat

## What changed
The answer to the first message of a new chat now appears as it is generated instead of all at once when the reply finishes. Later messages already streamed; only the first turn of each new chat was affected, in both Instant and Thinking modes.

`useSendMessage` (`frontend/src/hooks/useSendMessage.ts`) now coalesces streamed text in the send turn itself and writes it to the chat store at most once per animation frame (a 50 ms timer when `requestAnimationFrame` is unavailable). The per-instance `useCoalescedAppend` hook and the store-sync effect that read from it are removed; `useCoalescedAppend.ts` and its test are deleted because nothing else used them. A repaired answer from the server (`repaired_content`) still replaces the streamed text and is never overwritten by a later frame, and the error and completion paths still write the full text synchronously before persisting.

`useSendMessage.firstMessageStreamRemount.test.ts` pins the fix: it remounts the sending hook mid-turn the way the first message does and asserts the store receives the streamed text before the stream completes, coalesced per frame, plus the repaired-content, late-chunk, timer-fallback and unflushed-tail cases.

## Why
The first message creates the chat session and navigates from `/chat` to `/chat/:id`. `PageShell` keys page content by pathname, so the chat page, and the `useSendMessage` instance that owns the in-flight stream, remount mid-turn. Streamed text went through the old instance's coalescing hook, which ignores updates once unmounted, so the store only received the answer when the stream completed.

## Migration
No migration required.

## Caveats
- A pending per-frame write is no longer cancelled when the chat page unmounts. It can only write the same turn's own message, and it is a no-op if that message no longer exists.
- This does not change how a reverse proxy in front of `/chat/stream` buffers responses; a proxy that buffers `text/event-stream` still delays every message.
