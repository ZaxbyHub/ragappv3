"""Diagnostic only: exercise the unchanged watchdog with two real wedged workers."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FIXTURE = '''import os
import threading
from pathlib import Path


def record(name):
    Path(__file__).with_name(name + '.pid').write_text(str(os.getpid()))


def test_wedge_alpha():
    record('test_wedge_alpha')
    threading.Event().wait()


def test_wedge_beta():
    record('test_wedge_beta')
    threading.Event().wait()
'''


def running(pid):
    if os.name != 'nt':
        path = Path(f'/proc/{pid}/stat')
        return path.exists() and path.read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:
            return False
        raise ctypes.WinError(error)
    try:
        state = kernel.WaitForSingleObject(handle, 0)
        if state not in (0, 258):
            raise ctypes.WinError(ctypes.get_last_error())
        return state == 258
    finally:
        kernel.CloseHandle(handle)


def main():
    out = Path(sys.argv[1]).resolve()
    out.mkdir(parents=True)
    watchdog = Path(__file__).resolve().parents[2] / 'ci_backend_watchdog.py'
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fixture = root / 'test_watchdog_probe_wedges.py'
        fixture.write_text(FIXTURE, encoding='utf-8')
        config = root / 'pytest.ini'
        config.write_text('[pytest]\n', encoding='ascii')
        env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1',
               'PYTEST_ADDOPTS': '', 'PYTEST_PLUGINS': '', 'PYTHONIOENCODING': 'utf-8'}
        args = [sys.executable, str(watchdog), '--quiet-window', '30',
                '--poll-interval', '1', '--hard-deadline', '90', '--',
                sys.executable, '-m', 'pytest', '-p', 'xdist.plugin',
                '-c', str(config), '-v', '-n', '2', fixture.name]
        with (out / 'watchdog.log').open('wb') as log:
            proc = subprocess.run(args, cwd=root, env=env, stdout=log,
                                  stderr=subprocess.STDOUT, timeout=170, check=False)
        names = ('test_wedge_alpha', 'test_wedge_beta')
        pids = {name: int((root / (name + '.pid')).read_text()) for name in names
                if (root / (name + '.pid')).is_file()}
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(map(running, pids.values())):
            time.sleep(0.2)
        gone = all(not running(pid) for pid in pids.values())
    log = (out / 'watchdog.log').read_text(encoding='utf-8', errors='replace')
    parts = re.split(r'^--- (?:py-spy dump|faulthandler stacks) pid (\d+)[^\n]*---\s*$', log, flags=re.M)
    stacks = dict(zip(map(int, parts[1::2]), parts[2::2]))
    captured = {name: bool(re.search(
        rf'(?m)^\s*(?:{name}\s*\(.*test_watchdog_probe_wedges\.py:\d+\)'
        rf'|File "[^"\n]*test_watchdog_probe_wedges\.py", line \d+ in {name}\b)',
        stacks.get(pid, '')))
        for name, pid in pids.items()}
    exercised = (len(set(pids.values())) == 2 and gone and proc.returncode == 88
                 and 'WATCHDOG-FIRED: quiet arm:' in log)
    result = {'platform': sys.platform, 'python': sys.version.split()[0],
              'argv': args, 'worker_pids': pids, 'watchdog_exit': proc.returncode,
              'dump_pids': sorted(stacks), 'capture_by_worker': captured,
              'workers_terminated': gone, 'probe_exercised': exercised,
              'qualified': sys.platform == 'win32' and exercised and all(captured.values())}
    (out / 'receipt.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result), flush=True)
    return 0 if result['qualified'] else 1 if exercised else 2


if __name__ == '__main__':
    raise SystemExit(main())
