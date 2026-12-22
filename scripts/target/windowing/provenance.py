"""Run provenance: which code is actually serving this target.

A round of live exploration is only as trustworthy as the code under test.
The production ``:8766`` incident (#526: the listening process ran a *different*
checkout) showed that "I edited the repo" and "the server is running my edits"
are two different facts. This module records the second one at process start:

  - absolute checkout path (and the package root that was imported),
  - Git HEAD, branch, and a working-tree dirty summary,
  - process id and start time,
  - bind host/port,
  - a stable digest of the *source files that were imported*, so two checkouts
    at the same HEAD but different uncommitted edits are distinguishable.

Everything here is read-only and offline: no network, no writes, no target
mutation. ``git`` is optional — a checkout without it still reports the path,
PID, start time and source digest, with ``git_available=False``.

Consumers can call ``expected_mismatch`` to compare the server's provenance
with what the caller believes it launched (``expected_head``, ``expected_path``,
``expected_dirty``). A mismatch is reported, never auto-corrected: the point is
to refuse silently - testing the wrong build.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

__all__ = [
    "build_provenance",
    "expected_mismatch",
    "source_digest",
]

# This file is ``<checkout>/target/windowing/provenance.py``.
_PACKAGE_ROOT = Path(__file__).resolve().parents[1]   # <checkout>/target
_REPO_ROOT = _PACKAGE_ROOT.parent
if _REPO_ROOT.name == "scripts" and (_REPO_ROOT.parent / "SKILL.md").is_file():
    _REPO_ROOT = _REPO_ROOT.parent
_STARTED_AT = time.time()
_STARTED_MONOTONIC = time.monotonic()

# Files whose content defines the behavior under test. Paths are relative to
# the package root (``target/``); missing files are simply skipped, so a
# partial checkout still produces a digest of what is present.
_SOURCE_GLOBS = (
    "server.py",
    "automation/*.py",
    "windowing/*.py",
    "action_catalog/*.py",
    "action_dispatcher/*.py",
    "recording/*.py",
)


def _run_git(args: list[str], cwd: Path) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 127, ""


def _git_summary(root: Path) -> dict:
    rc, head = _run_git(["rev-parse", "HEAD"], root)
    if rc != 0 or not head:
        return {"git_available": False, "head": None, "branch": None,
                "dirty_files": None, "dirty_count": None}
    _, branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], root)
    _, porcelain = _run_git(["status", "--porcelain", "--untracked-files=no"],
                            root)
    dirty = [line for line in porcelain.splitlines() if line.strip()]
    return {
        "git_available": True,
        "head": head,
        "branch": branch or None,
        "dirty_files": dirty,
        "dirty_count": len(dirty),
    }


def _source_files() -> list[Path]:
    files: list[Path] = []
    for pattern in _SOURCE_GLOBS:
        for path in sorted(_PACKAGE_ROOT.glob(pattern)):
            if path.is_file():
                files.append(path)
    return files


def source_digest() -> str:
    """SHA-256 over the relative path + bytes of every behavior source file.

    Git HEAD does not change when a file is edited in place, so a HEAD + dirty
    flag pair cannot prove two processes run the same code. The digest can.
    """
    digest = hashlib.sha256()
    for path in _source_files():
        try:
            rel = "target/" + path.relative_to(_PACKAGE_ROOT).as_posix()
            digest.update(rel.encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        except (OSError, ValueError):
            continue
    return digest.hexdigest()


def build_provenance(*, host: str | None = None,
                     port: int | None = None) -> dict:
    """Snapshot of "which code is serving this process", captured at startup.

    The heavy parts (git calls, source hashing) run once and are cached in the
    returned dict; callers should call this at startup and store the result
    rather than calling it per request.
    """
    git = _git_summary(_REPO_ROOT)
    return {
        "ok": True,
        "checkout_path": str(_REPO_ROOT),
        "package_root": str(_PACKAGE_ROOT),
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "pid": os.getpid(),
        "started_at_epoch": round(_STARTED_AT, 3),
        "started_at_iso": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(_STARTED_AT)),
        "uptime_seconds_at_build": round(time.monotonic() - _STARTED_MONOTONIC, 3),
        "host": host,
        "port": port,
        "source_digest_sha256": source_digest(),
        "source_file_count": len(_source_files()),
        **git,
    }


def expected_mismatch(actual: dict, *,
                      expected_head: str | None = None,
                      expected_path: str | None = None,
                      expected_dirty: bool | None = None,
                      expected_digest: str | None = None) -> list[str]:
    """Compare server provenance with what the caller expected to launch.

    Returns human-readable mismatches (empty list = match). Unknown expectations
    (``None``) are not checked. This never mutates ``actual``.
    """
    problems: list[str] = []
    if expected_head:
        if not actual.get("git_available"):
            problems.append(
                "expected HEAD %s but the serving checkout has no git metadata"
                % expected_head)
        elif not str(actual.get("head") or "").startswith(expected_head):
            problems.append(
                "expected HEAD %s, serving HEAD is %s"
                % (expected_head, actual.get("head")))
    if expected_path:
        want = os.path.realpath(expected_path)
        have = actual.get("checkout_path")
        if have is None or os.path.realpath(str(have)) != want:
            problems.append(
                "expected checkout %s, serving checkout is %s"
                % (expected_path, have))
    if expected_dirty is not None:
        serving_dirty = bool((actual.get("dirty_count") or 0) > 0)
        if serving_dirty != bool(expected_dirty):
            problems.append(
                "expected dirty=%s, serving dirty=%s (%s changed files)"
                % (expected_dirty, serving_dirty, actual.get("dirty_count")))
    if expected_digest:
        serving = actual.get("source_digest_sha256")
        if serving != expected_digest:
            problems.append(
                "expected source digest %s, serving digest is %s"
                % (expected_digest, serving))
    return problems
