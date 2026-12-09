# -*- coding: utf-8 -*-
"""PikPak 下载悬浮窗（Windows）。

两个数据来源，各管一件事：
  1. 任务清单：%APPDATA%\\PikPak\\Profiles\\TaskDb.dat（SQLite / WAL，只读）
     取 Status=5 的任务、文件名、总大小。任务库的进度字段隔几分钟才落一次盘，
     所以**不能**拿它算速度。
  2. 实时进度：每个任务的 `<保存目录>\\<文件名>.pptd` 的实际占用字节数
     （GetCompressedFileSize，稀疏文件的真实写入量）。PikPak 一创建就把
     .pptd 预分配成最终大小，逻辑大小恒等于 ResourceSize、看 size 毫无意义；
     但实际占用会随写入增长，这才是真正的下载进度。

用法：
    python pikpak_overlay.py            # 悬浮窗
    python pikpak_overlay.py --probe    # 打印一次快照（JSON），排查用
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"无法加载 Tkinter：{exc}")

# 文件名里的中文/日文在 GBK 控制台会抛 UnicodeEncodeError，直接改成 UTF-8 输出
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

APP_NAME = "PikPak 下载"
CONFIG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "PikPakOverlay"
CONFIG_FILE = CONFIG_DIR / "settings.json"
DEFAULT_DB = Path(os.environ.get("APPDATA", str(Path.home()))) / "PikPak" / "Profiles" / "TaskDb.dat"

# TaskBase.Status（迅雷下载 SDK 语义，本机实测）
ST_WAITING = 3     # 已入队未开始（批量保存文件夹会产生上万条）
ST_PAUSED = 4      # 疑似暂停，样本不足
ST_RUNNING = 5     # 正在下载（TotalReceiveSize 持续增长）
ST_DONE = 8        # 已完成（TotalReceiveSize == ResourceSize）
ST_ERROR = 9       # 失败

BG = "#12161E"
PANEL = "#1B222D"
PANEL_SOFT = "#222B38"
TEXT = "#EFF4FA"
MUTED = "#8D9AAB"
ACCENT = "#43D6A0"
BLUE = "#6FB6FF"
WARN = "#F3C55F"
RED = "#FF7A7A"
BORDER = "#2E3A49"
FONT = "Microsoft YaHei UI"
FONT_NUM = "Consolas"

MAX_ROWS = 4


# --------------------------------------------------------------------------- 本地文件计量

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.windll.kernel32
    _kernel32.GetCompressedFileSizeW.argtypes = [wintypes.LPCWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetCompressedFileSizeW.restype = wintypes.DWORD

    def allocated_size(path: str) -> Optional[int]:
        """文件的实际占用字节数（稀疏文件不会报成逻辑大小）。"""
        high = wintypes.DWORD(0)
        low = _kernel32.GetCompressedFileSizeW(path, ctypes.byref(high))
        if low == 0xFFFFFFFF and high.value == 0xFFFFFFFF:
            return None
        return (high.value << 32) | low
else:  # pragma: no cover - 本程序面向 Windows
    def allocated_size(path: str) -> Optional[int]:
        try:
            return os.path.getsize(path)
        except OSError:
            return None


def live_downloaded_bytes(folder: str, name: str) -> Optional[int]:
    """任务在磁盘上真正拿到的字节数。

    PikPak 的临时文件 `<名字>.pptd` 一创建就被预分配成最终大小，
    逻辑大小恒等于 ResourceSize，看 size 得不出任何进度；但它是稀疏文件，
    **实际占用（GetCompressedFileSize）会随写入增长**，这才是实时进度。
    任务库的 TotalReceiveSize 反而会隔几分钟才落一次盘。
    """
    if not folder or not name:
        return None
    base = os.path.join(folder, name)
    for candidate in (base + ".pptd", base):
        try:
            if os.path.exists(candidate):
                value = allocated_size(candidate)
                if value is not None and value >= 0:
                    return value
        except OSError:
            continue
    return None


# --------------------------------------------------------------------------- 数据层

@dataclass
class Task:
    task_id: int
    name: str
    size: int
    received: int
    path: str
    db_received: int = 0  # 任务库里记录的（可能滞后几分钟的）字节数

    @property
    def percent(self) -> float:
        if self.size <= 0:
            return 0.0
        return max(0.0, min(100.0, self.received * 100.0 / self.size))

    @property
    def remaining(self) -> int:
        return max(0, self.size - self.received)


@dataclass
class Sample:
    tasks: List[Task]
    done_today: int = 0
    error_count: int = 0
    db_ok: bool = True
    message: str = ""


class TaskStore:
    """只读访问 PikPak 的 TaskDb.dat（SQLite WAL）。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None
        self.last_error = ""
        self._counter: Tuple[int, int] = (0, 0)
        self._counter_ts = 0.0
        self._last_sig = None
        self._frozen_since: Optional[float] = None
        self._last_wal = None

    # -- 连接 ---------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path.as_posix()}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=2.0, check_same_thread=False)

    def connect(self) -> bool:
        if self._conn is not None:
            return True
        if not self.db_path.exists():
            self.last_error = f"未找到任务库：{self.db_path}"
            return False
        try:
            self._conn = self._connect()
            self._conn.execute("select 1 from TaskBase limit 1")
            self.last_error = ""
            return True
        except sqlite3.Error as exc:
            self.last_error = f"任务库读取失败：{exc}"
            self._conn = None
            return False

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    # -- 查询 ---------------------------------------------------------------
    def running_tasks(self) -> List[Task]:
        """正在下载的任务。Status=5。

        两个实测踩出来的关键点：
        1. 每次读之前 rollback()：常驻只读连接会停留在旧的读快照上，
           表现为“进度冻住、速度永远 0”；rollback 才会重新读 WAL。
        2. `INDEXED BY TaskBaseIndex`：不加提示时会全表扫描
           （185 MB / 8 万行，约 220 ms）；走索引只要 17 ms。
        """
        if not self.connect():
            return []
        try:
            self._conn.rollback()
        except sqlite3.Error:
            self.close()
            return []

        base = ("select TaskId, Name, ResourceSize, TotalReceiveSize, SavePath "
                "from TaskBase %s where Status = ?")
        rows: Optional[list] = None
        for hint in ("INDEXED BY TaskBaseIndex", ""):
            try:
                rows = self._conn.execute(base % hint, (ST_RUNNING,)).fetchall()
                self.last_error = ""
                break
            except sqlite3.Error as exc:
                self.last_error = f"查询失败（{hint or '默认'}）：{exc}"
                if "no such index" not in str(exc).lower():
                    break
        if rows is None:
            self.close()
            return []

        tasks: List[Task] = []
        for task_id, name, size, received, save_path in rows:
            clean = _clean_name(name)
            path = (save_path or "").rstrip("\x00")
            # 内置播放器的边播边缓存在库里伪装成一条下载任务，不该显示
            if clean.startswith("xunlei_disk_cache_file_fake_name") or "player-cache" in path:
                continue
            total = int(size or 0)
            db_recv = int(received or 0)
            live = live_downloaded_bytes(path, clean)
            current = db_recv if live is None else live
            if total and current > total:
                current = total
            tasks.append(
                Task(
                    task_id=int(task_id),
                    name=clean,
                    size=total,
                    received=current,
                    path=path,
                    db_received=db_recv,
                )
            )
        tasks.sort(key=lambda t: t.remaining, reverse=True)
        return tasks

    def today_counters(self) -> Tuple[int, int]:
        """（今日完成数，失败数）。展示用，30 秒缓存一次。"""
        now = time.time()
        if now - self._counter_ts < 30.0:
            return self._counter
        if not self.connect():
            return self._counter
        try:
            day_start = int(time.mktime((time.localtime()[0], time.localtime()[1],
                                         time.localtime()[2], 0, 0, 0, 0, 0, -1)) * 1000)
            done = self._conn.execute(
                "select count(*) from TaskBase where Status = ? and CompletionTime > ?",
                (ST_DONE, day_start),
            ).fetchone()[0]
            errors = self._conn.execute(
                "select count(*) from TaskBase where Status = ?", (ST_ERROR,)
            ).fetchone()[0]
            self._counter = (int(done), int(errors))
            self._counter_ts = now
            return self._counter
        except sqlite3.Error:
            self.close()
            return self._counter

    def _wal_signature(self):
        try:
            st = os.stat(str(self.db_path) + "-wal")
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _watch_frozen(self, tasks: List[Task]) -> None:
        """数据不动、WAL 却在写 → 连接看到的是旧快照，丢掉重连。"""
        now = time.time()
        sig = (len(tasks), sum(t.received for t in tasks))
        wal = self._wal_signature()
        moved = wal is not None and wal != self._last_wal
        self._last_wal = wal

        if sig != self._last_sig:
            self._last_sig = sig
            self._frozen_since = None
            return
        if self._frozen_since is None:
            self._frozen_since = now
        elif moved and now - self._frozen_since >= 2.0:
            self.close()
            self._frozen_since = None
            self._last_sig = None

    def snapshot(self) -> Sample:
        if not self.connect():
            return Sample(tasks=[], db_ok=False, message=self.last_error)
        tasks = self.running_tasks()
        self._watch_frozen(tasks)
        done, errors = self.today_counters()
        return Sample(tasks=tasks, done_today=done, error_count=errors, message=self.last_error)


