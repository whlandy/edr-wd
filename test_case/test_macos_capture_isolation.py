"""Regression coverage for the macOS 26 replayd reconnection memory incident."""

import base64
import io
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from PIL import Image

from target.automation import macos_capture as capture
from target.automation.macos_accessibility import MacOSAccessibilityBackend

pytestmark = [pytest.mark.unit, pytest.mark.skipif(sys.platform == "win32", reason="macOS / POSIX capture lifecycle")]


@pytest.fixture
def private_home(monkeypatch, tmp_path):
    monkeypatch.setattr(capture.Path, "home", lambda: tmp_path)
    return tmp_path


def _png():
    stream = io.BytesIO()
    Image.new("RGB", (80, 60)).save(stream, "PNG")
    return stream.getvalue()


def test_capture_uses_isolated_utility_and_preserves_retina_pixels(monkeypatch, private_home):
    paths = []

    def run(command, **kwargs):
        assert command[:4] == ["/usr/sbin/screencapture", "-x", "-t", "png"]
        assert command[4] == "-R-10,20,40,30"
        assert 0 < kwargs["timeout"] <= capture.CAPTURE_TIMEOUT_SECONDS
        path = Path(command[-1])
        assert path.parent.stat().st_mode & 0o777 == 0o700
        paths.append(path)
        path.write_bytes(_png())
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(capture.subprocess, "run", run)
    assert capture.capture_png((-10, 20, 40, 30)) == (_png(), 80, 60)
    assert not paths[0].parent.exists()


@pytest.mark.parametrize("failure", ["exit", "invalid", "oversize"])
def test_failure_cleans_raw_frame_and_releases_slot(monkeypatch, private_home, failure):
    paths = []

    def run(command, **kwargs):
        path = Path(command[-1])
        paths.append(path)
        path.write_bytes(b"invalid" if failure == "invalid" else _png())
        return subprocess.CompletedProcess(command, 1 if failure == "exit" else 0)

    monkeypatch.setattr(capture.subprocess, "run", run)
    if failure == "oversize":
        monkeypatch.setattr(capture, "MAX_PNG_BYTES", 1)
    with pytest.raises((RuntimeError, ValueError, OSError)):
        capture.capture_png()
    assert not paths[0].parent.exists()
    with capture._capture_slot(time.monotonic() + 0.2):
        pass


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS capture lock")
def test_cross_process_lock_has_bounded_wait(private_home):
    lock = private_home / ".edr-gui-automation" / "screencapture.lock"
    lock.parent.mkdir()
    script = "import fcntl,sys,time; f=open(sys.argv[1],'w'); fcntl.flock(f,fcntl.LOCK_EX); print('locked',flush=True); time.sleep(10)"
    child = subprocess.Popen([sys.executable, "-c", script, str(lock)], stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline().strip() == b"locked"
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            with capture._capture_slot(start + 0.15):
                pytest.fail("another process still owns the lock")
        assert time.monotonic() - start < 1
    finally:
        child.terminate()
        child.wait(timeout=3)


def test_hung_capture_is_killed_reaped_and_cleaned(monkeypatch, private_home):
    real_run = subprocess.run
    pid_file = private_home / "child.pid"
    paths = []
    monkeypatch.setattr(capture, "CAPTURE_TIMEOUT_SECONDS", 0.5)

    def run(command, **kwargs):
        paths.append(Path(command[-1]))
        script = "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(20)"
        return real_run([sys.executable, "-c", script, str(pid_file)], **kwargs)

    monkeypatch.setattr(capture.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        capture.capture_png()
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not paths[0].parent.exists()


def test_backend_keeps_window_scope_and_saved_png(monkeypatch, tmp_path):
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    backend._connected_window_snapshot = {"rectangle": {"x": -10, "y": 20, "w": 40, "h": 30}}
    monkeypatch.setattr(backend, "_refresh_connected_window_rectangle", lambda: True)
    rectangles = []

    def frame(rectangle):
        rectangles.append(rectangle)
        return _png(), 80, 60

    monkeypatch.setattr("target.automation.macos_accessibility.capture_png", frame)
    path = tmp_path / "saved.png"
    result = backend.screenshot(str(path))
    assert result["ok"] is True
    assert result["capture_scope"] == "window"
    assert result["origin"] == [-10, 20]
    assert rectangles == [(-10, 20, 40, 30)]
    assert path.read_bytes() == base64.b64decode(result["image_b64"]) == _png()


def test_backend_timeout_returns_failure_without_native_fallback(monkeypatch):
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)

    def fail(_rectangle):
        raise TimeoutError("capture deadline exceeded")

    monkeypatch.setattr("target.automation.macos_accessibility.capture_png", fail)
    result = backend.screenshot()
    assert result["ok"] is False
    assert "deadline exceeded" in result["error"]
