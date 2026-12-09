#!/usr/bin/env python3
"""Live capture regression: two Python servers must not retain ReplayKit state.

Run on an authorized local macOS GUI session. Frames stay in memory and are
discarded; this script never prints or retains screen contents. Each worker
has a deadline, and footprint growth is checked after capture and idle.
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import json
from pathlib import Path
import subprocess
import sys
import time


def footprint() -> int:
    import os
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    buffer = ctypes.create_string_buffer(1024)
    library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    if library.proc_pid_rusage(os.getpid(), 0, ctypes.byref(buffer)):
        raise OSError("proc_pid_rusage failed")
    # rusage_info_v0: uuid[16], then seven uint64 fields before phys_footprint.
    return int.from_bytes(buffer.raw[72:80], sys.byteorder)


def live_malloc_bytes() -> int:
    class Statistics(ctypes.Structure):
        _fields_ = [("blocks", ctypes.c_uint), ("in_use", ctypes.c_size_t),
                    ("peak", ctypes.c_size_t), ("allocated", ctypes.c_size_t)]
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    library.malloc_zone_statistics.argtypes = [ctypes.c_void_p, ctypes.POINTER(Statistics)]
    stats = Statistics()
    library.malloc_zone_statistics(None, ctypes.byref(stats))
    return stats.in_use


def worker(count: int, idle: float) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from target.automation.macos_accessibility import MacOSAccessibilityBackend

    backend = MacOSAccessibilityBackend()
    # Warm up lazy PNG imports and the byte/base64 allocator before measuring
    # repeated-call growth. Cold-start allocation is not a leak slope.
    cold = footprint()
    for _ in range(10):
        result = backend.screenshot()
        if result.get("ok") is not True:
            raise RuntimeError(result.get("error", "warmup capture failed"))
        del result
        time.sleep(0.1)  # Allow the other simulated server to acquire its slot.
    gc.collect()
    baseline = footprint()
    baseline_live = live_malloc_bytes()
    samples = [baseline]
    for index in range(count):
        result = backend.screenshot()
        if result.get("ok") is not True:
            raise RuntimeError(result.get("error", "capture failed"))
        del result
        time.sleep(0.1)
        if (index + 1) % 5 == 0:
            gc.collect()
            samples.append(footprint())
    after = footprint()
    time.sleep(idle)
    final = footprint()
    final_live = live_malloc_bytes()
    growth = max(samples + [after, final]) - baseline
    print(json.dumps({"captures": count, "warmup_captures": 10,
                      "cold_bytes": cold, "baseline_bytes": baseline,
                      "after_bytes": after, "idle_bytes": final,
                      "baseline_live_malloc_bytes": baseline_live,
                      "final_live_malloc_bytes": final_live,
                      "peak_growth_bytes": growth, "samples_bytes": samples}), flush=True)
    # Footprint also includes freed large allocations awaiting kernel reclaim
    # (vmmap: MALLOC_LARGE (empty)). Check the live heap separately, and cap
    # temporary/cache growth rather than mistaking it for live retained data.
    if (growth > 192 * 1024 * 1024 or final > after + 8 * 1024 * 1024
            or final_live > baseline_live + 16 * 1024 * 1024):
        raise RuntimeError("capture footprint did not remain bounded")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--idle", type=float, default=15)
    parser.add_argument("--worker", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("requires macOS")
    if args.worker:
        worker(args.count, args.idle)
        return
    command = [sys.executable, str(Path(__file__).resolve()), "--worker",
               "--count", str(args.count), "--idle", str(args.idle)]
    children = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(2)]
    deadline = time.monotonic() + args.count * 2 * 10 + args.idle + 30
    try:
        for child in children:
            out, err = child.communicate(timeout=max(0.1, deadline - time.monotonic()))
            print(out.strip())
            if child.returncode:
                raise RuntimeError(err[-2000:])
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()


if __name__ == "__main__":
    main()
