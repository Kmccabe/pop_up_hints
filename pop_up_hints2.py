"""
pop_up_hints2.py (Windows-only)

Tray app + global hotkey -> Tk popup window with 2-level hints UI:
  (1) App picker
  (2) Hints list (search + display)

V2 changes vs pop_up_hints1.py:
- Display-only: each hint renders as "<hotkey> description" (unchanged)
- No clipboard, no execution (unchanged)
- Enter: closes popup (fast) (unchanged)
- Esc: closes popup from anywhere (global)  (as in your current working version)
- Backspace: back (hints -> apps) (unchanged from your current file)
- Drag-to-move: draggable header bar (unchanged from your current file)

NEW in V2:
1) Tray menu item: "Reload hints"
   - Re-reads commands.json immediately.
   - If popup is open, refreshes the current view.
2) Remember "most recent app" (session-only)
   - When opening the popup, the Apps list auto-selects the last app you opened.

Optional polish included:
3) Ctrl+R inside the popup reloads hints (same as tray "Reload hints").

Dependencies:
  pip install pystray pillow pywin32

Run:
  python pop_up_hints2.py
"""

from __future__ import annotations

import sys
import json
import queue
import threading
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Any

import tkinter as tk

import pystray
from pystray import MenuItem as Item
from PIL import Image, ImageDraw

import win32con

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

# ---------- user32/kernel32 bindings ----------
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_RegisterHotKey = _user32.RegisterHotKey
_RegisterHotKey.argtypes = [wintypes.HWND, wintypes.INT, wintypes.UINT, wintypes.UINT]
_RegisterHotKey.restype = wintypes.BOOL

_UnregisterHotKey = _user32.UnregisterHotKey
_UnregisterHotKey.argtypes = [wintypes.HWND, wintypes.INT]
_UnregisterHotKey.restype = wintypes.BOOL

_PostThreadMessageW = _user32.PostThreadMessageW
_PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_PostThreadMessageW.restype = wintypes.BOOL

_GetMessageW = _user32.GetMessageW
_GetMessageW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.UINT]
_GetMessageW.restype = ctypes.c_int  # preserve -1

_GetCurrentThreadId = _kernel32.GetCurrentThreadId
_GetCurrentThreadId.argtypes = []
_GetCurrentThreadId.restype = wintypes.DWORD

# --- positioning / monitor work-area ---
_GetCursorPos = _user32.GetCursorPos
_GetCursorPos.argtypes = [ctypes.c_void_p]
_GetCursorPos.restype = wintypes.BOOL

_MonitorFromPoint = _user32.MonitorFromPoint
_MonitorFromPoint.argtypes = [ctypes.c_longlong, wintypes.DWORD]  # POINT packed into int64
_MonitorFromPoint.restype = wintypes.HMONITOR

_GetMonitorInfoW = _user32.GetMonitorInfoW
_GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
_GetMonitorInfoW.restype = wintypes.BOOL

MONITOR_DEFAULTTONEAREST = 2


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


def _pack_point_to_int64(x: int, y: int) -> int:
    return (ctypes.c_uint32(x).value) | (ctypes.c_uint64(ctypes.c_uint32(y).value).value << 32)


def get_cursor_pos() -> tuple[int, int]:
    pt = POINT()
    ok = bool(_GetCursorPos(ctypes.byref(pt)))
    if not ok:
        return (200, 200)
    return (int(pt.x), int(pt.y))


