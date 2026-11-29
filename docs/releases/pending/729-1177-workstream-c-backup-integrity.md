# Backup integrity and encryption

## What changed

AES key values now accept the documented 64-character hexadecimal and 32-byte base64 encodings while preserving raw UTF-8 keys. Backup readers select the key version recorded by the manifest or legacy filename. SQLite snapshots larger than 64 MiB use the authenticated chunked container. Backup sets record tagged vector-to-file reference evidence, reconcile detected ingest and delete interleavings, and restore verifies that evidence before changing the destination. Restore can explicitly allow orphan or unverifiable vector references with `--allow-unverified-vectors`.

The cross-store guarantee does not cover an embedding reindex or embedding-migration swap in progress. Do not run a backup during one; discard any set that may have overlapped it and take a fresh backup after the operation completes.
