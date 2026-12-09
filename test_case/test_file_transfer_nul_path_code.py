"""Guard: transfer sandbox path parsing must fail with a stable error code, not a raw exception.

Found live in exploration round 34 (2026-12-05): a NUL byte in `relative_path`
escalates as a bare ValueError from `Path.resolve`/`os.stat`, so all three
transfer tools return `{"ok": false, "raw": "Error calling tool ... embedded
null byte"}` instead of the documented `{ok, error_code, error}` envelope.
"""

from __future__ import annotations

import base64

import pytest

from target import file_transfer


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


@pytest.fixture(autouse=True)
def isolated_transfer_root(tmp_path, monkeypatch):
    monkeypatch.setenv("EDR_WD_TRANSFER_DIR", str(tmp_path / "transfers"))


NUL_PATH = "nested/a\x00b.bin"


def test_upload_nul_path_returns_stable_code():
    result = file_transfer.upload_chunk(NUL_PATH, _b64(b"x"))
    assert result["ok"] is False
    assert result.get("error_code") == "invalid_path", result


def test_download_nul_path_returns_stable_code():
    result = file_transfer.download_chunk(NUL_PATH)
    assert result["ok"] is False
    assert result.get("error_code") == "invalid_path", result


def test_stat_nul_path_returns_stable_code():
    result = file_transfer.stat_file(NUL_PATH)
    assert result["ok"] is False
    assert result.get("error_code") == "invalid_path", result