def get_work_area_for_point(x: int, y: int) -> tuple[int, int, int, int]:
    packed = _pack_point_to_int64(x, y)
    hmon = _MonitorFromPoint(packed, MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    ok = bool(_GetMonitorInfoW(hmon, ctypes.byref(mi)))
    if not ok:
        return (0, 0, 1920, 1080)
    return (int(mi.rcWork.left), int(mi.rcWork.top), int(mi.rcWork.right), int(mi.rcWork.bottom))


# ---------- config + parsing (hotkey) ----------
CONFIG_PATH = Path(__file__).with_name("config.json")

MOD_MAP = {
    "CTRL": win32con.MOD_CONTROL,
    "ALT": win32con.MOD_ALT,
    "SHIFT": win32con.MOD_SHIFT,
    "WIN": win32con.MOD_WIN,
}

NAMED_KEYS = {
    "SPACE": win32con.VK_SPACE,
    "ESC": win32con.VK_ESCAPE,
    "ESCAPE": win32con.VK_ESCAPE,
    "TAB": win32con.VK_TAB,
    "ENTER": win32con.VK_RETURN,
    "RETURN": win32con.VK_RETURN,
    "BACKSPACE": win32con.VK_BACK,
    "BKSP": win32con.VK_BACK,
    "UP": win32con.VK_UP,
    "DOWN": win32con.VK_DOWN,
    "LEFT": win32con.VK_LEFT,
    "RIGHT": win32con.VK_RIGHT,
    "HOME": win32con.VK_HOME,
    "END": win32con.VK_END,
    "PGUP": win32con.VK_PRIOR,
    "PAGEUP": win32con.VK_PRIOR,
    "PGDN": win32con.VK_NEXT,
    "PAGEDOWN": win32con.VK_NEXT,
    "DEL": win32con.VK_DELETE,
    "DELETE": win32con.VK_DELETE,
    "INS": win32con.VK_INSERT,
    "INSERT": win32con.VK_INSERT,
}

DEFAULT_CFG = {
    "hotkey": {
        "modifiers": ["CTRL", "ALT", "SHIFT"],
        "key": "K",
        "label": "Ctrl+Alt+Shift+K",
    }
}


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_config(path: Path) -> dict:
    if not path.exists():
        _atomic_write_json(path, DEFAULT_CFG)
        return dict(DEFAULT_CFG)

    try:
        raw = path.read_text(encoding="utf-8")
        cfg = json.loads(raw)
        if not isinstance(cfg, dict):
            raise ValueError("config root is not an object")
        return cfg
    except Exception:
        _atomic_write_json(path, DEFAULT_CFG)
        return dict(DEFAULT_CFG)


def modifiers_to_mask(mods: object) -> Optional[int]:
    if not isinstance(mods, list) or not mods:
        return None
    mask = 0
    for m in mods:
        if not isinstance(m, str):
            return None
        key = m.strip().upper()
        if key not in MOD_MAP:
            return None
        mask |= MOD_MAP[key]
    return mask


def key_to_vk(key: object) -> Optional[int]:
    if not isinstance(key, str) or not key.strip():
        return None
    k = key.strip().upper()

    if k in NAMED_KEYS:
        return int(NAMED_KEYS[k])

    if k.startswith("F") and k[1:].isdigit():
        n = int(k[1:])
        if 1 <= n <= 24:
            return int(win32con.VK_F1 + (n - 1))
        return None

    if len(k) == 1:
        return ord(k)

    return None


def canonical_label(mods: list[str], key: str) -> str:
    order = ["CTRL", "ALT", "SHIFT", "WIN"]
    mods_up = {m.strip().upper() for m in mods if isinstance(m, str)}
    parts = []
    for m in order:
        if m in mods_up:
            parts.append(m.title() if m != "WIN" else "Win")
    parts.append(key.strip().upper())
    return "+".join(parts)


def hotkey_from_config(cfg: dict) -> Optional["HotkeySpec"]:
    hk = cfg.get("hotkey")
    if not isinstance(hk, dict):
        return None

    mods_list = hk.get("modifiers")
    key_str = hk.get("key")
    label = hk.get("label")

    mask = modifiers_to_mask(mods_list)
    vk = key_to_vk(key_str)

    if mask is None or vk is None:
        return None

    if not isinstance(label, str) or not label.strip():
        label = canonical_label(mods_list, str(key_str))

    return HotkeySpec(id=1, modifiers=mask, vk=vk, label=label)


def persist_hotkey(path: Path, mods_list: list[str], key_str: str, label: str) -> None:
    cfg = {"hotkey": {"modifiers": mods_list, "key": key_str, "label": label}}
    _atomic_write_json(path, cfg)


# ---------- commands.json (hints) ----------
COMMANDS_PATH = Path(__file__).with_name("commands.json")

DEFAULT_COMMANDS: dict[str, Any] = {
    "apps": [
        {
            "id": "obsidian",
            "label": "Obsidian",
            "commands": [
                {"hotkey": "Ctrl+P", "desc": "Command palette"},
                {"hotkey": "Ctrl+O", "desc": "Quick switcher"},
                {"hotkey": "Ctrl+Shift+F", "desc": "Search in all files"},
                {"hotkey": "Ctrl+G", "desc": "Open graph view"},
                {"hotkey": "Ctrl+E", "desc": "Toggle preview/edit mode"},
            ],
        },
        {
            "id": "vscode",
            "label": "VS Code",
            "commands": [
                {"hotkey": "Ctrl+Shift+P", "desc": "Command palette"},
                {"hotkey": "Ctrl+P", "desc": "Quick open file"},
                {"hotkey": "Ctrl+`", "desc": "Toggle terminal"},
                {"hotkey": "Ctrl+Shift+F", "desc": "Find in files"},
                {"hotkey": "F12", "desc": "Go to definition"},
            ],
        },
        {
            "id": "git",
            "label": "git",
            "commands": [
                {"hotkey": "git status", "desc": "Show working tree status"},
                {"hotkey": "git add -A", "desc": "Stage all changes"},
                {"hotkey": "git commit -m \"…\"", "desc": "Commit staged changes"},
                {"hotkey": "git pull", "desc": "Fetch + merge/rebase from upstream"},
                {"hotkey": "git push", "desc": "Push to remote"},
            ],
        },
        {"id": "github", "label": "GitHub", "commands": []},
        {"id": "mtree", "label": "mTree", "commands": []},
        {"id": "btree", "label": "bTree", "commands": []},
    ]
}


def load_commands(path: Path) -> dict[str, Any]:
    if not path.exists():
        _atomic_write_json(path, DEFAULT_COMMANDS)
        return json.loads(json.dumps(DEFAULT_COMMANDS))

    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("commands root is not an object")
        apps = data.get("apps")
        if not isinstance(apps, list):
            raise ValueError("commands['apps'] is not a list")
        for a in apps:
            if not isinstance(a, dict):
                raise ValueError("app is not an object")
            if not isinstance(a.get("id"), str) or not a.get("id"):
                raise ValueError("app.id missing/invalid")
            if not isinstance(a.get("label"), str) or not a.get("label"):
                raise ValueError("app.label missing/invalid")
            cmds = a.get("commands")
            if cmds is None:
                a["commands"] = []
            elif not isinstance(cmds, list):
                raise ValueError("app.commands is not a list")
        return data
    except Exception:
        _atomic_write_json(path, DEFAULT_COMMANDS)
        return json.loads(json.dumps(DEFAULT_COMMANDS))


# ---------- core types ----------
@dataclass
class HotkeySpec:
    id: int
    modifiers: int
    vk: int
    label: str


@dataclass(frozen=True)
class HotkeyChoice:
    modifiers: list[str]
    key: str
    label: str


class HotkeyListener(threading.Thread):
    def __init__(
        self,
        hotkey: HotkeySpec,
        on_hotkey: Callable[[], None],
        shutdown_event: threading.Event,
        enabled_event: threading.Event,
        reg_event: threading.Event,
    ) -> None:
        super().__init__(daemon=True)
        self.hotkey = hotkey
        self.on_hotkey = on_hotkey
        self.shutdown_event = shutdown_event
        self.enabled_event = enabled_event
        self.reg_event = reg_event

        self.registered_ok: bool = False
        self.register_error: int = 0
        self._thread_id: Optional[int] = None

    def stop(self) -> None:
        self.shutdown_event.set()
        if self._thread_id is not None:
            _PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)

    def run(self) -> None:
        self._thread_id = int(_GetCurrentThreadId())

        ctypes.set_last_error(0)
        self.registered_ok = bool(_RegisterHotKey(None, self.hotkey.id, self.hotkey.modifiers, self.hotkey.vk))
        if not self.registered_ok:
            self.register_error = ctypes.get_last_error()
        self.reg_event.set()

        if not self.registered_ok:
            print("RegisterHotKey FAILED:", self.register_error, "|", self.hotkey.label)
            return

        try:
            msg = MSG()
            while True:
                r = int(_GetMessageW(ctypes.byref(msg), None, 0, 0))
                if r == 0:
                    return
                if r == -1:
                    err = ctypes.get_last_error()
                    print("GetMessageW FAILED:", err)
                    return

                if msg.message == WM_HOTKEY and int(msg.wParam) == self.hotkey.id:
                    if self.enabled_event.is_set():
                        self.on_hotkey()

                if self.shutdown_event.is_set():
                    return
        finally:
            _UnregisterHotKey(None, self.hotkey.id)


