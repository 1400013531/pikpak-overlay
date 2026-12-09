# PikPak Download Overlay (Windows)

[中文说明](README.md) · MIT License

> Unofficial third-party tool, not affiliated with PikPak. It only reads the task database and temp files that the local client has already written to disk. **No network access, no telemetry, no account credentials or tokens.**

A 360px-wide always-on-top panel that shows live download activity while the PikPak client keeps downloading in the background:

- total download speed, number of active tasks
- overall progress / downloaded / remaining time
- up to 4 main tasks: name, percentage, per-task speed, ETA
- collapse to a single title bar (speed only), drag anywhere, adjustable opacity (95% by default)

You don't need the main PikPak window open or in the foreground.

![screenshot](docs/screenshot.png)

## Where the numbers come from

PikPak (Thunder download SDK) writes two different things, and they are good at different jobs:

**1. Task list — the task database (read-only)**

```
%APPDATA%\PikPak\Profiles\TaskDb.dat     SQLite (WAL), opened with mode=ro
```

`TaskBase` gives us `Status` (`5` = downloading, `3` queued, `8` done, `9` failed), `Name`, `ResourceSize`, `SavePath`.
It is deliberately **not** used for progress: `TotalReceiveSize` is flushed lazily (measured stalls of 3+ minutes, roughly half the real value).

**2. Live progress — the actual size of the `.pptd` temp file**

Each task's temp file is `<save dir>\<name>.pptd`. PikPak preallocates it to the final size immediately, so the logical size is constant and useless; but it is a **sparse file**, so `GetCompressedFileSize` returns how much has really been written — and that grows every second.

Measured at one instant: four tasks grew 24.7 MB/s in allocated bytes while the NIC showed 29 MB/s; the task DB had recorded only half of the real progress.

Speed = the delta of allocated bytes over a 6-second sliding window; a task with no growth for 5 seconds is shown as stalled.

**Two traps worth knowing**

- A long-lived read-only SQLite connection stays on an old snapshot. `rollback()` before each read to pick up new WAL frames; if the WAL keeps changing while data doesn't, drop and reopen the connection.
- Add an index hint. `where Status=5` full-scans (185 MB / 190k rows, ~226 ms); `INDEXED BY TaskBaseIndex` takes ~17 ms.

## Why "watch the download folder size" doesn't work

The first attempt (kept in [`docs/legacy/`](docs/legacy/pikpak_overlay_v1_folder_monitor.py)) polled logical file sizes in the download folder:

- `*.pptd` is preallocated on creation, so its logical size never changes → speed is always `0 B/s`;
- you must read **allocated** size (sparse-file write volume), and join it with the task DB for names and totals.

## Run

Double-click `启动悬浮窗.bat` (prefers `pythonw`, so no console window).

Requires Python 3.10+ with Tkinter (included in python.org installers). Standard library only — no third-party dependencies.

```bat
python pikpak_overlay.py            :: panel
python pikpak_overlay.py --probe    :: print one snapshot as JSON
python pikpak_overlay.py --probe --timed   :: sample for 5s, include speed
```

`--probe` is the way to check "can it read the task DB, are the numbers right" without opening a window.

Debugging scale: `set PIKPAK_OVERLAY_DPI=144` then start, to preview 150% layout on a 100% screen.

## Controls

- Drag anywhere to move; opacity and refresh interval are remembered in `%APPDATA%\PikPakOverlay\settings.json`
- Start position: **always opens at the top-right of the primary monitor** by default. Uncheck "start on primary" in settings to remember the position — and it is only restored if that monitor still exists
- Multi-monitor and mixed DPI (100/125/150%) supported; the window re-lays-out per monitor DPI
- `取消置顶` toggle always-on-top, `−` / `＋` collapse/expand, right-click menu, `Esc` to quit

## Build an EXE (optional)

Double-click `打包为EXE.bat` → `dist\PikPakOverlay.exe`. Building needs PyPI access for PyInstaller; running the EXE does not need Python.

## Known limits

- **Window position**: the panel is borderless and has no taskbar entry, so by default it returns to the primary monitor on start — otherwise a window on a disconnected monitor becomes "process alive, no window, no taskbar icon".
- **DB latency**: the client flushes about every 2 seconds, so speed lags the official UI by 1–2s; long-run averages match the NIC rate.
- **Queue length is not shown**: saving a whole folder enqueues tens of thousands of `Status=3` rows; counting them is meaningless.
- **Player cache filtered**: `xunlei_disk_cache_file_fake_name_*` rows are excluded.
- **Read-only**: never writes the task DB, never touches downloaded files, never goes online.
- **Version sensitive**: reads the Thunder SDK task DB (verified against PikPak 2.16.1.5956). After a major client upgrade, run `--probe`; status constants are grouped at the top of the file as `ST_*`.

## License

[MIT](LICENSE). Issues and PRs welcome — if a PikPak update breaks `--probe`, paste its output into an issue.
