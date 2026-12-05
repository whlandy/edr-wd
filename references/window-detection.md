# Window Detection — Agent Workflow

## Core Principle

> **Never assume a window is open. Verify it.**

`activate_edr(wait=True)` returning `"ok": true` means the HiSec window-pair
contract passed: the entry window and EDRClient window are both visible. Still
verify with `wait_window` before acting when the next step depends on a
specific foreground or child window.

---

## New Tools

| Tool | What it does | When to use |
|------|-------------|-------------|
| `list_windows()` | Enumerate all top-level windows on the desktop | Debug / discover window state |
| `is_window_open(title_re, process_name, class_name)` | Check if any window matches | Quick boolean check before acting |
| `wait_window(title_re, process_name, class_name, timeout, interval)` | Wait for a live match or timeout | Verify a window appeared after an action |
| `activate_edr(wait=True, timeout=15)` | Launch/restore HiSec entry + EDRClient windows | Use before HiSec E2E actions |

### Return Structure

On Windows these tools share a Win32 inventory. `class_name` is the native
window class. `handle`, `process_id`, and `owner_handle` distinguish windows
with the same title. Minimized windows can still be present, so check
`foreground` and acquire the run's window binding before sending input.

`wait_window` uses window lifecycle events to trigger a fresh inventory check.
`interval` bounds the time between checks when no event arrives or the event
subscription is unavailable. A popup that has already disappeared does not
count as a live match. If inventory or a needed process identity cannot be read,
the tool returns a structured error instead of reporting a confirmed absence.

### Windows acceptance and comparison

From the repository root, run this on a Windows 10 or 11 interactive desktop.
Use Python 3.10+ with edr-ga installed and install `PySide6` in the same test
environment. The probe opens a separate Qt fixture process and activates only
its own test windows. It needs no target configuration or LLM.

```powershell
python -m scripts.windows_window_acceptance --trials 8 --menu-ms 120 --poll-ms 500 --output window-acceptance.json
```

- Compares the old Win32-wrapper/UIA polling path, native polling, and native
  event-assisted waiting against the same fixture. Test cases cover two
  same-title dialogs, a short-lived real `QMenu`, and destruction followed by
  reopening under the same title. Window handles and fixture timings provide
  the reference for each trial.
- Reports misses, wrong handles or owners, stale results, inventory errors,
  and p50/p95 for wait time and time to detection. A fallback poll cannot
  count as an event-assisted pass unless the subscribed hook actually woke.
  The public checks must find both same-title handles, and the backend must
  connect and lock each exact fixture handle without substituting its sibling.
- After the native window checks and binding pass, compares pywinauto's wrapper
  with direct UIA COM reads using a cache request. Both read the same fixture
  control, and the report records coverage and p50/p95. For a real Qt product
  lacking UIA controls, repeat the control comparison on that product before
  choosing FlaUI or Squish. Treat screenshots, templates, or OCR as control
  evidence only after the target window is verified through native identity.

Exit code `0` means the native window and binding checks passed. `1` means a
native check failed. `2` means the harness or environment could not complete
the check. The JSON report separates the control comparison and baseline
measurements from the native window verdict.

All window-detection tools return the same shape:

```json
{
  "ok": true,
  "found": true,
  "count": 1,
  "windows": [
    {
      "title": "华为智能终端安全系统",
      "class_name": "SafraUIMainWindow",
      "control_id": null,
      "process_id": 1234,
      "handle": 987654,
      "visible": true,
      "enabled": true,
      "rectangle": {"x": 100, "y": 100, "w": 900, "h": 600}
    }
  ]
}
```

---

## Standard Agent Sequence

### Before clicking any EDR control

```
1. activate_edr(wait=True, timeout=15)
   → if ok: proceed
   → if not ok: screenshot + list_windows to diagnose

2. is_window_open(title_re=".*(HiSec|Hisec|Endpoint|EDR|华为|安全).*")
   → if found: proceed
   → if not found: screenshot + list_windows to diagnose

3. connect(process_name="EDRClient.exe")  # Windows
   connect(process_name="EDRClient")      # macOS
   → if connect fails: screenshot + list_windows to diagnose

4. dump_tree(max_depth=10)
   → if controls is empty: screenshot + list_windows to diagnose

5. click(...) with a dump_tree-derived selector

6. (optional) wait_window(...) to verify a new window appeared
```

### After clicking something that should open a dialog / sub-window

```
1. wait_window(title_re=".*目标对话框.*", timeout=10)
   → if timeout: screenshot + list_windows to diagnose

2. connect(title_re=".*目标对话框.*")
   → if connect fails: screenshot + list_windows to diagnose

3. dump_tree()
```

### After opening the HiSec entry window

```
1. is_window_open(process_name="HisecEndpointAgent.exe")  # Windows
   is_window_open(process_name="HiSecEndpointAgent")      # macOS

2. is_window_open(process_name="EDRClient.exe")  # Windows
   is_window_open(process_name="EDRClient")      # macOS

3. connect(process_name="EDRClient.exe" / "EDRClient")

4. dump_tree()
```

---

## Default EDR Patterns

These are baked into `activate_edr` / `_EDR_TITLE_RE` and are also
valid for manual `is_window_open` / `wait_window` calls.

| Pattern | Matches |
|---------|---------|
| `title_re` | `.*(HiSec\|Hisec\|Endpoint\|EDR\|华为\|安全).*` |
| `process_name` | `EDRClient.exe`, `HisecEndpointAgent.exe`, `EDRClient`, `HiSecEndpointAgent` |
| `class_name` | `SafraUIMainWindow` |

**Recommendation**: always prefer `process_name` over `title_re` where
possible — process names are stable, titles can change with locale.

---

## Debug Checklist

When a window doesn't appear:

```
1. list_windows()                               → see all top-level windows
2. is_window_open(process_name="EDRClient.exe") → check by process
3. is_window_open(process_name="HisecEndpointAgent.exe") → maybe it launched but EDRClient hasn't spawned yet
4. screenshot()                                 → visual confirmation
```

---

## `activate_edr` Return Values

| Field | Meaning |
|-------|---------|
| `ok: true` | HiSec entry and EDRClient windows are both visible |
| `main.window_found` | Entry window visibility |
| `client.window_found` | EDRClient window visibility |
| `ok: false` | Launch failed (permissions, wrong path, etc.) |
| `stage` | Failure/success phase such as `done`, `main_window_not_found`, or `client_window_not_found` |

---

## Coordinate System

| Tool | Coordinate Type |
|------|----------------|
| `click(control_id=...)` | Component semantic action when available |
| `click_target(automation_id=...)` | Control center (rectangle fallback) |
| `click_window_at(x, y)` | Window-relative |
| `click_at(x, y)` | Screen absolute |

See `references/element-click.md` for the component-tree click SOP.
