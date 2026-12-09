# -*- coding: utf-8 -*-
"""PikPak local-download folder monitor for Windows.

This app observes file growth in a user-selected folder. It does not connect to
PikPak, inspect credentials, modify files, or claim to know server-side progress.
"""

from __future__ import annotations

import json
import os
import sys
import time
import threading
import traceback
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, Iterable, Optional, Tuple

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except Exception as exc:  # pragma: no cover - environment-specific
    raise SystemExit(
        "无法加载 Tkinter 图形界面。请安装带 Tcl/Tk 的 Python 3.10 或更新版本。\n"
        f"详细信息：{exc}"
    )

APP_NAME = "PikPak 下载监视器"
APP_DIR = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "PikPakOverlay"
CONFIG_FILE = APP_DIR / "settings.json"

BG = "#151922"
PANEL = "#1D2430"
PANEL_ALT = "#242D3B"
TEXT = "#F1F5F9"
MUTED = "#9AA7B8"
ACCENT = "#46D39A"
BLUE = "#74B8FF"
WARN = "#F5C46A"
RED = "#FF7777"
BORDER = "#303B4A"
FONT = "Segoe UI"


@dataclass
class FileState:
    path: str
    size: int
    mtime_ns: int
    first_seen: float
    last_change: float
    last_sample: float
    speed: float = 0.0
    total_delta: int = 0
    samples: Deque[Tuple[float, int]] = field(default_factory=lambda: deque(maxlen=8))
    is_new_after_start: bool = False

    def update(self, size: int, mtime_ns: int, now: float) -> None:
        elapsed = max(0.001, now - self.last_sample)
        delta = size - self.size
        # A file can be truncated/restarted. Never count negative deltas as download.
        if delta > 0:
            instant = delta / elapsed
            self.samples.append((now, delta))
            self.total_delta += delta
            self.last_change = now
            # Smooth short bursts without hiding a real change in speed.
            self.speed = instant if self.speed <= 0 else (0.55 * instant + 0.45 * self.speed)
        elif mtime_ns != self.mtime_ns:
            # Some clients rewrite a fixed-size temporary file; keep it visible,
            # but do not invent a byte rate.
            self.last_change = now
        elif now - self.last_change > 3.0:
            self.speed *= 0.35
            if self.speed < 1024:
                self.speed = 0.0
        self.size = size
        self.mtime_ns = mtime_ns
        self.last_sample = now

    def smooth_speed(self, now: float) -> float:
        # Calculate a recent-window rate from actual positive size increments.
        window = 5.0
        recent = [(t, n) for t, n in self.samples if now - t <= window]
        if not recent:
            return 0.0
        total = sum(n for _, n in recent)
        span = max(1.0, min(window, now - recent[0][0] + 1.0))
        return total / span