# ---------- Tray icon ----------
def make_tray_image(size: int = 64) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    margin = int(size * 0.12)
    d.rounded_rectangle(
        (margin, margin, size - margin, size - margin),
        radius=int(size * 0.18),
        outline=(40, 40, 40, 255),
        width=max(2, size // 16),
        fill=(230, 230, 230, 255),
    )
    dot_r = max(2, size // 10)
    d.ellipse(
        (size // 2 - dot_r, size // 2 - dot_r, size // 2 + dot_r, size // 2 + dot_r),
        fill=(80, 80, 80, 255),
    )
    return img


# ---------- Popup UI ----------
class PopupUI:
    POPUP_W = 560
    POPUP_H = 280
    CURSOR_DX = 14
    CURSOR_DY = 18

    def __init__(self, root: tk.Tk, commands_path: Path) -> None:
        self.root = root
        self.commands_path = commands_path

        self.popup: Optional[tk.Toplevel] = None
        self.outer: Optional[tk.Frame] = None
        self.title_label: Optional[tk.Label] = None
        self.status: Optional[tk.Label] = None

        self.apps_list: Optional[tk.Listbox] = None

        self.search_var: Optional[tk.StringVar] = None
        self.search_entry: Optional[tk.Entry] = None
        self.hints_list: Optional[tk.Listbox] = None

        self.mode: str = "APPS"  # "APPS" | "HINTS"
        self.apps: list[dict[str, Any]] = []
        self.selected_app: Optional[dict[str, Any]] = None
        self.filtered_hints: list[dict[str, Any]] = []

        self._drag_start_mouse: Optional[tuple[int, int]] = None
        self._drag_start_win: Optional[tuple[int, int]] = None

        # NEW: remember most recent app (session-only)
        self.last_app_id: Optional[str] = None

    def _compute_geometry_near_cursor(self) -> str:
        x, y = get_cursor_pos()
        left, top, right, bottom = get_work_area_for_point(x, y)

        w, h = self.POPUP_W, self.POPUP_H
        px = max(left, min(x + self.CURSOR_DX, right - w))
        py = max(top, min(y + self.CURSOR_DY, bottom - h))
        return f"{w}x{h}+{px}+{py}"

    def _on_drag_start(self, event: tk.Event) -> None:
        if not (self.popup and self.popup.winfo_exists()):
            return
        self._drag_start_mouse = (int(event.x_root), int(event.y_root))
        self._drag_start_win = (int(self.popup.winfo_x()), int(self.popup.winfo_y()))

    def _on_drag_motion(self, event: tk.Event) -> None:
        if not (self.popup and self.popup.winfo_exists()):
            return
        if not self._drag_start_mouse or not self._drag_start_win:
            return

        mx0, my0 = self._drag_start_mouse
        wx0, wy0 = self._drag_start_win

        dx = int(event.x_root) - mx0
        dy = int(event.y_root) - my0

        new_x = wx0 + dx
        new_y = wy0 + dy

        self.popup.geometry(f"+{new_x}+{new_y}")

    # NEW: reload commands.json and refresh if popup is open
    def reload_commands_now(self) -> None:
        data = load_commands(self.commands_path)
        self.apps = list(data.get("apps", []))

        if not (self.popup and self.popup.winfo_exists()):
            return

        # Preserve current mode selection when possible
        if self.mode == "HINTS" and self.selected_app is not None:
            sid = str(self.selected_app.get("id", ""))
            for a in self.apps:
                if str(a.get("id", "")) == sid:
                    self.selected_app = a
                    break
            self._render_hints_view(self.selected_app)
        else:
            self._render_apps_view()

    def show_popup(self) -> None:
        # Always load latest commands on show (existing behavior)
        data = load_commands(self.commands_path)
        self.apps = list(data.get("apps", []))

        if self.popup and self.popup.winfo_exists():
            self.popup.geometry(self._compute_geometry_near_cursor())
            self.popup.deiconify()
            self.popup.lift()
            self.popup.focus_force()
            self._focus_current_view()
            return

        self.popup = tk.Toplevel(self.root)
        self.popup.overrideredirect(True)
        self.popup.attributes("-topmost", True)
        self.popup.geometry(self._compute_geometry_near_cursor())
        self.popup.resizable(False, False)

        # Esc closes popup from anywhere
        self.popup.bind("<Escape>", lambda e: self.hide_popup())

        # Optional polish: Ctrl+R reloads hints (same as tray item)
        self.popup.bind("<Control-r>", lambda e: self.reload_commands_now())
        self.popup.bind("<Control-R>", lambda e: self.reload_commands_now())

        self.outer = tk.Frame(self.popup, padx=12, pady=10, highlightthickness=1, highlightbackground="#777777")
        self.outer.pack(fill="both", expand=True)

        # --- Draggable header bar (bigger target than label text) ---
        header = tk.Frame(self.outer, padx=2, pady=2)
        header.pack(fill="x")

        self.title_label = tk.Label(
            header,
            text="Apps",
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        )
        self.title_label.pack(fill="x")

        self.title_label.config(cursor="fleur")
        header.config(cursor="fleur")

        header.bind("<ButtonPress-1>", self._on_drag_start)
        header.bind("<B1-Motion>", self._on_drag_motion)
        self.title_label.bind("<ButtonPress-1>", self._on_drag_start)
        self.title_label.bind("<B1-Motion>", self._on_drag_motion)

        body = tk.Frame(self.outer)
        body.pack(fill="both", expand=True, pady=(8, 6))
        self._body = body  # type: ignore[attr-defined]

        self.status = tk.Label(self.outer, text="", font=("Segoe UI", 9))
        self.status.pack(anchor="w")

        self.popup.bind("<Button-1>", lambda e: self._focus_current_view())

        self.mode = "APPS"
        self.selected_app = None
        self._render_apps_view()
        self.popup.after(0, self._focus_current_view)

    def _clear_body(self) -> None:
        body: tk.Frame = getattr(self, "_body")  # type: ignore[assignment]
        for child in list(body.winfo_children()):
            child.destroy()

    def _set_status(self, txt: str) -> None:
        if self.status:
            self.status.config(text=txt)

    def _focus_current_view(self) -> None:
        if self.mode == "APPS":
            if self.apps_list and self.apps_list.winfo_exists():
                self.apps_list.focus_set()
        else:
            if self.search_entry and self.search_entry.winfo_exists():
                self.search_entry.focus_set()
                self.search_entry.selection_range(0, tk.END)

    # ---------- Apps view ----------
    def _render_apps_view(self) -> None:
        self._clear_body()
        if self.title_label:
            self.title_label.config(text="Apps")
        self._set_status("Enter to open • Esc to close • Ctrl+R to reload")

        body: tk.Frame = getattr(self, "_body")  # type: ignore[assignment]

        self.apps_list = tk.Listbox(body, height=10, activestyle="dotbox", font=("Segoe UI", 11))
        self.apps_list.pack(fill="both", expand=True)

        for a in self.apps:
            self.apps_list.insert(tk.END, str(a.get("label", "")))

        if self.apps:
            # NEW: default selection = last used app (session-only), else first
            select_idx = 0
            if self.last_app_id:
                for i, a in enumerate(self.apps):
                    if str(a.get("id", "")) == self.last_app_id:
                        select_idx = i
                        break
            self.apps_list.selection_clear(0, tk.END)
            self.apps_list.selection_set(select_idx)
            self.apps_list.activate(select_idx)
            self.apps_list.see(select_idx)

        self.apps_list.bind("<Return>", lambda e: self._open_selected_app())
        self.apps_list.bind("<Double-Button-1>", lambda e: self._open_selected_app())

        self.mode = "APPS"
        self._focus_current_view()

    def _open_selected_app(self) -> None:
        if not self.apps_list:
            return
        sel = self.apps_list.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.apps):
            return
        self.selected_app = self.apps[idx]

        # NEW: remember last opened app (session-only)
        self.last_app_id = str(self.selected_app.get("id", "")) or None

        self._render_hints_view(self.selected_app)

    # ---------- Hints view ----------
    @staticmethod
    def _format_hint(h: dict[str, Any]) -> str:
        hotkey = str(h.get("hotkey", "")).strip()
        desc = str(h.get("desc", "")).strip()
        if hotkey and desc:
            return f"<{hotkey}> {desc}"
        if hotkey:
            return f"<{hotkey}>"
        return desc

    def _render_hints_view(self, app: dict[str, Any]) -> None:
        self._clear_body()
        app_label = str(app.get("label", "Hints"))
        if self.title_label:
            self.title_label.config(text=f"{app_label} — Hints")
        self._set_status("Type to filter • Enter to close • Backspace to back • Ctrl+R to reload")

        body: tk.Frame = getattr(self, "_body")  # type: ignore[assignment]

        self.search_var = tk.StringVar(value="")
        self.search_entry = tk.Entry(body, textvariable=self.search_var, font=("Segoe UI", 11))
        self.search_entry.pack(fill="x", pady=(0, 8))

        self.hints_list = tk.Listbox(body, height=10, activestyle="dotbox", font=("Segoe UI", 11))
        self.hints_list.pack(fill="both", expand=True)

        self.mode = "HINTS"
        self._apply_filter()

        # Backspace goes back to Apps (from entry, list, and popup)
        if self.popup:
            self.popup.bind("<BackSpace>", lambda e: self._back_to_apps())
        self.search_entry.bind("<BackSpace>", lambda e: self._back_to_apps())
        self.hints_list.bind("<BackSpace>", lambda e: self._back_to_apps())

        # Enter closes (fast)
        self.search_entry.bind("<Return>", lambda e: self.hide_popup())
        self.hints_list.bind("<Return>", lambda e: self.hide_popup())
        self.hints_list.bind("<Double-Button-1>", lambda e: self.hide_popup())

        # From search, Down arrow jumps to list
        self.search_entry.bind("<Down>", lambda e: self._focus_list_first())

        # Filtering
        self.search_var.trace_add("write", lambda *_: self._apply_filter())

        self._focus_current_view()

    def _back_to_apps(self) -> None:
        if self.popup:
            self.popup.unbind("<BackSpace>")
        self.mode = "APPS"
        self.selected_app = None
        self._render_apps_view()

    def _focus_list_first(self) -> None:
        if not self.hints_list:
            return
        if self.hints_list.size() > 0:
            self.hints_list.selection_clear(0, tk.END)
            self.hints_list.selection_set(0)
            self.hints_list.activate(0)
        self.hints_list.focus_set()

    def _get_hints_for_selected_app(self) -> list[dict[str, Any]]:
        if not self.selected_app:
            return []
        cmds = self.selected_app.get("commands", [])
        return cmds if isinstance(cmds, list) else []

    def _apply_filter(self) -> None:
        if not self.hints_list:
            return
        q = (self.search_var.get() if self.search_var else "").strip().lower()
        hints = self._get_hints_for_selected_app()

        def matches(h: dict[str, Any]) -> bool:
            hotkey = str(h.get("hotkey", "")).lower()
            desc = str(h.get("desc", "")).lower()
            if not q:
                return True
            return (q in hotkey) or (q in desc)

        self.filtered_hints = [h for h in hints if isinstance(h, dict) and matches(h)]

        self.hints_list.delete(0, tk.END)
        for h in self.filtered_hints:
            self.hints_list.insert(tk.END, self._format_hint(h))

        if self.filtered_hints:
            self.hints_list.selection_set(0)
            self.hints_list.activate(0)

    def hide_popup(self) -> None:
        if self.popup and self.popup.winfo_exists():
            try:
                self.popup.unbind("<BackSpace>")
            except Exception:
                pass
            try:
                self.popup.destroy()
            except Exception:
                pass

        self.popup = None
        self.outer = None
        self.title_label = None
        self.status = None
        self.apps_list = None
        self.search_var = None
        self.search_entry = None
        self.hints_list = None
        self.mode = "APPS"
        self.selected_app = None
        self.filtered_hints = []
        self._drag_start_mouse = None
        self._drag_start_win = None


# ---------- main ----------
def main() -> None:
    cmd_q: "queue.Queue[str]" = queue.Queue()

    root = tk.Tk()
    root.withdraw()
    ui = PopupUI(root, COMMANDS_PATH)

    enabled_event = threading.Event()
    enabled_event.set()

    HOTKEY_CHOICES: list[HotkeyChoice] = [
        HotkeyChoice(["CTRL", "ALT", "SHIFT"], "K", "Ctrl+Alt+Shift+K"),
        HotkeyChoice(["CTRL", "ALT", "SHIFT"], "J", "Ctrl+Alt+Shift+J"),
        HotkeyChoice(["CTRL", "WIN"], "K", "Ctrl+Win+K"),
        HotkeyChoice(["WIN"], "F2", "Win+F2"),
    ]

    cfg = load_config(CONFIG_PATH)
    hk_spec = hotkey_from_config(cfg)
    fallback_choice = HOTKEY_CHOICES[0]

    current_choice: HotkeyChoice
    if hk_spec is None:
        current_choice = fallback_choice
        persist_hotkey(CONFIG_PATH, current_choice.modifiers, current_choice.key, current_choice.label)
        hk_spec = HotkeySpec(
            id=1,
            modifiers=modifiers_to_mask(current_choice.modifiers) or 0,
            vk=key_to_vk(current_choice.key) or ord("K"),
            label=current_choice.label,
        )
    else:
        hk_cfg = cfg.get("hotkey", {})
        mods_list = hk_cfg.get("modifiers")
        key_str = hk_cfg.get("key")
        label = hk_cfg.get("label")
        if isinstance(mods_list, list) and isinstance(key_str, str) and isinstance(label, str):
            current_choice = HotkeyChoice([m.upper() for m in mods_list if isinstance(m, str)], key_str.upper(), label)
        else:
            current_choice = fallback_choice

    def enqueue_show() -> None:
        cmd_q.put("SHOW")

    listener_shutdown = threading.Event()
    reg_event = threading.Event()
    listener = HotkeyListener(hk_spec, enqueue_show, listener_shutdown, enabled_event, reg_event)
    listener.start()
    reg_event.wait(timeout=2.0)

    if not listener.registered_ok:
        listener.stop()
        listener.join(timeout=1.0)

        current_choice = fallback_choice
        persist_hotkey(CONFIG_PATH, current_choice.modifiers, current_choice.key, current_choice.label)

        hk_spec = HotkeySpec(
            id=1,
            modifiers=modifiers_to_mask(current_choice.modifiers) or 0,
            vk=key_to_vk(current_choice.key) or ord("K"),
            label=current_choice.label,
        )
        listener_shutdown = threading.Event()
        reg_event = threading.Event()
        listener = HotkeyListener(hk_spec, enqueue_show, listener_shutdown, enabled_event, reg_event)
        listener.start()
        reg_event.wait(timeout=2.0)

    icon = pystray.Icon("tray_hotkey_app", icon=make_tray_image(), title="Popup Hints")

    def tray_show(_: pystray.Icon, __: Item) -> None:
        cmd_q.put("SHOW")

    def tray_reload(_: pystray.Icon, __: Item) -> None:
        cmd_q.put("RELOAD")

    def tray_toggle_hotkey(_: pystray.Icon, __: Item) -> None:
        if enabled_event.is_set():
            enabled_event.clear()
        else:
            enabled_event.set()
        try:
            icon.update_menu()
        except Exception:
            pass

    def tray_toggle_checked(_: pystray.Icon) -> bool:
        return enabled_event.is_set()

    def current_hotkey_label() -> str:
        return f"Active hotkey: {current_choice.label}"

    def set_choice(new_choice: HotkeyChoice) -> None:
        nonlocal listener, listener_shutdown, reg_event, hk_spec, current_choice

        if new_choice == current_choice:
            return

        mask = modifiers_to_mask(new_choice.modifiers)
        vk = key_to_vk(new_choice.key)
        if mask is None or vk is None:
            return

        new_spec = HotkeySpec(id=1, modifiers=mask, vk=vk, label=new_choice.label)

        listener.stop()
        listener.join(timeout=1.0)

        listener_shutdown = threading.Event()
        reg_event = threading.Event()
        new_listener = HotkeyListener(new_spec, enqueue_show, listener_shutdown, enabled_event, reg_event)
        new_listener.start()
        reg_event.wait(timeout=2.0)

        if not new_listener.registered_ok:
            new_listener.stop()
            new_listener.join(timeout=1.0)

            listener_shutdown = threading.Event()
            reg_event = threading.Event()
            prev_spec = hk_spec
            listener = HotkeyListener(prev_spec, enqueue_show, listener_shutdown, enabled_event, reg_event)
            listener.start()
            reg_event.wait(timeout=2.0)
            try:
                icon.update_menu()
            except Exception:
                pass
            return

        listener = new_listener
        hk_spec = new_spec
        current_choice = new_choice
        persist_hotkey(CONFIG_PATH, current_choice.modifiers, current_choice.key, current_choice.label)
        try:
            icon.update_menu()
        except Exception:
            pass

    def is_selected(choice: HotkeyChoice) -> Callable[[pystray.Icon], bool]:
        def _chk(_: pystray.Icon) -> bool:
            return choice == current_choice
        return _chk

    def make_choice_handler(choice: HotkeyChoice) -> Callable[[pystray.Icon, Item], None]:
        def _handler(_: pystray.Icon, __: Item) -> None:
            set_choice(choice)
        return _handler

    def tray_quit(ic: pystray.Icon, __: Item) -> None:
        listener.stop()
        cmd_q.put("QUIT")
        ic.stop()

    def build_menu() -> pystray.Menu:
        hotkey_items = []
        for choice in HOTKEY_CHOICES:
            hotkey_items.append(
                Item(
                    choice.label,
                    make_choice_handler(choice),
                    checked=is_selected(choice),
                    radio=True,
                )
            )

        return pystray.Menu(
            Item("Show popup", tray_show),
            Item("Reload hints", tray_reload),  # NEW
            Item("Hotkey enabled", tray_toggle_hotkey, checked=tray_toggle_checked),
            pystray.Menu.SEPARATOR,
            Item(lambda item: current_hotkey_label(), None, enabled=False),
            Item("Change hotkey", pystray.Menu(*hotkey_items)),
            pystray.Menu.SEPARATOR,
            Item("Quit", tray_quit),
        )

    icon.menu = build_menu()

    tray_thread = threading.Thread(target=icon.run, daemon=True)
    tray_thread.start()

    def pump_commands() -> None:
        try:
            while True:
                cmd = cmd_q.get_nowait()
                if cmd == "SHOW":
                    ui.show_popup()
                elif cmd == "RELOAD":
                    ui.reload_commands_now()
                elif cmd == "QUIT":
                    root.quit()
                    return
        except queue.Empty:
            pass
        root.after(50, pump_commands)

    root.after(50, pump_commands)

    try:
        root.mainloop()
    finally:
        listener.stop()
        try:
            icon.stop()
        except Exception:
            pass


if __name__ == "__main__":
    if sys.platform != "win32":
        raise RuntimeError("This script is Windows-only.")
    main()
