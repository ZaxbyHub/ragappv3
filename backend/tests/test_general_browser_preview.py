"""Offline preview protocol tests, independent of a real browser or VM."""

import importlib.util
import io
import json
import struct
import threading
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from general_runner import preview, qemu
from general_runner.driver import InputFile


def _guest(name):
    path = Path(__file__).resolve().parents[2] / "deployment/general-runner/guest" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"guest_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _image(width=640):
    header = struct.pack(">IIBBBBB", width, 360, 8, 2, 0, 0, 0)
    black = zlib.compress(bytes((640 * 3 + 1) * 360))
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) + _chunk(b"IDAT", black) + _chunk(b"IEND", b"")


def _framed(data):
    return struct.pack(">I", len(data)) + data


def test_reserved_profile_has_no_test_vectors_and_leaves_cli_limits_intact():
    agent = _guest("agent")
    profile = {"id": preview.PROFILE, "qualified": True, "dependencies": "pinned browser",
               "label": "Preview", "cases": []}
    action = qemu._fixture(profile, "0" * 64)
    document = b"<h1>Offline</h1>"
    raw = qemu._message((InputFile("index.html", document),), action)
    assert agent.unpack(raw) == (preview.PROFILE, {"index.html": document}, {})
    assert action.profile["required_checks"] == ["manual-preview"]
    with pytest.raises(ValueError):
        qemu._fixture({**profile, "id": "cli"}, "0" * 64)
    with pytest.raises(ValueError):
        qemu._fixture({**profile, "cases": [{"id": "spoof"}]}, "0" * 64)
    command = agent._argv(agent.ACTIONS / preview.PROFILE, "browser")
    assert "--property=RestrictAddressFamilies=AF_UNIX" in command
    assert "--property=PrivateNetwork=yes" in command
    cli = agent._argv(agent.ACTIONS / "filter", "cli")
    assert "--property=RestrictNamespaces=yes" in cli
    assert "--property=TasksMax=64" in cli
    assert any("@network-io" in arg for arg in cli)


def test_offline_browser_only_serves_selected_tree_and_sends_bounded_input(tmp_path, monkeypatch):
    browser = _guest("browser")
    monkeypatch.setattr(browser, "ROOT", tmp_path.resolve())
    (tmp_path / "index.html").write_text("<main>hi</main>")
    (tmp_path / "a b.mjs").write_text("export const n = 1")
    assert browser.asset(browser.ORIGIN + "/")[0] == tmp_path / "index.html"
    assert browser.asset(browser.ORIGIN + "/a%20b.mjs?v=3")[1].startswith("text/javascript")
    for path in ("//index.html", "/missing", "/%2e%2e/secret.js", "/%5cindex.html", "/%00.js"):
        assert browser.asset(browser.ORIGIN + path) is None
    assert browser.asset("https://outside.invalid/index.html") is None
    route = Mock()
    route.request = SimpleNamespace(method="GET", url=browser.ORIGIN + "/")
    browser.serve(route)
    assert "default-src 'none'" in route.fulfill.call_args.kwargs["headers"]["Content-Security-Policy"]
    route.request.method = "POST"
    browser.serve(route)
    route.abort.assert_called_once()
    page = Mock()
    page.url = browser.ORIGIN + "/"
    image = _image()
    page.screenshot.return_value = image
    output = io.BytesIO()
    events = [{"kind": "click", "x": 4096, "y": 0},
              {"kind": "keydown", "key": " "}, {"kind": "keyup", "key": " "}]
    browser.render(page, io.BytesIO(json.dumps(events).encode() + b"\nnull\n"), output)
    assert output.getvalue() == _framed(image) * 2
    page.mouse.click.assert_called_once_with(639, 0)
    page.keyboard.down.assert_called_once_with("Space")
    page.keyboard.up.assert_called_once_with("Space")
    for invalid in ({"kind": "click", "x": True, "y": 0}, {"kind": "text", "key": "a"},
                    {"kind": "keyup", "key": "Enter", "other": 1}):
        with pytest.raises(ValueError):
            browser.dispatch(page, invalid)


def test_preview_rejects_bad_geometry_truncation_excess_events_and_use_after_cancel():
    cancelled = threading.Event()
    viewer = preview.Preview("run", cancelled)
    with pytest.raises(ValueError):
        viewer.frame()
    image = _image()
    oversized = _chunk(b"IDAT", zlib.compress(bytes(2_000_000)))
    for bad in (_image(320), image[:-1], image + b"extra", image[:-1] + b"0",
                image[:33] + oversized + image[-12:]):
        with pytest.raises(ValueError):
            viewer._publish(bad)
    viewer._publish(image)
    assert viewer.frame() == preview._canonical_png(image)
    event = {"kind": "click", "x": 4096, "y": 0}
    for _ in range(32):
        viewer.input(event)
    with pytest.raises(ValueError):
        viewer.input(event)
    assert json.loads(viewer._take()) == [event] * 32
    assert viewer._take() == b"[]\n"
    cancelled.set()
    with pytest.raises(ValueError):
        viewer.frame()
    with pytest.raises(ValueError):
        viewer.input(event)


def test_guest_relay_and_host_confirm_normal_close(monkeypatch):
    guest = _guest("agent")
    image = _image()
    channel = Mock()
    channel.read.return_value = b"null\n"
    channel.write.side_effect = len
    sink = io.BytesIO()
    guest._relay(channel, io.BytesIO(_framed(image)), sink, time.monotonic() + 5)
    assert sink.getvalue() == b"null\n"
    assert b"".join(bytes(call.args[0]) for call in channel.write.call_args_list) == _framed(image)
    viewer = preview.Preview("run", threading.Event())
    # A modelled pipe lets the protocol run on Windows too. No child is launched.
    reader = io.BytesIO(b"READY\n" + _framed(image) + bytes(4))
    writer = io.BytesIO()
    monkeypatch.setattr(preview, "os", SimpleNamespace(set_blocking=lambda *_: None))
    monkeypatch.setattr(viewer, "_read", lambda _, n, deadline: reader.read(n))
    monkeypatch.setattr(viewer, "_write", lambda _, data, deadline: writer.write(data))
    stream = SimpleNamespace(fileno=lambda: 1)
    ready = Mock()
    assert viewer.exchange(stream, stream, b"snapshot\n", time.monotonic() + 3, ready)
    ready.assert_called_once()
    assert writer.getvalue() == b"snapshot\nnull\n"
    assert viewer.frame() == preview._canonical_png(image)