def _clean_name(raw: Optional[str]) -> str:
    if not raw:
        return "（未命名）"
    return raw.rstrip("\x00").strip() or "（未命名）"


class SpeedMeter:
    """按 TaskId 记录“已下载字节”的累计值，用滑动窗口首尾差算速度。

    进度来源是 `.pptd` 的实际占用（每秒都在变），所以窗口不用很长：
    6 秒窗口足够平滑，停下 5 秒就归零。
    """

    WINDOW = 6.0
    STALL = 5.0
    MIN_SPAN = 2.0

    def __init__(self) -> None:
        self.history: Dict[int, List[Tuple[float, int]]] = {}
        self.first_seen: Dict[int, float] = {}
        self.last_change: Dict[int, float] = {}
        self.last_value: Dict[int, int] = {}
        self.total_speed = 0.0
        self._last_tick: Optional[float] = None

    def feed(self, tasks: List[Task], now: float) -> None:
        self._last_tick = now
        alive = set()
        for task in tasks:
            alive.add(task.task_id)
            self.first_seen.setdefault(task.task_id, now)
            prev = self.last_value.get(task.task_id)
            if prev is None:
                self.last_change[task.task_id] = now
            elif task.received != prev:
                self.last_change[task.task_id] = now
                if task.received < prev:  # 重试/回退，历史清零重来
                    self.history[task.task_id] = []
            self.last_value[task.task_id] = task.received
            bucket = self.history.setdefault(task.task_id, [])
            bucket.append((now, task.received))
            self._prune(bucket, now)
        for tid in list(self.history):
            if tid not in alive:
                self.history.pop(tid, None)
                self.first_seen.pop(tid, None)
                self.last_change.pop(tid, None)
                self.last_value.pop(tid, None)
        self.total_speed = sum(self.speed_of(t.task_id) for t in tasks) if tasks else 0.0

    def _prune(self, bucket: List[Tuple[float, int]], now: float) -> None:
        cutoff = now - self.WINDOW
        while len(bucket) > 2 and bucket[0][0] < cutoff:
            bucket.pop(0)

    def speed_of(self, task_id: int) -> float:
        now = self._last_tick or time.time()
        if now - self.last_change.get(task_id, now) > self.STALL:
            return 0.0
        bucket = self.history.get(task_id)
        if not bucket or len(bucket) < 2:
            return 0.0
        t0, v0 = bucket[0]
        t1, v1 = bucket[-1]
        span = t1 - t0
        if span < self.MIN_SPAN:
            return 0.0
        return max(0.0, (v1 - v0) / span)

    def age_of(self, task_id: int, now: float) -> float:
        return now - self.first_seen.get(task_id, now)


