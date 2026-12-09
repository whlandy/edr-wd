"""Guard for round-68 duplicate enumeration with 2+ same-titled windows (D115).

Live shape (workspace server :8767, temp Chrome profile window pair, pid 38509):

  System Events  -> ["EDR-GA-PROBE-R68C - Google Chrome",
                     "EDR-GA-PROBE-R68C - Google Chrome"]
  CGWindowList   -> [4582 "EDR-GA-PROBE-R68C", 4575 "EDR-GA-PROBE-R68C"]

`list_windows` returned FOUR rows for those two native windows: the two CG
windows (correct) plus two System Events copies with handle=None that the
multi-window branch failed to remove.

Root cause: round-67's D114 fix groups by the normalized `_merge_key` (which
strips the documented " - <App Name>" suffix), but the branch that keeps
distinct CG windows still filters the surviving System Events rows on the RAW
title/pair:

    windows = [item for item in windows
               if (item.get("pid"), item.get("window_title")) != key]

With a Chrome-family title the raw pair is `(pid, "X - Google Chrome")`, which
never equals the normalized key `(pid, "X")`, so no System Events row is
removed and each one becomes an extra handle-less window. The single-window
case (round-67 D114) never exercised this branch.

Fixed shape: use `_merge_key(item) != key` so the removal matches the
grouping. Same-title windows still stay distinct (they carry distinct native
handles); only the un-joined System Events copies disappear.
"""
from __future__ import annotations

from typing import Iterator

import pytest

import target.automation.macos_accessibility as mod
from target.automation.macos_accessibility import MacOSAccessibilityBackend


def _cg(handle: int, title: str, pid: int = 999, app: str = "Google Chrome") -> dict:
    return {
        "app_name": app,
        "class_name": app,
        "pid": pid,
        "window_title": title,
        "title": title,
        "handle": handle,
        "rectangle": {"x": handle, "y": 0, "w": 800, "h": 600},
    }


@pytest.fixture
def patched(monkeypatch) -> Iterator[None]:
    """Route System Events + CGWindowList through injected rows."""
    yield


def _enumerate(monkeypatch, se_rows, cg_rows) -> dict:
    se_out = "".join("\t".join(row) + "\n" for row in se_rows)
    monkeypatch.setattr(mod, "_run_osascript",
                        lambda script, timeout=None: (0, se_out))
    backend = MacOSAccessibilityBackend.__new__(MacOSAccessibilityBackend)
    monkeypatch.setattr(backend, "_list_windows_cg",
                        lambda **kw: [dict(row) for row in cg_rows])
    return backend.list_windows()


def test_two_same_titled_windows_are_not_duplicated(monkeypatch):
    """Two real same-title Chrome windows must enumerate as exactly two rows,
    each with its own native handle and no un-joined System Events copy."""
    out = _enumerate(
        monkeypatch,
        [("Google Chrome", "999", "New Tab - Google Chrome"),
         ("Google Chrome", "999", "New Tab - Google Chrome")],
        [_cg(11, "New Tab"), _cg(12, "New Tab")],
    )
    windows = out["windows"]
    assert out["count"] == 2, [w.get("handle") for w in windows]
    handles = sorted(w.get("handle") for w in windows)
    assert handles == [11, 12]
    assert all(w.get("rectangle") is not None for w in windows)
    assert not any(w.get("handle") is None for w in windows)


def test_single_window_with_app_suffix_still_merges(monkeypatch):
    """round-67 D114 must keep working: one on-screen window joins its System
    Events copy instead of listing twice with a null handle."""
    out = _enumerate(
        monkeypatch,
        [("Google Chrome", "999", "New Tab - Google Chrome")],
        [_cg(267, "New Tab")],
    )
    windows = out["windows"]
    assert out["count"] == 1, windows
    assert windows[0]["handle"] == 267
    assert windows[0]["source"] == "system_events+cgwindowlist"


def test_unrelated_title_ending_in_dash_word_is_not_fuzzed(monkeypatch):
    """Only a suffix equal to the app name is stripped. A title that merely
    ends in " - Something Else" must not be normalized into a false join."""
    out = _enumerate(
        monkeypatch,
        [("Google Chrome", "999", "Docs - My Notes")],
        [_cg(267, "Docs - My Notes")],
    )
    windows = out["windows"]
    assert out["count"] == 1, windows
    assert windows[0]["handle"] == 267
