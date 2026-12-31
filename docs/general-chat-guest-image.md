# Boot and qualify the optional Linux guest

General Chat can edit and export projects without any execution service. Install this component only on a dedicated worker that an operator has isolated from Meridian and from the internet. The repository supplies the observation harness and the unit files. It does not distribute a kernel, a root filesystem or an approval of any image.

## Build the offline image

Use an approved local, pinned Linux x86-64 package snapshot on the image builder. Record the package and toolchain digests with the resulting images. Include a kernel with built-in initramfs, procfs, sysfs, devtmpfs, Unix sockets, PCI, virtio PCI and console, namespaces, seccomp, cgroup v2 and memory, CPU, swap and pids control. Disable modules or sign and pin every required module. Use an immutable initramfs as the entire guest root. There is no root disk, network adapter, shared directory or credentials. Include only the pinned interpreter or compiler and the dependencies this fixture needs.

Prepare the image tree as follows.

1. Provide systemd with unified cgroups as PID 1, a matching systemd-run, udev and Python 3.11 or newer. Link /init to the systemd init executable. Boot the guest directly to multi-user.target without looking for an external root device or switching root. Supply a machine ID appropriate for a disposable image. Do not enable a console login, SSH, a package manager, network services or persistent journals.
2. Create a locked, unprivileged meridian-task user and group with no login shell, home or supplementary groups. Give this account no access to the control channel or the service manager. It needs read access to the interpreter and installed libraries.
3. Install [agent.py](../deployment/general-runner/guest/agent.py) as /opt/meridian/agent.py and [meridian-guest.service](../deployment/general-runner/guest/meridian-guest.service) under /etc/systemd/system. Enable that unit in the image. Install [the port rule](../deployment/general-runner/guest/90-meridian-port.rules) in /etc/udev/rules.d. Only root may open the named virtio port. Confirm the only configured port appears as vport0p1. The service exits without publishing an observation when the port identity differs.
4. Install one trusted executable per approved action under /opt/meridian/fixtures. A catalog ID such as ascii-uppercase-v1 selects the file with exactly that name. The image root, parent directories and executable must be root-owned and protected from group and world writes. Public image contents may be readable by the program. Keep all reference outcomes outside the guest.
5. Build a reproducible newc initramfs using your approved toolchain. Preserve file modes, UID/GID, the init link and all required runtime files. Compute SHA-256 for the image, kernel and exact emulator binary. Install read-only copies as described in [the VM runbook](general-chat-offline-vm.md). Keep the profile absent from the service catalog during qualification.

The trusted boot service receives one bounded snapshot through a dedicated channel. It accepts file bytes and names only. It creates a root-owned tree in /run/meridian-input, then starts a fixed, non-root transient service for each command-line fixture vector. Each command-line service runs offline with a fresh 256 MiB temporary filesystem, at most 64 tasks and no control device or inherited protocol descriptor. The guest limits combined stdout and stderr across all cases to 1 MiB. It sends the observed stdout and actual exit code to the host after checking the service cgroup. The host independently compares the bytes to private reference digests. A nonzero exit, missing vector, truncated stream or uncertain shutdown cannot pass. Both unit and host deadlines cover the entire job.

## Optional interactive browser action

Install [the browser action](../deployment/general-runner/guest/browser.py) as `/opt/meridian/fixtures/browser-preview-v1` with mode 0755. This reserved profile accepts only `cases: []`. Install the pinned Playwright Python package and its driver in the system interpreter's isolated import path. Include the matching Chromium distribution at `/opt/meridian/chromium/chrome`, plus its libraries and fonts. Both artifacts and parents must be root-owned. Leave the profile out of the catalog if the Chromium sandbox cannot start under the guest restrictions. Never add a sandbox-disable flag as a workaround.

Use the same diskless guest, controller and worker isolation as for CLI profiles. The browser action alone permits its sandbox namespaces and local Unix IPC inside a private network namespace. It has at most 160 tasks, 1,024 open descriptors per process and 1,300 MiB of cgroup memory with swap off. Its scratch, CPU, service lifespan and outer VM deadline remain bounded. Measure the initramfs, browser and kernel together before qualifying the image. If this exact image does not fit the host budget, keep its profile disabled.

Select a root `index.html` and every local asset the page needs. The browser intercepts reads of `https://preview.invalid/` and maps them to the immutable snapshot. This address has no upstream server. The guest rejects other destinations, downloads, service workers and unsupported content. No debugging endpoint, HTML, JavaScript or shared directory crosses back to the app. This profile handles client-side pages. A server process, Python-to-browser bridge or a Windows-specific check requires a separately installed action and matching operator evidence.

The browser captures a 640 × 360 image and waits for the next input batch. Limit a frame to 1 MiB, a session to 150 frames and 96 MiB, and the input queue to 32 events. The host validates the PNG dimensions, chunk integrity and bounded scanlines, then produces a fresh image without metadata. The host retains only the latest image. Test all four arrow keys, Space, Enter, Escape and normalized pointer coordinates at the four corners. Confirm rejection of extra fields, oversized frames, an unknown key, an unexpected navigation and an unselected asset. Verify expiry, cancellation and worker cleanup separately. A normal close produces `preview_finished` with no test verdict.

## Example of a bounded CLI observation

Use a synthetic project that reads standard input, uppercases ASCII letters and preserves the line endings. An operator can install /opt/meridian/fixtures/ascii-uppercase-v1 with these two lines and mode 0755. The executable, interpreter path, flags and input filename are fixed in the image.

```sh
#!/bin/sh
exec /usr/bin/python3 -IB /run/meridian-input/filter.py
```

The selected project file filter.py can contain the following benign test implementation.

```python
import sys
sys.stdout.buffer.write(sys.stdin.buffer.read().upper())
```

Use the external vectors in the VM runbook. They check exact bytes for two inputs. They establish only those behaviors in this image. Changing stdout to a test-success message must fail both checks. Add another installed fixture to support another runtime, project structure, compilation step or test protocol. Inputs cannot select a host executable or request a new package.

## Qualification and failure handling

Before admitting a profile, boot it in a disposable environment independent of the app. Verify the virtio handshake, isolation controls, fixture outcomes, runtime versions, per-case cgroup teardown, scratch separation and complete guest poweroff. Use the resource, cancellation, lifecycle and isolation tests in the [supervisor runbook](general-chat-supervisor.md). Include a failing program, changed output, a program that emits plausible but incorrect verdict text, duplicate or missing observations, startup failure, power loss during a job and a failed cleanup. Withhold the profile whenever any control or test result is unknown. Retain the full signed qualification record outside both the guest and the chat database. Repeat it after changes to the image, dependencies, policy, host or fixtures.