# --------------------------------------------------------------------------- 格式化

def fmt_size(value: float) -> str:
    value = max(0.0, float(value))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def fmt_speed(value: float) -> str:
    return f"{fmt_size(value)}/s"


def fmt_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 86400 * 3:
        return "--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}小时{m:02d}分"
    if m:
        return f"{m}分{s:02d}秒"
    return f"{s}秒"


def short_name(name: str, limit: int = 30) -> str:
    if len(name) <= limit:
        return name
    return name[:limit - 12] + "…" + name[-11:]


# --------------------------------------------------------------------------- 配置

def load_config() -> dict:
    defaults = {
        "alpha": 0.95,
        "interval": 1.0,
        "topmost": True,
        "collapsed": False,
        # True：每次启动都回主屏（默认）。False：记住上次位置，但只在该屏还在时才用
        "start_on_primary": True,
        "x": None,
        "y": None,
    }
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            defaults.update(data)
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    return defaults


def save_config(data: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def monitor_rects() -> List[Tuple[int, int, int, int]]:
    """当前真实存在的显示器矩形（物理像素，虚拟桌面坐标）。

    拔掉/关掉的显示器不会出现在列表里——这正是判断“上次的位置还在不在屏上”的依据。
    取不到时退回主屏矩形，保证调用方永远有东西可用。
    """
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            found: List[Tuple[int, int, int, int]] = []
            callback = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.POINTER(wintypes.RECT), ctypes.c_void_p)

            def _collect(_hmon, _hdc, lprc, _data):
                r = lprc.contents
                found.append((r.left, r.top, r.right, r.bottom))
                return 1

            ctypes.windll.user32.EnumDisplayMonitors(0, 0, callback(_collect), 0)
            if found:
                return found
        except Exception:
            pass
    try:
        import ctypes

        user32 = ctypes.windll.user32
        return [(0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))]
    except Exception:
        pass
    return []


# --------------------------------------------------------------------------- 界面

