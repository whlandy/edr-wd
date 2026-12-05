#!/usr/bin/env python3
"""Create/list/close one throwaway System Events window for exploration probes.

The window is owned by a scratch osascript process (UserNotificationCenter),
carries a caller-supplied title so it is unmistakable test data, and is closed
by this script's own `close` action. Exploration harness only; not part of the
product surface.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys

SCRIPT = """
tell application "System Events"
  if (count of (application processes whose name is "{owner}")) is 0 then
    error "owner process not running"
  end if
  tell (first application process whose name is "{owner}")
    set targetPosition to {{{x}, {y}}}
    set targetSize to {{{w}, {h}}}
    repeat with attempt from 1 to 20
      set win to make new window with properties {{title:"{title}", position:targetPosition, size:targetSize}}
      delay 0.15
      try
        set actualSize to size of win
        if (item 1 of actualSize) >= {w} and (item 2 of actualSize) >= {h} then
          return "ok" & tab & (id of win as string) & tab & (position of win as string) & tab & (size of win as string)
        end if
      end try
      try
        delete win
      end try
      delay 0.15
    end repeat
    error "could not create a window of the requested size"
  end tell
end tell
"""

CLOSE_SCRIPT = """
tell application "System Events"
  tell (first application process whose name is "{owner}")
    set killed to 0
    repeat with win in (every window whose title is "{title}")
      try
        delete win
        set killed to killed + 1
      end try
    end repeat
    return killed as string
  end tell
end tell
"""


def run(script: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["osascript", "-e", script], capture_output=True, text=True, timeout=30
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["create", "close"])
    parser.add_argument("--title", required=True)
    parser.add_argument("--owner", default="UserNotificationCenter")
    parser.add_argument("--x", type=int, default=760)
    parser.add_argument("--y", type=int, default=360)
    parser.add_argument("--w", type=int, default=520)
    parser.add_argument("--h", type=int, default=300)
    args = parser.parse_args()

    if args.action == "create":
        rc, out, err = run(
            SCRIPT.format(
                owner=args.owner,
                title=args.title,
                x=args.x,
                y=args.y,
                w=args.w,
                h=args.h,
            )
        )
        parts = out.split("\t") if rc == 0 and out else []
        result = {
            "ok": rc == 0 and len(parts) == 4,
            "action": "create",
            "title": args.title,
            "owner": args.owner,
            "rc": rc,
            "stdout": out,
            "stderr": err,
            "ax_window_id": parts[1] if len(parts) > 1 else None,
            "position": parts[2] if len(parts) > 2 else None,
            "size": parts[3] if len(parts) > 3 else None,
        }
    else:
        rc, out, err = run(CLOSE_SCRIPT.format(owner=args.owner, title=args.title))
        result = {
            "ok": rc == 0,
            "action": "close",
            "title": args.title,
            "owner": args.owner,
            "rc": rc,
            "closed": out,
            "stderr": err,
        }

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