class FolderScanner:
    def __init__(self) -> None:
        self.root: Optional[Path] = None
        self.recursive = True
        self.states: Dict[str, FileState] = {}
        self.initialized = False
        self.last_error: Optional[str] = None
        self.last_scan = 0.0
        self.lock = threading.Lock()

    def set_folder(self, folder: str) -> None:
        path = Path(folder).expanduser().resolve()
        if not path.exists() or not path.is_dir():
            raise ValueError("所选目录不存在或不是文件夹。")
        with self.lock:
            self.root = path
            self.states.clear()
            self.initialized = False
            self.last_error = None

    def _iter_files(self) -> Iterable[Tuple[str, int, int]]:
        assert self.root is not None
        ignored_dirs = {"$RECYCLE.BIN", "System Volume Information"}
        if self.recursive:
            for base, dirs, files in os.walk(self.root, topdown=True, followlinks=False):
                dirs[:] = [d for d in dirs if d not in ignored_dirs and not d.startswith(".")]
                for name in files:
                    full = os.path.join(base, name)
                    try:
                        st = os.stat(full, follow_symlinks=False)
                        if os.path.isfile(full):
                            yield full, int(st.st_size), int(st.st_mtime_ns)
                    except (OSError, PermissionError):
                        continue
        else:
            try:
                with os.scandir(self.root) as entries:
                    for entry in entries:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                st = entry.stat(follow_symlinks=False)
                                yield entry.path, int(st.st_size), int(st.st_mtime_ns)
                        except (OSError, PermissionError):
                            continue
            except OSError as exc:
                self.last_error = str(exc)

    def scan(self) -> dict:
        now = time.time()
        with self.lock:
            root = self.root
            if root is None:
                return {"root": None, "files": [], "active_count": 0,
                        "total_speed": 0.0, "total_written": 0, "error": None,
                        "initialized": False}

            found: Dict[str, Tuple[int, int]] = {}
            try:
                for path, size, mtime_ns in self._iter_files():
                    found[path] = (size, mtime_ns)
                self.last_error = None
            except (OSError, PermissionError) as exc:
                self.last_error = str(exc)

            if not self.initialized:
                # Baseline existing content on first launch / folder change.
                for path, (size, mtime_ns) in found.items():
                    self.states[path] = FileState(
                        path=path, size=size, mtime_ns=mtime_ns,
                        first_seen=now, last_change=0.0, last_sample=now,
                        is_new_after_start=False,
                    )
                self.initialized = True
                self.last_scan = now
                return {"root": str(root), "files": [], "active_count": 0,
                        "total_speed": 0.0, "total_written": 0,
                        "error": self.last_error, "initialized": True,
                        "baseline": True}

            # Update observed files and register newly created files as candidates.
            for path, (size, mtime_ns) in found.items():
                state = self.states.get(path)
                if state is None:
                    self.states[path] = FileState(
                        path=path, size=size, mtime_ns=mtime_ns,
                        first_seen=now, last_change=now, last_sample=now,
                        is_new_after_start=True,
                    )
                else:
                    previous_size = state.size
                    previous_mtime = state.mtime_ns
                    state.update(size, mtime_ns, now)
                    # Existing files in the baseline become visible only after
                    # their contents actually grow during this monitoring session.
                    if size > previous_size or (mtime_ns != previous_mtime and size != previous_size):
                        state.is_new_after_start = True

            # Remove stale entries after a grace period, allowing brief renames/pauses.
            for path in list(self.states.keys()):
                state = self.states[path]
                if path not in found and now - max(state.last_change, state.first_seen) > 25:
                    del self.states[path]
                elif path in found and state.is_new_after_start and now - state.last_change > 90:
                    # Completed downloads stop appearing in the live list after 90s.
                    del self.states[path]

            # Display recently changed/new files. Existing baseline files never appear
            # unless their size or modification time changes after launch.
            live = []
            total_speed = 0.0
            total_written = 0
            active_count = 0
            for state in self.states.values():
                if not state.is_new_after_start:
                    continue
                age = now - state.last_change
                if age > 18:
                    continue
                if age <= 7:
                    status = "下载中" if state.speed > 0 else "正在识别"
                    active_count += 1
                else:
                    status = "暂时无变化"
                rate = state.smooth_speed(now) if age <= 7 else 0.0
                if rate <= 0 and age <= 7:
                    rate = state.speed
                total_speed += rate
                total_written += state.size
                live.append({
                    "name": os.path.basename(state.path),
                    "path": state.path,
                    "size": state.size,
                    "speed": rate,
                    "status": status,
                    "age": age,
                    "mtime": state.mtime_ns,
                })

            live.sort(key=lambda item: (item["status"] != "下载中", -item["mtime"]))
            self.last_scan = now
            return {
                "root": str(root), "files": live, "active_count": active_count,
                "total_speed": total_speed, "total_written": total_written,
                "error": self.last_error, "initialized": True,
                "baseline": False,
            }


def format_bytes(value: float) -> str:
    value = max(0.0, float(value))
    units = ["B", "KB", "MB", "GB", "TB"]
    unit = units[0]
    for unit in units:
        if value < 1024 or unit == units[-1]:
            break
        value /= 1024.0
    if unit == "B":
        return f"{int(value)} {unit}"
    return f"{value:.1f} {unit}"


def format_speed(value: float) -> str:
    return f"{format_bytes(value)}/s"


def load_config() -> dict:
    defaults = {"folder": "", "alpha": 0.94, "interval": 1.5,
                "recursive": True, "x": None, "y": None, "topmost": True}
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update(data)
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return defaults


def save_config(data: dict) -> None:
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