class Bar(tk.Canvas):
    """细进度条。"""

    def __init__(self, parent, height: int = 4, bg_color: str = PANEL_SOFT) -> None:
        super().__init__(parent, height=height, bg=bg_color, highlightthickness=0, bd=0)
        self._fill = self.create_rectangle(0, 0, 0, height, fill=ACCENT, width=0)
        self._ratio = 0.0
        self._height = height
        self.bind("<Configure>", lambda _e: self._redraw())

    def set_ratio(self, ratio: float, color: str = ACCENT) -> None:
        self._ratio = max(0.0, min(1.0, float(ratio)))
        self.itemconfigure(self._fill, fill=color)
        self._redraw()

    def _redraw(self) -> None:
        width = max(1, self.winfo_width())
        self.coords(self._fill, 0, 0, width * self._ratio, self._height)


class Overlay:
    def __init__(self) -> None:
        self.config = load_config()
        self.store = TaskStore(Path(os.environ.get("PIKPAK_TASKDB") or DEFAULT_DB))
        self.meter = SpeedMeter()
        self.sample = Sample(tasks=[])
        self.recently_done: List[Tuple[str, float]] = []
        self._prev_names: Dict[int, str] = {}
        self._after_id: Optional[str] = None
        self._drag_offset = (0, 0)  # 千万别叫 _drag：会盖掉同名方法
        self.collapsed = bool(self.config.get("collapsed", False))
        self.dpi = 96
        self.scale = 1.0

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.configure(bg=BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", bool(self.config.get("topmost", True)))
        try:
            self.root.attributes("-alpha", float(self.config.get("alpha", 0.95)))
        except tk.TclError:
            pass

        # 先把 1x1 窗口丢到目标位置，读到那块显示器的 DPI 再排版
        saved = self._saved_position()
        target = saved if saved and self._restore_allowed(saved) else None
        if target:
            probe = target
        else:
            # 主屏（虚拟桌面原点永远在主屏左上角）靠右上一带，随便取一个必在主屏上的点
            probe = (max(1, self._primary_size()[0] - 120), 120)
        self.root.geometry(f"1x1+{probe[0]}+{probe[1]}")
        self.root.update_idletasks()
        self.dpi = self._window_dpi() or 96
        self.scale = self.dpi / 96.0

        if target:
            pos = target
        else:
            pos = self._default_position()
            # 记下修正后的位置：即使这次是“因为屏没了才回主屏”，配置里也不再是死坐标
            if saved != pos:
                self.config["x"], self.config["y"] = pos
                save_config(self.config)

        self._build()
        self._place(*pos)
        self.root.bind("<Escape>", lambda _e: self.close())
        self._build_menu()
        self._tick()

    # -- DPI ---------------------------------------------------------------
    def _px(self, value: float) -> int:
        return max(1, int(round(value * self.scale)))

    def _f(self, size_px: float, weight: Optional[str] = None, family: str = FONT):
        """负数字号 = 像素高度，跨 DPI 时精确可控。"""
        size = -self._px(size_px)
        return (family, size, weight) if weight else (family, size)

    def _window_dpi(self) -> int:
        forced = os.environ.get("PIKPAK_OVERLAY_DPI")  # 调试：假装其它缩放
        if forced and forced.isdigit():
            return int(forced)
        if sys.platform != "win32":
            return 96
        try:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = self.root.winfo_id()
            root_hwnd = user32.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
            dpi = user32.GetDpiForWindow(root_hwnd)
            return int(dpi) if dpi else 96
        except Exception:
            return 96

    def _primary_size(self) -> Tuple[int, int]:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            return (user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
        except Exception:
            return (self.root.winfo_screenwidth(), self.root.winfo_screenheight())

    def _saved_position(self) -> Optional[Tuple[int, int]]:
        x, y = self.config.get("x"), self.config.get("y")
        if isinstance(x, int) and isinstance(y, int):
            return (x, y)
        return None

    def _restore_allowed(self, pos: Tuple[int, int]) -> bool:
        """要不要沿用上次的位置。

        两条门槛：设置里勾了「启动回主屏」就不用；勾掉的话还得看那个点是否
        落在**当前存在**的显示器上——第三块屏拔掉/关掉后，像素点还在虚拟桌面
        之外，窗口就会变成“有进程、没窗口、任务栏也点不到”。
        """
        if bool(self.config.get("start_on_primary", True)):
            return False
        rects = monitor_rects()
        if not rects:
            return False
        x, y = pos
        return any(left <= x < right and top <= y < bottom for left, top, right, bottom in rects)

    def _default_position(self) -> Tuple[int, int]:
        """默认落点：主屏右上角，离边 60px、离顶 120px。"""
        pw, _ph = self._primary_size()
        return (max(0, pw - self._px(360) - self._px(60)), self._px(120))

    def move_to_primary(self) -> None:
        """右键菜单：把窗口拉回主屏（拖飞或换屏后的救回入口）。"""
        # 顺序不能反：先改坐标再 lift，Tk 会拿还没生效的旧位置把窗口“摆回去”
        self.root.lift()
        self._place(*self._default_position())
        self._save()

    def _check_dpi(self) -> None:
        dpi = self._window_dpi()
        if dpi and abs(dpi - self.dpi) >= 1 and dpi >= 96:
            self._apply_dpi(dpi)

    def _apply_dpi(self, dpi: int) -> None:
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self.dpi = dpi
        self.scale = dpi / 96.0
        self.outer.destroy()
        self._build()
        self._place(x, y)
        self._render(time.time())

    # -- 界面搭建 -----------------------------------------------------------
    def _build(self) -> None:
        self.outer = tk.Frame(self.root, bg=BG, highlightthickness=1, highlightbackground=BORDER)
        self.outer.pack(fill="both", expand=True)

        self.header = tk.Frame(self.outer, bg=PANEL, height=self._px(34))
        self.header.pack(fill="x")
        self.header.pack_propagate(False)

        self.dot = tk.Label(self.header, text="●", fg=MUTED, bg=PANEL, font=self._f(12))
        self.dot.pack(side="left", padx=(self._px(11), self._px(4)))
        self.title = tk.Label(self.header, text="PikPak 下载", fg=TEXT, bg=PANEL,
                              font=self._f(12, "bold"))
        self.title.pack(side="left")
        self.header_speed = tk.Label(self.header, text="", fg=ACCENT, bg=PANEL,
                                     font=self._f(12, None, FONT_NUM))
        self.header_speed.pack(side="left", padx=(self._px(8), 0))

        self.btn_close = self._hbtn("×", self.close, RED)
        self.btn_fold = self._hbtn("−", self.toggle_collapse, TEXT)
        self.btn_pin = self._hbtn("置顶" if not self.config.get("topmost", True) else "取消置顶",
                                  self.toggle_topmost, TEXT)
        self._no_drag = {self.btn_close, self.btn_fold, self.btn_pin}

        self.body = tk.Frame(self.outer, bg=BG, padx=self._px(12), pady=self._px(10))
        self.body.pack(fill="both", expand=True)

        hero = tk.Frame(self.body, bg=BG)
        hero.pack(fill="x")
        self.speed_label = tk.Label(hero, text="0 B/s", bg=BG, fg=TEXT,
                                    font=self._f(27, "bold", FONT_NUM))
        self.speed_label.pack(side="left")
        self.count_label = tk.Label(hero, text="空闲", bg=BG, fg=MUTED, font=self._f(12))
        self.count_label.pack(side="right", pady=(self._px(8), 0))

        self.total_bar = Bar(self.body, height=self._px(4))
        self.total_bar.pack(fill="x", pady=(self._px(8), self._px(2)))
        self.total_label = tk.Label(self.body, text="", bg=BG, fg=MUTED, font=self._f(11))
        self.total_label.pack(anchor="w")

        self.rows: List[dict] = []
        self.list_frame = tk.Frame(self.body, bg=BG)
        self.list_frame.pack(fill="both", expand=True, pady=(self._px(8), 0))
        for _ in range(MAX_ROWS):
            self.rows.append(self._make_row(self.list_frame))

        self.footer = tk.Label(self.body, text="", bg=BG, fg=MUTED, font=self._f(11), anchor="w")
        self.footer.pack(fill="x", pady=(self._px(8), 0))

        self._bind_drag_all(self.outer)

    def _bind_drag_all(self, widget) -> None:
        """整块面板都能拖（标题按钮除外），右键同样弹出菜单。"""
        if widget not in getattr(self, "_no_drag", set()):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)
            widget.bind("<Button-3>", lambda e: self.menu.post(e.x_root, e.y_root))
            try:
                widget.configure(cursor="fleur")
            except tk.TclError:
                pass
        for child in widget.winfo_children():
            self._bind_drag_all(child)

    def _hbtn(self, label: str, command, fg: str) -> tk.Label:
        btn = tk.Label(self.header, text=label, bg=PANEL, fg=fg, cursor="hand2",
                       font=self._f(11), padx=self._px(6))
        btn.pack(side="right", padx=(0, self._px(4)), pady=self._px(6))
        btn.bind("<Button-1>", lambda _e: command())
        btn.bind("<Enter>", lambda _e: btn.configure(fg=ACCENT))
        btn.bind("<Leave>", lambda _e: btn.configure(fg=fg))
        return btn

    def _make_row(self, parent) -> dict:
        frame = tk.Frame(parent, bg=BG)
        name = tk.Label(frame, text="", bg=BG, fg=TEXT, font=self._f(11), anchor="w")
        name.pack(fill="x")
        bar = Bar(frame, height=self._px(3))
        bar.pack(fill="x", pady=(self._px(3), self._px(2)))
        meta = tk.Label(frame, text="", bg=BG, fg=MUTED, font=self._f(11), anchor="w")
        meta.pack(fill="x")
        return {"frame": frame, "name": name, "bar": bar, "meta": meta}

    def _build_menu(self) -> None:
        self.menu = tk.Menu(self.root, tearoff=0, bg=PANEL, fg=TEXT,
                            activebackground=ACCENT, activeforeground="#0C1015",
                            bd=0, font=self._f(12))
        self.menu.add_command(label="置顶 / 取消置顶", command=self.toggle_topmost)
        self.menu.add_command(label="折叠 / 展开", command=self.toggle_collapse)
        self.menu.add_command(label="移动回主屏", command=self.move_to_primary)
        self.menu.add_command(label="设置…", command=self.open_settings)
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=self.close)

    def open_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.configure(bg=BG)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.geometry(f"+{self.root.winfo_x() + self._px(30)}"
                     f"+{self.root.winfo_y() + self._px(40)}")

        tk.Label(win, text="透明度", bg=BG, fg=TEXT, font=self._f(12, "bold")).pack(
            anchor="w", padx=self._px(14), pady=(self._px(12), 0))
        alpha_var = tk.DoubleVar(value=float(self.config.get("alpha", 0.95)))

        def on_alpha(_value=None) -> None:
            try:
                self.root.attributes("-alpha", float(alpha_var.get()))
            except tk.TclError:
                pass

        tk.Scale(win, from_=0.55, to=1.0, resolution=0.01, orient="horizontal",
                 variable=alpha_var, bg=BG, fg=TEXT, troughcolor=PANEL_SOFT,
                 highlightthickness=0, length=self._px(270), command=on_alpha,
                 font=self._f(11)).pack(padx=self._px(14))

        tk.Label(win, text="刷新间隔（秒）", bg=BG, fg=TEXT, font=self._f(12, "bold")).pack(
            anchor="w", padx=self._px(14), pady=(self._px(6), self._px(2)))
        interval_var = tk.StringVar(value=str(self.config.get("interval", 1.0)))
        ttk.Combobox(win, textvariable=interval_var, values=["0.5", "1", "2", "3", "5"],
                     state="readonly", width=8, font=self._f(11)).pack(
            anchor="w", padx=self._px(14))

        primary_var = tk.BooleanVar(value=bool(self.config.get("start_on_primary", True)))
        tk.Checkbutton(win, text="启动时回到主屏（不记忆位置）", variable=primary_var,
                       bg=BG, fg=TEXT, activebackground=BG, activeforeground=TEXT,
                       selectcolor=PANEL_SOFT, highlightthickness=0, bd=0,
                       font=self._f(11), anchor="w").pack(
            anchor="w", padx=self._px(10), pady=(self._px(12), 0))

        def save_and_close() -> None:
            self.config["alpha"] = round(float(alpha_var.get()), 2)
            self.config["start_on_primary"] = bool(primary_var.get())
            try:
                self.config["interval"] = float(interval_var.get())
            except ValueError:
                self.config["interval"] = 1.0
            on_alpha()
            self._save()
            win.destroy()

        tk.Button(win, text="保存", command=save_and_close, bg=ACCENT, fg="#0C1015",
                  relief="flat", font=self._f(11), padx=self._px(16),
                  pady=self._px(3)).pack(anchor="e", padx=self._px(14), pady=self._px(10))

    # -- 位置与尺寸 ---------------------------------------------------------
    def _window_height(self, row_count: int) -> int:
        # 34 头部 + 10 上边距 + 34 hero + 4 bar + 16 标签 + 8 间距 + 44*行 + 20 页脚 + 12 下边距
        return self._px(34 + 10 + 34 + 4 + 16 + 8 + 44 * row_count + 20 + 12)

    def _place(self, x: int, y: int) -> None:
        width = self._px(360)
        height = self._px(34) if self.collapsed else self._window_height(MAX_ROWS)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        if self.collapsed:
            self.body.pack_forget()
            self.btn_fold.configure(text="＋")

    def _apply_height(self, row_count: int) -> None:
        """按内容实际需求高度贴边，避免最后一行被切掉。"""
        if self.collapsed:
            return
        self.root.update_idletasks()
        width = self._px(360)
        target = max(self._px(120), self.outer.winfo_reqheight())
        if abs(self.root.winfo_width() - width) > 1 or abs(self.root.winfo_height() - target) > 1:
            self.root.geometry(f"{width}x{target}")

    def _start_drag(self, event) -> None:
        self._drag_offset = (event.x_root - self.root.winfo_x(),
                             event.y_root - self.root.winfo_y())

    def _virtual_screen(self) -> Tuple[int, int, int, int]:
        """整个虚拟桌面（多屏合并）的左上角与宽高。

        Tk 的 winfo_screenwidth/height 只给主屏，用它做边界会把窗口卡在主屏里。
        """
        try:
            import ctypes

            user32 = ctypes.windll.user32
            return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
                    user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))
        except Exception:
            return (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight())

    def _drag(self, event) -> None:
        x = event.x_root - self._drag_offset[0]
        y = event.y_root - self._drag_offset[1]
        vx, vy, vw, vh = self._virtual_screen()
        keep_x, keep_y = self._px(80), self._px(60)
        x = max(vx - self.root.winfo_width() + keep_x, min(x, vx + vw - keep_x))
        y = max(vy, min(y, vy + vh - keep_y))
        self.root.geometry(f"+{x}+{y}")

    def _end_drag(self, _event=None) -> None:
        self._save()

    # -- 交互 --------------------------------------------------------------
    def toggle_topmost(self) -> None:
        value = not bool(self.config.get("topmost", True))
        self.config["topmost"] = value
        self.root.attributes("-topmost", value)
        self.btn_pin.configure(text="取消置顶" if value else "置顶")
        self._save()

    def toggle_collapse(self) -> None:
        self.collapsed = not self.collapsed
        if self.collapsed:
            self.body.pack_forget()
            self.btn_fold.configure(text="＋")
            self.root.geometry(f"{self._px(360)}x{self._px(34)}")
        else:
            self.body.pack(fill="both", expand=True)
            self.btn_fold.configure(text="−")
            self._apply_height(len(self.sample.tasks[:MAX_ROWS]) or MAX_ROWS)
        self.config["collapsed"] = self.collapsed

    def _save(self) -> None:
        self.config["x"] = self.root.winfo_x()
        self.config["y"] = self.root.winfo_y()
        save_config(self.config)

    def close(self) -> None:
        self._save()
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:
                pass
        self.store.close()
        self.root.destroy()

    # -- 主循环 ------------------------------------------------------------
    def _tick(self) -> None:
        now = time.time()
        self._check_dpi()  # 拖到缩放不同的屏幕后按新 DPI 重排
        try:
            self.sample = self.store.snapshot()
            self.meter.feed(self.sample.tasks, now)
            self._render(now)
        except Exception as exc:  # 单次异常不要终止悬浮窗
            try:
                self.footer.configure(text=f"刷新异常：{exc}", fg=RED)
            except tk.TclError:
                pass
        try:
            interval = float(self.config.get("interval", 1.0))
        except (TypeError, ValueError):
            interval = 1.0
        self._after_id = self.root.after(max(500, int(interval * 1000)), self._tick)

    def _render(self, now: float) -> None:
        tasks = self.sample.tasks
        total_speed = self.meter.total_speed if tasks else 0.0
        self._track_finishes(tasks, now)

        if not self.sample.db_ok:
            self.dot.configure(fg=RED)
            self.speed_label.configure(text="--", fg=MUTED)
            self.count_label.configure(text="未连接")
            self.total_bar.set_ratio(0, RED)
            missing = not self.store.db_path.exists()
            self.total_label.configure(
                text="找不到 PikPak 任务库" if missing else "任务库暂时读不到（可能正在写入）")
            self.header_speed.configure(text="")
            self.footer.configure(
                text="启动 PikPak 客户端后会自动恢复" if missing else "稍后自动重试", fg=WARN)
            self._fill_rows([])
            self._apply_height(1)
            return

        if not tasks:
            self.dot.configure(fg=BLUE)
            self.speed_label.configure(text="空闲", fg=MUTED)
            self.count_label.configure(text="暂无下载任务")
            self.total_bar.set_ratio(0.0, BORDER)
            self.total_label.configure(text="")
            self.header_speed.configure(text="")
            self._fill_rows([])
            footer = "PikPak 未在下载"
            if self.recently_done:
                footer = f"✔ 刚完成 {self.recently_done[-1][0]}"
            if self.sample.done_today:
                footer += f" · 今日完成 {self.sample.done_today}"
            if self.sample.message:
                footer = self.sample.message[:46]
            self.footer.configure(text=footer, fg=MUTED)
            self._apply_height(1)
            return

        self.dot.configure(fg=ACCENT)
        self.speed_label.configure(text=fmt_speed(total_speed), fg=ACCENT)
        self.header_speed.configure(text=fmt_speed(total_speed))
        self.count_label.configure(text=f"{len(tasks)} 个下载中")

        done_bytes = sum(t.received for t in tasks)
        total_bytes = sum(t.size for t in tasks)
        ratio = (done_bytes / total_bytes) if total_bytes else 0.0
        self.total_bar.set_ratio(ratio, ACCENT)
        eta = (total_bytes - done_bytes) / total_speed if total_speed > 0 else 0
        self.total_label.configure(
            text=f"总进度 {ratio * 100:.1f}%  ·  {fmt_size(done_bytes)} / {fmt_size(total_bytes)}"
                 f"  ·  剩余 {fmt_eta(eta)}")

        rows = sorted(tasks, key=lambda t: (-self.meter.speed_of(t.task_id), t.remaining))[:MAX_ROWS]
        self._fill_rows([(t, self.meter.speed_of(t.task_id)) for t in rows])

        parts = [f"每 {self.config.get('interval', 1.0):g} 秒刷新"]
        if len(tasks) > MAX_ROWS:
            parts.append(f"另有 {len(tasks) - MAX_ROWS} 个任务")
        if self.sample.done_today:
            parts.append(f"今日完成 {self.sample.done_today}")
        if self.recently_done:
            parts.append(f"✔ {short_name(self.recently_done[-1][0], 18)}")
        self.footer.configure(text="  ·  ".join(parts), fg=MUTED)

    def _fill_rows(self, items) -> None:
        now = time.time()
        for index, row in enumerate(self.rows):
            if index < len(items):
                task, speed = items[index]
                row["frame"].pack(fill="x", pady=(0, self._px(6)))
                row["name"].configure(text=short_name(task.name, 34))
                row["bar"].set_ratio(task.percent / 100.0, ACCENT if speed > 0 else WARN)
                bits = [f"{task.percent:.0f}%", f"{fmt_size(task.received)} / {fmt_size(task.size)}"]
                if speed > 0:
                    bits.append(fmt_speed(speed))
                    bits.append(f"剩 {fmt_eta(task.remaining / speed)}")
                elif task.percent >= 99.9:
                    bits.append("收尾中")
                else:
                    bits.append("等待数据…" if self.meter.age_of(task.task_id, now) < 4 else "停滞")
                row["meta"].configure(text="  ·  ".join(bits))
            else:
                row["frame"].pack_forget()
        self._apply_height(len(items))

    def _track_finishes(self, tasks: List[Task], now: float) -> None:
        current = {t.task_id: t for t in tasks}
        for task_id, name in list(self._prev_names.items()):
            if task_id not in current:
                self.recently_done.append((name, now))
        self._prev_names = {t.task_id: t.name for t in tasks}
        self.recently_done = [(n, t) for n, t in self.recently_done if now - t < 25][-3:]

    def run(self) -> None:
        self.root.mainloop()


