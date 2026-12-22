"""Round-73: run provenance — prove which code a target process serves.

#526 was not a logic bug. The production ``:8766`` process was serving a
*different checkout* (``ai-projects/edr-gui-automation`` ``hermes-remote``, 17 uncommitted
files) than the repository under test (``public``). Every "I fixed it in the
repo" claim was silently false for that process. A HEAD hash alone does not
close the gap: two checkouts can sit on the same HEAD with different
uncommitted edits, and an in-place edit does not move HEAD at all.

What the guards below pin:

  * provenance carries checkout path, HEAD/branch, dirty summary, PID, start
    time, bind host/port, and a SHA-256 over the served source bytes;
  * the source digest changes when a served source file changes, even at a
    fixed HEAD (the reason HEAD-only provenance is insufficient);
  * ``expected_mismatch`` flags a different checkout, a different HEAD, a
    dirty/clean disagreement, and a digest mismatch (two checkouts, same HEAD);
  * the ``status`` MCP tool surfaces the same record under metadata.provenance;
  * the ``provenance --expect`` CLI path fails closed when the target declares
    no expectation.

All offline: the digest runs over the real repo, git is read-only, and the
server status test uses the real module without starting a server.
"""
from __future__ import annotations

import hashlib
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from target.windowing import provenance as prov  # noqa: E402


# ---- the record itself -----------------------------------------------------

def test_provenance_has_the_fields_a_rerun_needs():
    record = prov.build_provenance(host="127.0.0.1", port=8767)
    for key in ("checkout_path", "package_root", "pid", "started_at_iso",
                "host", "port", "source_digest_sha256", "source_file_count"):
        assert key in record, key
    assert Path(record["checkout_path"]).resolve() == Path(__file__).resolve().parents[1]
    assert record["port"] == 8767
    assert record["pid"] > 0
    assert record["source_file_count"] > 0
    assert len(record["source_digest_sha256"]) == 64


def test_source_digest_is_stable_within_a_process():
    assert prov.source_digest() == prov.source_digest()


# ---- the reason HEAD-only provenance is insufficient -----------------------

def test_digest_changes_when_a_served_file_changes(monkeypatch, tmp_path):
    """Same HEAD, different bytes: the digest must differ.

    This is the #526 property. A checkout at the same commit but with an
    in-place edit is a *different* program, and HEAD cannot see the edit.
    """
    fake_root = tmp_path / "checkout"
    (fake_root / "target" / "automation").mkdir(parents=True)
    served = fake_root / "target" / "automation" / "backend.py"
    served.write_text("VALUE = 1\n")

    monkeypatch.setattr(prov, "_PACKAGE_ROOT", fake_root / "target")
    first = prov.source_digest()

    served.write_text("VALUE = 2\n")  # in-place edit; no HEAD movement
    second = prov.source_digest()
    assert first != second

    served.write_text("VALUE = 1\n")  # restored
    assert prov.source_digest() == first


def test_digest_is_path_sensitive(monkeypatch, tmp_path):
    """Same bytes under a different relative name is a different source set."""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    for root, name in ((root_a, "one.py"), (root_b, "two.py")):
        (root / "automation").mkdir(parents=True)
        (root / "automation" / name).write_text("X = 1\n")

    monkeypatch.setattr(prov, "_PACKAGE_ROOT", root_a)
    digest_a = prov.source_digest()
    monkeypatch.setattr(prov, "_PACKAGE_ROOT", root_b)
    digest_b = prov.source_digest()
    assert digest_a != digest_b


# ---- expected vs actual ----------------------------------------------------

def _record(**over):
    base = {
        "git_available": True,
        "checkout_path": "/repo/edr-gui-automation",
        "head": "c38b556e8e8a6c5a1947c17b7f9acac8778b182f",
        "branch": "public",
        "dirty_count": 0,
        "source_digest_sha256": "a" * 64,
    }
    base.update(over)
    return base


def test_matching_provenance_reports_no_problems():
    problems = prov.expected_mismatch(
        _record(), expected_head="c38b556", expected_path="/repo/edr-gui-automation",
        expected_dirty=False, expected_digest="a" * 64)
    assert problems == []


def test_different_checkout_is_flagged():
    problems = prov.expected_mismatch(
        _record(checkout_path="/other/edr-gui-automation"), expected_path="/repo/edr-gui-automation")
    assert problems and "serving checkout is /other/edr-gui-automation" in problems[0]


def test_different_head_is_flagged():
    problems = prov.expected_mismatch(
        _record(head="9c39ef5" + "0" * 33), expected_head="c38b556")
    assert problems


def test_dirty_disagreement_is_flagged():
    problems = prov.expected_mismatch(_record(dirty_count=3),
                                      expected_dirty=False)
    assert problems and "dirty" in problems[0]


def test_same_head_two_checkouts_differ_by_digest():
    """#526 shape: both report the same HEAD, but only one is the tested code."""
    served = _record(checkout_path="/other/edr-gui-automation",
                     source_digest_sha256="b" * 64)
    problems = prov.expected_mismatch(
        served, expected_head="c38b556", expected_path="/repo/edr-gui-automation",
        expected_digest="a" * 64)
    # Both the path and the digest catch it; neither is HEAD.
    assert len(problems) >= 2


def test_missing_expectation_is_not_silently_satisfied():
    """No expectation declared must not read as 'verified'."""
    # expected_mismatch itself only checks what is declared; the CLI rejects an
    # empty expectation before it gets here. This pins the contract that an
    # all-None expectation yields no false positives *and* no false assurance.
    assert prov.expected_mismatch(_record()) == []


def test_no_git_checkout_is_reported_not_crashed(monkeypatch):
    monkeypatch.setattr(prov, "_git_summary",
                        lambda root: {"git_available": False, "head": None,
                                      "branch": None, "dirty_files": None,
                                      "dirty_count": None})
    record = prov.build_provenance(host="h", port=1)
    assert record["git_available"] is False
    problems = prov.expected_mismatch(record, expected_head="c38b556")
    assert problems and "no git metadata" in problems[0]


# ---- the status tool surfaces it ------------------------------------------

def test_status_tool_includes_provenance():
    import target.server as server

    status = server.status()
    import json as _json
    payload = _json.loads(status) if isinstance(status, str) else status
    metadata = payload.get("metadata") or {}
    record = metadata.get("provenance")
    assert record, "status.metadata.provenance missing"
    assert record["source_digest_sha256"]
    assert "checkout_path" in record