class OverlayApp:
    def __init__(self) -> None:
        self.config = load_config()
        self.scanner = FolderScanner()
        self.running = True
        self.collapsed = False
        self.drag_offset = (0, 0)
        self.last_snapshot = {}
        self._after_id = None
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("390x326")
        self.root.minsize(330, 160)
        self.root.configure(bg=BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", bool(self.config.get("topmost", True)))
        try:
            self.root.attributes("-alpha", float(self.config.get("alpha", 0.94)))
        except tk.TclError:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._restore_position()
        self._build_ui()

        folder = str(self.config.get("folder", "")).strip()
        if folder and Path(folder).is_dir():
            try:
                self.scanner.recursive = bool(self.config.get("recursive", True))
                self.scanner.set_folder(folder)
                self.folder_label.configure(text=self._short_path(folder), fg=MUTED)
            except ValueError:
                pass
        else:
            self.folder_label.configure(text="尚未选择下载目录", fg=WARN)

        self.root.bind("<Escape>", lambda _e: self.close())
        self.root.bind("<Control-Shift-P>", lambda _e: self.choose_folder())
        self._tick()
        if not self.scanner.root:
            self.root.after(400, self.choose_folder)

    def _restore_position(self) -> None:
        x, y = self.config.get("x"), self.config.get("y")
        if isinstance(x, int) and isinstance(y, int):
            self.root.geometry(f"390x326+{x}+{y}")
        else:
            self.root.geometry("390x326+1100+120")

    def _build_ui(self) -> None:
        self.outer = tk.Frame(self.root, bg=BG, highlightthickness=1, highlightbackground=BORDER)
        self.outer.pack(fill="both", expand=True)

        header = tk.Frame(self.outer, bg=PANEL, height=38)
        header.pack(fill="x")
        header.pack_propagate(False)
        self.header = header
        self.dot = tk.Label(header, text="●", fg=ACCENT, bg=PANEL, font=(FONT, 9))
        self.dot.pack(side="left", padx=(12, 5))
        self.title_label = tk.Label(header, text="PikPak 下载监视器", fg=TEXT, bg=PANEL,
                                    font=(FONT, 10, "bold"))
        self.title_label.pack(side="left")
        self.pin_btn = self._header_button(
            header, "取消置顶" if bool(self.config.get("topmost", True)) else "置顶",
            self.toggle_topmost, width=7
        )
        self.fold_btn = self._header_button(header, "−", self.toggle_collapse, width=3)
        self.close_btn = self._header_button(header, "×", self.close, width=3, fg=RED)
        for widget in (header, self.dot, self.title_label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)

        self.body = tk.Frame(self.outer, bg=BG, padx=12, pady=10)
        self.body.pack(fill="both", expand=True)

        metrics = tk.Frame(self.body, bg=BG)
        metrics.pack(fill="x")
        metrics.columnconfigure(0, weight=1)
        metrics.columnconfigure(1, weight=1)
        self._metric_card(metrics, 0, "正在下载", "0 个文件", "count_value")
        self._metric_card(metrics, 1, "总下载速度", "0 B/s", "speed_value")

        folder_row = tk.Frame(self.body, bg=BG)
        folder_row.pack(fill="x", pady=(10, 6))
        tk.Label(folder_row, text="监控目录", bg=BG, fg=MUTED, font=(FONT, 8)).pack(side="left")
        self.folder_label = tk.Label(folder_row, text="", bg=BG, fg=MUTED,
                                     font=(FONT, 8), anchor="e")
        self.folder_label.pack(side="left", fill="x", expand=True, padx=(8, 8))
        self._small_button(folder_row, "选择", self.choose_folder).pack(side="right")

        top = tk.Frame(self.body, bg=BG)
        top.pack(fill="x", pady=(2, 5))
        tk.Label(top, text="正在变化的文件", bg=BG, fg=TEXT,
                 font=(FONT, 9, "bold")).pack(side="left")
        self.task_hint = tk.Label(top, text="等待下载", bg=BG, fg=MUTED, font=(FONT, 8))
        self.task_hint.pack(side="right")

        self.list_frame = tk.Frame(self.body, bg=PANEL, padx=9, pady=6)
        self.list_frame.pack(fill="both", expand=True)
        self.file_rows = []
        for i in range(4):
            row = tk.Frame(self.list_frame, bg=PANEL)
            row.pack(fill="x", pady=3)
            row.columnconfigure(0, weight=1)
            name = tk.Label(row, text="", bg=PANEL, fg=TEXT, font=(FONT, 8), anchor="w")
            name.grid(row=0, column=0, sticky="ew")
            meta = tk.Label(row, text="", bg=PANEL, fg=MUTED, font=(FONT, 8), anchor="e")
            meta.grid(row=0, column=1, sticky="e", padx=(8, 0))
            status = tk.Label(row, text="", bg=PANEL, fg=ACCENT, font=(FONT, 7), anchor="w")
            status.grid(row=1, column=0, sticky="w", pady=(1, 0))
            speed = tk.Label(row, text="", bg=PANEL, fg=BLUE, font=(FONT, 8), anchor="e")
            speed.grid(row=1, column=1, sticky="e", padx=(8, 0), pady=(1, 0))
            self.file_rows.append((row, name, meta, status, speed))

        footer = tk.Frame(self.body, bg=BG)
        footer.pack(fill="x", pady=(7, 0))
        self.status_label = tk.Label(footer, text="准备就绪", bg=BG, fg=MUTED, font=(FONT, 8))
        self.status_label.pack(side="left")
        self._small_button(footer, "设置", self.open_settings).pack(side="right")

    def _metric_card(self, parent, col, title, value, attr) -> None:
        card = tk.Frame(parent, bg=PANEL, padx=10, pady=8)
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 5, 5 if col == 0 else 0))
        tk.Label(card, text=title, bg=PANEL, fg=MUTED, font=(FONT, 8)).pack(anchor="w")
        label = tk.Label(card, text=value, bg=PANEL, fg=TEXT,
                         font=(FONT, 17, "bold"), anchor="w")
        label.pack(anchor="w", pady=(3, 0))
        setattr(self, attr, label)

    def _header_button(self, parent, label, command, width=5, fg=TEXT):
        btn = tk.Label(parent, text=label, bg=PANEL, fg=fg, cursor="hand2",
                       font=(FONT, 8), width=width)
        btn.pack(side="right", padx=(0, 8))
        btn.bind("<Button-1>", lambda _e: command())
        btn.bind("<Enter>", lambda _e: btn.configure(fg=ACCENT))
        btn.bind("<Leave>", lambda _e: btn.configure(fg=fg))
        return btn

    def _small_button(self, parent, label, command):
        btn = tk.Label(parent, text=label, bg=PANEL_ALT, fg=TEXT, cursor="hand2",
                       padx=8, pady=3, font=(FONT, 8))
        btn.bind("<Button-1>", lambda _e: command())
        btn.bind("<Enter>", lambda _e: btn.configure(bg="#344256"))
        btn.bind("<Leave>", lambda _e: btn.configure(bg=PANEL_ALT))
        return btn

    @staticmethod
    def _short_path(path: str, limit: int = 38) -> str:
        path = str(path)
        if len(path) <= limit:
            return path
        return "…" + path[-(limit - 1):]

    def _start_drag(self, event) -> None:
        self.drag_offset = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _drag(self, event) -> None:
        x = event.x_root - self.drag_offset[0]
        y = event.y_root - self.drag_offset[1]
        self.root.geometry(f"+{x}+{y}")

    def toggle_topmost(self) -> None:
        current = bool(self.config.get("topmost", True))
        new_value = not current
        self.config["topmost"] = new_value
        self.root.attributes("-topmost", new_value)
        self.pin_btn.configure(text="取消置顶" if new_value else "置顶")
        self._save()

    def toggle_collapse(self) -> None:
        self.collapsed = not self.collapsed
        if self.collapsed:
            self.body.pack_forget()
            self.fold_btn.configure(text="＋")
            self.root.minsize(330, 38)
            self.root.geometry("390x38")
        else:
            self.root.minsize(330, 160)
            self.body.pack(fill="both", expand=True)
            self.fold_btn.configure(text="−")
            self.root.geometry("390x326")

    def choose_folder(self) -> None:
        initial = str(self.scanner.root or Path.home() / "Downloads")
        selected = filedialog.askdirectory(parent=self.root, title="选择 PikPak 本地下载目录",
                                           initialdir=initial, mustexist=True)
        if not selected:
            return
        try:
            self.scanner.set_folder(selected)
            self.folder_label.configure(text=self._short_path(selected), fg=MUTED)
            self.config["folder"] = selected
            self.status_label.configure(text="已选择目录，正在建立初始基线…", fg=MUTED)
            self._save()
        except Exception as exc:
            messagebox.showerror(APP_NAME, f"无法监控这个目录：\n{exc}", parent=self.root)

    def open_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("监视器设置")
        win.configure(bg=BG)
        win.resizable(False, False)
        win.transient(self.root)
        win.attributes("-topmost", bool(self.config.get("topmost", True)))
        win.geometry(f"300x205+{self.root.winfo_x()+35}+{self.root.winfo_y()+70}")
        tk.Label(win, text="窗口透明度", bg=BG, fg=TEXT, font=(FONT, 9, "bold")).pack(anchor="w", padx=14, pady=(14, 2))
        alpha_var = tk.DoubleVar(value=float(self.config.get("alpha", 0.94)))
        scale = tk.Scale(win, from_=0.65, to=1.0, resolution=0.01, orient="horizontal",
                         variable=alpha_var, bg=BG, fg=TEXT, troughcolor=PANEL_ALT,
                         highlightthickness=0, length=265, command=lambda v: self.root.attributes("-alpha", float(v)))
        scale.pack(padx=14)
        tk.Label(win, text="扫描间隔", bg=BG, fg=TEXT, font=(FONT, 9, "bold")).pack(anchor="w", padx=14, pady=(7, 2))
        interval_var = tk.StringVar(value=str(self.config.get("interval", 1.5)))
        combo = ttk.Combobox(win, textvariable=interval_var, values=["1", "1.5", "2", "3", "5"],
                             state="readonly", width=8)
        combo.pack(anchor="w", padx=14)
        recursive_var = tk.BooleanVar(value=bool(self.config.get("recursive", True)))
        tk.Checkbutton(win, text="包含所有子文件夹", variable=recursive_var, bg=BG, fg=TEXT,
                       selectcolor=PANEL, activebackground=BG, activeforeground=TEXT).pack(anchor="w", padx=12, pady=(5, 0))

        def save_and_close():
            self.config["alpha"] = float(alpha_var.get())
            self.config["interval"] = float(interval_var.get())
            self.config["recursive"] = bool(recursive_var.get())
            self.scanner.recursive = self.config["recursive"]
            self._save()
            win.destroy()

        self._small_button(win, "保存设置", save_and_close).pack(anchor="e", padx=14, pady=10)

    def _tick(self) -> None:
        if not self.running:
            return
        interval_ms = int(float(self.config.get("interval", 1.5)) * 1000)
        try:
            if self.scanner.root:
                snap = self.scanner.scan()
                self.last_snapshot = snap
                self._render(snap)
            else:
                self.count_value.configure(text="—")
                self.speed_value.configure(text="—")
                self.status_label.configure(text="请选择 PikPak 的本地下载目录", fg=WARN)
        except Exception as exc:
            self.status_label.configure(text=f"监控异常：{exc}", fg=RED)
        self._after_id = self.root.after(max(700, interval_ms), self._tick)

    def _render(self, snap: dict) -> None:
        if snap.get("error"):
            self.status_label.configure(text=f"目录读取失败：{snap['error'][:40]}", fg=RED)
        elif snap.get("baseline"):
            self.status_label.configure(text="已建立基线；现在开始识别新下载", fg=MUTED)
        else:
            self.status_label.configure(text="目录监控正常 · 仅统计文件增长", fg=MUTED)

        files = snap.get("files", [])
        self.count_value.configure(text=f"{snap.get('active_count', 0)} 个文件")
        self.speed_value.configure(text=format_speed(snap.get("total_speed", 0.0)))
        self.task_hint.configure(text=f"最近变化 {len(files)} 个")
        for index, row in enumerate(self.file_rows):
            frame, name, meta, status, speed = row
            if index < len(files):
                item = files[index]
                # Keep labels readable even for unusually long file names.
                filename = item["name"]
                if len(filename) > 34:
                    filename = filename[:15] + "…" + filename[-16:]
                name.configure(text=filename)
                meta.configure(text=format_bytes(item["size"]))
                status.configure(text=item["status"], fg=ACCENT if item["status"] == "下载中" else WARN)
                speed.configure(text=format_speed(item["speed"]) if item["speed"] > 0 else "—")
                frame.pack(fill="x", pady=3)
            else:
                frame.pack_forget()
        if not files and not snap.get("error"):
            self.task_hint.configure(text="等待文件写入")

    def _save(self) -> None:
        self.config["x"] = self.root.winfo_x()
        self.config["y"] = self.root.winfo_y()
        save_config(self.config)

    def close(self) -> None:
        self.running = False
        self._save()
        try:
            if self._after_id is not None:
                self.root.after_cancel(self._after_id)
        except tk.TclError:
            pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    if sys.platform != "win32":
        print("此程序面向 Windows 10/11；当前版本使用 Windows 桌面悬浮窗布局。")
    app = OverlayApp()
    app.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        error_path = APP_DIR / "crash.log"
        error_path.write_text(traceback.format_exc(), encoding="utf-8")
        try:
            messagebox.showerror(APP_NAME, f"程序发生错误，日志已保存到：\n{error_path}")
        except Exception:
            raise
