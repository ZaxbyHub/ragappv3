# Operator-run General Chat supervisor

The supervisor runs separately from Meridian and starts with no qualified profiles.
It accepts only fixed profiles from the operator-owned driver configuration. A
profile's `qualified` flag is an operator assertion, not evidence supplied by this
repository. Do not enable a profile until the exact host, guest image, fixture,
limits, cleanup and checks have passed independent qualification. See
`general-chat-offline-vm.md` for the VM configuration and acceptance procedure.
Preview requires a separately qualified driver and guest profile; the
supervisor contract alone does not provide a browser or qualify an image.

Launch from the installed backend environment as a dedicated service account:

```
python -m general_runner --config /etc/meridian/general-runner.json \
  --state-dir /var/lib/meridian-general-runner \
  --socket /run/meridian-general-runner/runner.sock --client-uid MERIDIAN_UID
```

Replace `MERIDIAN_UID` with the numeric controller UID. Protect the state and
socket directories from group and world writes. The process holds an exclusive
state-directory lock and refuses to replace an existing socket. The socket is
0600 for a same-UID controller, or 0660 for a separate controller UID; in the
latter case the socket's service group must be a dedicated group containing
only the controller and supervisor, and the controller must be configured to
trust the service peer. The service independently checks `SO_PEERCRED` for the
configured controller UID. Protect the operator configuration and all parent
directories against changes by the service and controller accounts. Do not
expose the socket to other applications or mount credentials, host directories,
or the container runtime socket into guests.

Admission stores owner, project, revision, manifest, paths, profile, chain and
grant digest durably before launching. The grant digest never enters a guest or
receipt. File content and hash are validated independently; the manifest digest
identifies the controller's full revision and can include unselected files. Only
one guest can be active. A cleanup failure quarantines its receipt and blocks
all admissions. After a process crash, restart reconciles each unfinished or
quarantined run through the driver's persistent resource ownership and marks it
cancelled only after cleanup is verified. A failure remains quarantined. Never
remove the state database or a stale socket to bypass reconciliation; first
verify that the old service and its guest resources are gone. Back up state only
when the service is stopped and all owned resources have been verified absent.
History is capped at 100 runs per owner and 1,000 total; admission fails closed
at either limit. Preserve chain and fence records when arranging any operator-led
archival or migration; deleting records can invalidate repair and deletion fences.

Project cancellation persists a fence even after restart. Global cancellation
holds a stop fence until every targeted job has verified cleanup. A new service
clears a left-behind global fence only after every unfinished or quarantined run
has been reconciled. Meridian maintains its own shutdown fence during this time.
Failures to reach the supervisor, unfinished
workers, or uncertain cleanup must remain failures to the controller. The driver
must enforce independent time, CPU, memory, process, scratch and output limits;
it must terminate and verify only its own guest, and make cleanup safe and
bounded even after a supervisor crash. Cancellation never makes guest output
eligible for publication. Driver-produced checks must come from trusted
independent fixtures, never guest self-report; missing or skipped required checks
cannot produce a completed pass. These properties require operator qualification
on the actual host; unit tests with fakes do not establish isolation.

## Preview lease contract

A preview profile occupies the same single guest slot as a CLI run. The driver
must enforce a finite lease and call its readiness callback only after a frame is
available, without holding a lock needed by frame, input or cleanup. The
supervisor durably records `preview` while that lease is active and checks the
owner and cancellation state on every frame and input operation. A restart
reconciles a persisted preview exactly like any other unfinished run. Ending a
lease closes preview access before cleanup; uncertain cleanup quarantines the
worker. Normal, independently observed lease expiry after readiness and verified
cleanup is recorded as `preview_finished`; startup and runtime failures remain
failed, and cancellation remains cancelled. A preview is an observation, not a
test result: it cannot supply checks or produce a verified pass, even if a driver
returns a passing result. A driver must never derive normal expiry from a
guest-authored status.

Frames are PNG bytes capped at 1 MiB. The supervisor rejects malformed or
oversized frames and cancels the lease. Input is restricted to key up/down for
the arrow keys, Enter, Escape and space, or clicks with integer coordinates in
the range 0–4096. The driver must provide prompt, nonblocking frame and input
operations, reject a full bounded input queue, and enforce its own lifetime and
resource limits. The image must execute both the browser and project only in
the offline guest; the controller receives rendered frames, never project HTML
or scripts. A qualified deployment must demonstrate lease expiry, input and
frame bounds, cancellation, restart recovery, owner isolation, guest teardown
and failure quarantine with the exact pinned assets before adding the profile.