# --------------------------------------------------------------------------- 入口

def probe() -> int:
    store = TaskStore(Path(os.environ.get("PIKPAK_TASKDB") or DEFAULT_DB))
    sample = store.snapshot()
    meter = SpeedMeter()
    meter.feed(sample.tasks, time.time())
    if "--timed" in sys.argv:  # 采 6 秒，跨过任务库的落盘节奏
        for _ in range(6):
            time.sleep(1.0)
            sample = store.snapshot()
            meter.feed(sample.tasks, time.time())
    payload = {
        "db": str(store.db_path),
        "db_ok": sample.db_ok,
        "message": sample.message,
        "done_today": sample.done_today,
        "errors": sample.error_count,
        "count": len(sample.tasks),
        "speed_bytes_per_sec": round(meter.total_speed, 1),
        "speed_human": fmt_speed(meter.total_speed),
        "tasks": [
            {
                "name": t.name,
                "size": t.size,
                "received": t.received,
                "db_received": t.db_received,
                "percent": round(t.percent, 1),
                "speed_bytes_per_sec": round(meter.speed_of(t.task_id), 1),
                "speed_human": fmt_speed(meter.speed_of(t.task_id)),
            }
            for t in sample.tasks
        ],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    store.close()
    return 0


def enable_per_monitor_dpi() -> None:
    """按显示器感知 DPI（必须发生在任何窗口创建之前）。

    默认的 system-aware 会让 Windows 把窗口位图拉伸到副屏的缩放比例，
    缩放不同的显示器上会发糊；per-monitor v2 由程序自己按当前屏 DPI 重排。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        try:
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except Exception:
            pass
        try:
            if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:
                return
        except Exception:
            pass
        user32.SetProcessDPIAware()
    except Exception:
        pass


def main() -> int:
    if "--probe" in sys.argv:
        return probe()
    enable_per_monitor_dpi()
    app = Overlay()
    app.run()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        log = CONFIG_DIR / "crash.log"
        log.write_text(traceback.format_exc(), encoding="utf-8")
        if "--probe" in sys.argv:
            traceback.print_exc()
            raise SystemExit(1)
        try:
            messagebox.showerror(APP_NAME, f"启动失败，日志：\n{log}")
        except Exception:
            pass
        raise
