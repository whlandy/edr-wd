"""Bounded, process-isolated screen capture for long-lived macOS servers.

On macOS 26, CGWindowListCreateImage proxies through ScreenCaptureKit /
ReplayKit. Multiple unbundled Python servers using the same executable can
replace each other's replayd connection, then reconnect indefinitely and
retain native objects even after a tool call finishes. Never call that API
in the server. The OS utility owns all native capture state and exits after
one frame. A per-user file lock also serializes capture across checkouts.
"""

from __future__ import annotations

import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
from contextlib import contextmanager

from PIL import Image


CAPTURE_TIMEOUT_SECONDS = 10.0
MAX_PNG_BYTES = 64 * 1024 * 1024


@contextmanager
def _capture_slot(deadline: float):
    import fcntl  # macOS only; keep offline Windows imports working.

    root = Path.home() / ".edr-gui-automation"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(root / "screencapture.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("screen capture busy: deadline exceeded")
                time.sleep(min(0.05, remaining))
        yield
    finally:
        os.close(fd)  # Releases the lock even after timeout or decode failure.


def capture_png(rectangle: tuple[int, int, int, int] | None = None) -> tuple[bytes, int, int]:
    """Capture visible pixels, returning PNG bytes and actual pixel dimensions.

    Temporary raw pixels are private (0700 directory) and always removed.
    Queueing and subprocess execution share one deadline. subprocess.run
    kills and reaps the utility on timeout; no native state stays in Python.
    """
    if rectangle is not None:
        if len(rectangle) != 4 or any(type(v) is not int for v in rectangle):
            raise ValueError("capture rectangle must contain four integers")
        if rectangle[2] <= 0 or rectangle[3] <= 0:
            raise ValueError("capture rectangle must have positive dimensions")
    deadline = time.monotonic() + CAPTURE_TIMEOUT_SECONDS
    with _capture_slot(deadline), tempfile.TemporaryDirectory(prefix="edr-ga-capture-") as directory:
        output = Path(directory) / "frame.png"
        command = ["/usr/sbin/screencapture", "-x", "-t", "png"]
        command.append("-m" if rectangle is None else "-R" + ",".join(map(str, rectangle)))
        command.append(str(output))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("screen capture deadline exceeded")
        result = subprocess.run(command, capture_output=True, timeout=remaining, check=False)
        if result.returncode != 0:
            raise RuntimeError(f"screencapture failed (exit {result.returncode}); check Screen Recording permission")
        size = output.stat().st_size
        if not 0 < size <= MAX_PNG_BYTES:
            raise ValueError("screen capture PNG is empty or exceeds 64 MiB")
        png = output.read_bytes()
        with Image.open(io.BytesIO(png)) as image:
            if image.format != "PNG":
                raise ValueError("screen capture did not return PNG")
            width, height = image.size
            image.verify()
        return png, width, height
