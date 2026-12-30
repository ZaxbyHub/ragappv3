# Optional execution on an offline Linux worker

This worker runs command-line fixtures and an optional interactive browser preview in fresh Linux KVM guests. An operator qualifies each profile separately on the intended host. A Linux check establishes no Windows-specific or Office behavior. Keep unqualified profiles out of the catalog. Users can review and export a project even when the runner is unavailable.

## Provision the host

Use a separate, dedicated, locally managed Linux x86-64 worker with KVM and unified cgroups. Put no application data, private models or secrets on the worker. The only application link is a private Unix socket. For local-container deployment place the supervisor on the isolated Linux virtualization host, outside all app containers. Grant the controller only the socket directory as a read-only bind mount. The app needs neither the hypervisor nor a container runtime socket.

Install Python 3.11 or newer and the approved QEMU executable at /usr/bin/qemu-system-x86_64. Pin the emulator and boot artifacts. Install backend/general_runner as /opt/meridian-runner/general_runner, root-owned and read-only. Create a dedicated meridian-runner system account, with primary group meridian-runner-wire and the KVM group as a supplementary group. Only the runner and isolated chat controller should be in the wire group. Use the [service unit](../deployment/general-runner/meridian-general-runner.service) under its exact filename in the system slice. Set MERIDIAN_CHAT_UID in /etc/meridian/general-runner.env to the controller's host-mapped numeric UID.

Use [the guest build instructions](general-chat-guest-image.md) and install /var/lib/meridian-guest-images/vmlinuz and /var/lib/meridian-guest-images/initramfs. All parent directories, runtime files and configuration must be real root-owned paths protected from group and world writes. Protect the separate state directory and never copy it to a guest.

Mount /run/meridian-general-runner read-only on /app/general-runner **only** in the chat controller. For distinct UIDs add the wire group via group_add, and mount a root-owned, read-only /etc/meridian/general-runner-peer.json with the installed supervisor's numeric uid and primary gid. For example, a service using UID 740 and GID 741 uses the following file.

```json
{"uid":740,"gid":741}
```

The service checks each connecting UID via SO_PEERCRED. The controller checks the socket, configured binding, parent and server peer. Never grant user write access to these paths. Verify numeric mappings from both namespaces before enabling execution.

## Configure the catalog

The supervisor takes /etc/meridian/general-runner.json. The following configuration exposes no actions.

```json
{"version":1,"runtime_sha256":null,"kernel_sha256":null,"initramfs_sha256":null,"profiles":[]}
```

Complete qualification in an isolated test environment first. Use the exact 64-character lowercase hashes of the installed emulator, kernel and initramfs and populate profiles exclusively from approved image records. Each profile requires an id, label, dependencies and qualification. Command-line profiles also need at least one independently maintained input and expected-output digest. Set `qualified` to true only after the operator verifies the exact image and runtime. Remove unapproved profiles entirely. Any invalid entry prevents the catalog from loading.

For an interactive preview, use the reserved profile ID `browser-preview-v1`, an empty `cases` list and a pinned browser identity in `dependencies`. Follow the [browser action guide](general-chat-guest-image.md#optional-interactive-browser-action) before adding it. Its `manual-preview` marker never satisfies an automated check. A user starts a new run to obtain another preview lease.

The illustrative record below remains unqualified. It pairs with the synthetic filter fixture in the guest build instructions. The first input is “Case” followed by LF. The second is “z9” followed by LF.

```json
{
  "id": "ascii-uppercase-v1",
  "label": "ASCII uppercase filter",
  "dependencies": "Replace with the pinned runtime and package snapshot",
  "qualified": false,
  "cases": [
    {"id":"mixed","stdin_base64":"Q2FzZQo=","stdout_sha256":"5165c197374f4bd040a2fc6b3f46c577e16759b474f54a7f07313be00d23725f"},
    {"id":"digit","stdin_base64":"ejkK","stdout_sha256":"f1be9375bda9a96170bda30f8a532b0ad2ff3af28f728a97236f5c1d31c547e6"}
  ]
}
```

A profile's image ID covers all three binary hashes. Its fixture ID covers the entire canonical profile, including ordered cases. The bridge never sends answer keys to the guest. Every program result must match a complete observation. Passing a pair of vectors does not prove correctness for other inputs, runtimes or revisions.

## Release and recovery

The [supervisor](general-chat-supervisor.md) persists admission before starting QEMU. The [command-line options](https://www.qemu.org/docs/master/system/invocation.html) specify a diskless, networkless guest, a single virtio console and a 60-second host deadline. All project data and writable scratch live in guest memory. The worker has no host-side per-run files or listeners. The service unit sets process, CPU, memory and swap limits. Its [control-group kill policy](https://www.freedesktop.org/software/systemd/man/latest/systemd.kill.html) owns every child through shutdown. The driver reaps the VM and checks the dedicated cgroup on completion and after service restart. An unexpected child, missing limit, altered artifact or incomplete observation fails closed.

Power off and reconcile a quarantined worker before re-admission. Verify process ownership and teardown in the service unit, its cgroup, socket directory, VM inventory and durable ledger. Retire a profile by removing it from the catalog, stopping the unit and verifying teardown before installing a new catalog. Reconcile active intents before changing the controller's mount. Never delete a ledger or clear an unknown worker just to obtain a passing status. Keep the real operator evidence separate from the automated protocol tests.
