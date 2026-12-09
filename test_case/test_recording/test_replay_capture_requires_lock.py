"""D52 guard: replay_capture must never frame an unlocked window.

Before this gate, `replay_capture` took `_backend`'s current frame with no
lock check at all: on both platforms it returned a full PNG while
`get_window_lock` reported `locked:false`, and it followed an unlocked
`connect`.  Replay evidence is only meaningful when it names the window that
was actually acted on, so the tool now refuses with
`replay_capture_lock_required`.
"""
from __future__ import annotations

import base64
import io
import json

import pytest
from PIL import Image

import target.server as server


pytestmark = pytest.mark.unit


def _png() -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), (255, 255, 255)).save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


class _Backend:
    def __init__(self, verify):
        self._verify = verify
        self.screenshots = 0

    def get_window_lock(self):
        return {"ok": True, "locked": False, "lock": None}

    def verify_window_lock(self, activate=True):
        return self._verify

    def protected_rectangles(self):
        return []

    def list_windows(self):
        return {"ok": True, "windows": []}

    def screenshot(self, _=None):
        self.screenshots += 1
        return {"ok": True, "capture_scope": "window", "origin": [0, 0],
                "image_b64": _png()}


@pytest.fixture
def backend(monkeypatch):
    def install(verify):
        fake = _Backend(verify)
        monkeypatch.setattr(server, "_backend", fake)
        return fake
    return install


@pytest.mark.parametrize("verify", [
    {"ok": True, "locked": False},
    {"ok": False, "locked": True, "error": "Window lock mismatch"},
    {"ok": False, "locked": False, "error": "foreground changed"},
])
def test_replay_capture_refuses_without_a_verified_window_lock(backend, verify):
    fake = backend(verify)

    result = json.loads(server.replay_capture())

    assert result["ok"] is False
    assert result["code"] == "replay_capture_lock_required"
    assert fake.screenshots == 0, "screenshot taken despite an unverified lock"


def test_replay_capture_captures_while_the_lock_is_verified(backend):
    fake = backend({"ok": True, "locked": True,
                    "active": {"handle": 7}, "lock": {"handle": 7}})

    result = json.loads(server.replay_capture())

    assert result["ok"] is True
    assert result["capture_scope"] == "window"
    assert fake.screenshots == 1
