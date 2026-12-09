# fix(draft): export filenames stop dropping title text before a colon on Windows hosts

Issue #915 (Workstream I PR 5 of 6). ntpath drive-prefix strip found in the
#907 review.

## What changed

- `fold_title_separators` (`backend/app/services/upload_validation.py`) now
  folds a **leading drive-like prefix** — any single non-colon first
  character followed by a run of one or more colons (`^([^:]):+`) — down to
  the bare first character, in addition to the `/` and `\` fold #789
  shipped. The whole colon run is dropped, so `Q:: notes` cannot leave a
  `Q:` behind for ntpath to strip again. `secure_filename` runs `os.path.basename` first, and
  on Windows that is `ntpath.basename`, which parses `X:` as a drive prefix
  and strips it: a draft titled `Q: the essence` exported as
  `_the_essence-rev1-REVIEW.md` on a Windows host while POSIX hosts produced
  `Q_the_essence-rev1-REVIEW.md`. After the fold the sanitizer never sees a
  drive, so the export filename — and the `filename*` Content-Disposition
  parameter built from the same fold output — is byte-identical under
  `posixpath` and `ntpath`.
- Because the fold is the shared content-title helper, every consumer gets
  the fix, not just the export route: draft export
  (`draft_room._export_filename`), the RFC 6266 `filename*` parameter, draft
  promotion destination filenames (`draft_promotion._destination_filename`),
  and canvas download filenames (`canvas._download_filename`). Upload
  FILENAME callers are untouched: they keep raw `secure_filename` semantics
  (a client-supplied `C:notes` upload filename is a path-ish hostile name,
  not content).
- Only the leading shape is folded. On CI's pinned Python 3.11, `ntpath`
  treats only an ASCII letter plus colon as a drive; CPython 3.12+ treats
  any character plus colon as one, so the fold matches any non-colon first
  character. This is safe because `secure_filename`'s whitelist drops
  colons anyway, so POSIX output is unchanged. A colon that is not the
  second character (`Note: plan`) is not a drive and survives `basename` on
  both implementations. Titles without a leading `X:` produce
  byte-identical output to the pre-fix behavior.
- New acceptance fixture `backend/tests/test_windows_export_filename.py`
  runs the real `_export_filename` helper under BOTH `os.path`
  implementations (the `os` module-global inside `upload_validation` is
  swapped for an `ntpath`/`posixpath` shim via `monkeypatch`): drive-like
  prefixes (`Q: the essence`, `C:notes`, `z: …`, `C:`, `Q:/drive shaped`),
  repeated and chained colons (`Q:: notes`, `Q::: notes`, `A:Q: notes`,
  `A:B:C: notes`), Windows-reserved characters, a CJK-only title, mid-title
  colons, and normal titles. AC1's five parametrized drive-prefix checks and
  its direct `secure_filename` check are RED at base and GREEN after the
  fix, as are the four repeated-colon checks; AC2's colon-free checks pin the pre-existing correct
  filename byte-for-byte on both implementations.

## Why

A *title* is content, not a path: the whole point of the #789/#902 fold is
that feeding a title to a *path* sanitizer must not silently discard title
text. #789 fixed `/` and `\`; on Windows hosts a colon at position 1 still
triggered `ntpath`'s drive-letter strip and dropped the title text before
the colon (`Q: the essence` → `_the_essence-…`, `C:` → the `draft` fallback
with the title gone entirely). The export filename a Windows client received
depended on the host platform that produced it.

## Migration steps

None. Pure server-side filename derivation; no schema, settings, or wire
contract changes. Windows hosts start exporting drive-letter titles with the
title text intact (matching what POSIX hosts always produced); POSIX hosts
see no change for any title. In-flight downloads are not stateful.

## Known caveats

- The RFC 6266 `filename*` parameter for a title starting with `X:` now
  carries the folded form (`Q the essence`, percent-encoded) instead of the
  raw colon (`Q%3A%20the%20essence`). A colon is a reserved filename
  character on Windows client filesystems anyway, so the folded name is the
  one a Windows browser can actually save; the raw-colon spelling was never
  saveable there. Titles whose second character is not a colon keep their
  colons through `filename*` unchanged. The user-visible effect of the
  non-letter widening is, for example, `1: intro` becoming `1 intro` in
  `filename*`.
- The bare-drive edge (`C:`) now exports as `C-rev1.md` instead of the
  `draft-rev1.md` fallback on Windows — the POSIX behavior, now consistent
  everywhere.
- `secure_filename` itself is unchanged (its `os.path.basename` first step
  still strips paths — that is the upload contract); the fix lives in the
  content-title fold that runs before it.
