"""Safe Windows UI Automation bridge for auto-pasting batched live captions into Microsoft Copilot.

Design guarantees:
- 100% local Windows UIA + Win32 Clipboard (zero external API calls, keeps meeting data inside M365).
- Detects both Microsoft Copilot Desktop app and Microsoft Teams built-in Copilot side panel
  via AutomationId `m365-chat-editor-target-element` (plus generic fallback labels).
- Busy-check: pauses sending while Copilot displays a "Stop responding / Stop generating" button.
- User-activity check: defers auto-paste slightly if the user typed/clicked within the last 2.0s.
- Saves and restores prior foreground window and prior clipboard text cleanly after pasting.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import sys
import threading
import time
from typing import Callable, List, Optional, Tuple

COPILOT_EDITOR_AUTOMATION_ID = "m365-chat-editor-target-element"
_STOP_BUTTON_KEYWORDS = ("stop responding", "stop generating", "cancel", "dừng phản hồi", "dừng tạo")
_SEND_BUTTON_KEYWORDS = ("send", "submit", "gửi")

DEFAULT_COPILOT_PROMPT = (
    "Dịch sát nghĩa đoạn phụ đề cuộc họp sau sang tiếng Việt rõ ràng, ngắn gọn theo từng người nói "
    "(chỉ trả về bản dịch, giữ nguyên thuật ngữ kỹ thuật):"
)


@dataclass
class CopilotTarget:
    label: str
    window_title: str
    editor_name: str
    hwnd: int


@dataclass
class PendingCaptionLine:
    time: str
    speaker: str
    text: str


# ---- Pure Win32 Clipboard & Focus Helpers ----
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_VK_CONTROL = 0x11
_VK_V = 0x56
_VK_RETURN = 0x0D
_KEYEVENTF_KEYUP = 0x0002


def get_clipboard_text() -> Optional[str]:
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
        return None
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def set_clipboard_text(text: str) -> bool:
    if sys.platform != "win32":
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    data = (text or "").encode("utf-16-le") + b"\x00\x00"
    hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
    if not hmem:
        return False
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        return False
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(hmem)

    for _ in range(6):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.04)
    else:
        return False
    try:
        user32.EmptyClipboard()
        return bool(user32.SetClipboardData(_CF_UNICODETEXT, hmem))
    finally:
        user32.CloseClipboard()


def idle_seconds_since_user_input() -> float:
    """Return seconds elapsed since the user's last keyboard or mouse input on Windows."""
    if sys.platform != "win32":
        return 999.0

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 999.0
    tick = kernel32.GetTickCount()
    elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def _get_foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = wintypes.HWND
    return int(user32.GetForegroundWindow() or 0)


def _restore_foreground_hwnd(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.WinDLL("user32")
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _send_ctrl_v() -> None:
    user32 = ctypes.WinDLL("user32")
    user32.keybd_event(_VK_CONTROL, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(_VK_V, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(_VK_V, 0, _KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    user32.keybd_event(_VK_CONTROL, 0, _KEYEVENTF_KEYUP, 0)


def _send_enter() -> None:
    user32 = ctypes.WinDLL("user32")
    user32.keybd_event(_VK_RETURN, 0, 0, 0)
    time.sleep(0.02)
    user32.keybd_event(_VK_RETURN, 0, _KEYEVENTF_KEYUP, 0)


def _is_candidate_copilot_window(title: str) -> bool:
    low = (title or "").lower()
    if not low:
        return False
    # Always inspect dedicated Copilot app and Microsoft Teams windows; only inspect browsers if tab is Copilot
    if "copilot" in low:
        return True
    if "microsoft teams" in low and not low.startswith("chat |"):
        return True
    return False


def _find_copilot_editor_in_window(win, title: str = ""):
    """Locate the M365 Copilot chat editor inside a top-level window quickly."""
    try:
        ed = win.EditControl(AutomationId=COPILOT_EDITOR_AUTOMATION_ID)
        if ed.Exists(0.35, 0):
            return ed
    except Exception:
        pass
    if "copilot" in (title or "").lower():
        for sub in ("Message Copilot", "Ask Copilot", "Ask anything"):
            try:
                ed = win.EditControl(SubName=sub)
                if ed.Exists(0.25, 0):
                    return ed
            except Exception:
                continue
    return None


def _scan_nearby_buttons(editor_ctrl) -> List[Tuple[str, str, bool, object]]:
    """Collect buttons around the Copilot chat composer."""
    container = editor_ctrl
    for _ in range(3):
        try:
            parent = container.GetParentControl()
            if parent is None:
                break
            container = parent
        except Exception:
            break

    buttons: List[Tuple[str, str, bool, object]] = []

    def walk(c, d: int = 0) -> None:
        if d > 6:
            return
        try:
            if c.ControlTypeName == "ButtonControl":
                buttons.append((c.AutomationId or "", c.Name or "", bool(c.IsEnabled), c))
                return
            for ch in c.GetChildren():
                walk(ch, d + 1)
        except Exception:
            return

    walk(container, 0)
    return buttons


def discover_copilot_targets() -> List[CopilotTarget]:
    """Find open Microsoft Copilot windows (Desktop App, Teams Copilot side panel, or Edge/Chrome tab)."""
    if sys.platform != "win32":
        return []
    import uiautomation as auto

    targets: List[CopilotTarget] = []
    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        for win in root.GetChildren():
            try:
                title = (win.Name or "").strip()
                if not _is_candidate_copilot_window(title):
                    continue
                low = title.lower()
                ed = _find_copilot_editor_in_window(win, title)
                if ed is None:
                    continue
                ed_name = (ed.Name or "").strip()
                hwnd = int(win.NativeWindowHandle or 0)
                if title == "Copilot":
                    label = "Copilot App"
                elif "microsoft teams" in low:
                    short_t = title.split("|")[0].strip()[:26]
                    label = f"Teams: {short_t}"
                else:
                    label = f"Web: {title[:26]}"
                targets.append(CopilotTarget(label=label, window_title=title, editor_name=ed_name, hwnd=hwnd))
            except Exception:
                continue
    # Prefer standalone Copilot App first, then Teams Copilot panels
    targets.sort(key=lambda t: (0 if t.label == "Copilot App" else (1 if t.label.startswith("Teams:") else 2)))
    return targets


def is_copilot_busy_in_editor(editor_ctrl) -> bool:
    for aid, name, enabled, _ in _scan_nearby_buttons(editor_ctrl):
        low = f"{aid} {name}".lower()
        if enabled and any(k in low for k in _STOP_BUTTON_KEYWORDS):
            return True
    return False


def paste_and_send_to_copilot(
    payload_text: str,
    *,
    target_label: str = "",
    auto_submit: bool = True,
    restore_focus: bool = True,
) -> Tuple[bool, str]:
    """Paste `payload_text` into Microsoft Copilot chat input and optionally invoke Send."""
    if sys.platform != "win32":
        return False, "Auto-Copilot chỉ hỗ trợ trên Windows."
    if not (payload_text or "").strip():
        return False, "Không có nội dung mới để gửi."

    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        chosen_win = None
        chosen_ed = None
        chosen_label = ""

        # Resolve target window
        for win in root.GetChildren():
            try:
                title = (win.Name or "").strip()
                if not _is_candidate_copilot_window(title):
                    continue
                low = title.lower()
                if title == "Copilot":
                    lbl = "Copilot App"
                elif "microsoft teams" in low:
                    lbl = f"Teams: {title.split('|')[0].strip()[:26]}"
                else:
                    lbl = f"Web: {title[:26]}"

                if target_label and target_label != "Tự động" and lbl != target_label:
                    continue
                ed = _find_copilot_editor_in_window(win, title)
                if ed is not None:
                    chosen_win = win
                    chosen_ed = ed
                    chosen_label = lbl
                    # If auto mode and Copilot App is found, prefer it immediately
                    if not target_label or target_label == "Tự động":
                        if lbl == "Copilot App":
                            break
                    else:
                        break
            except Exception:
                continue

        if chosen_ed is None or chosen_win is None:
            return False, "Chưa thấy khung chat Copilot (hãy mở app Copilot hoặc bật panel Copilot trong Teams)."

        if is_copilot_busy_in_editor(chosen_ed):
            return False, "BUSY"

        prev_hwnd = _get_foreground_hwnd()
        prev_clip = get_clipboard_text()

        if not set_clipboard_text(payload_text):
            return False, "Không thể ghi nội dung vào Clipboard Windows."

        try:
            # Ensure target window is restored if minimized, then focus chat editor
            try:
                chosen_win.SetActive()
            except Exception:
                pass
            time.sleep(0.06)
            chosen_ed.SetFocus()
            time.sleep(0.08)
            _send_ctrl_v()
            time.sleep(0.18)

            sent_method = "pasted"
            if auto_submit:
                # Prefer UIA InvokePattern on the Send button once React enables it
                invoked = False
                for aid, name, enabled, btn in _scan_nearby_buttons(chosen_ed):
                    low = f"{aid} {name}".lower()
                    if enabled and any(k == name.strip().lower() or k in low for k in _SEND_BUTTON_KEYWORDS):
                        if "feedback" in low or "loop" in low:
                            continue
                        inv = btn.GetInvokePattern()
                        if inv is not None:
                            inv.Invoke()
                            invoked = True
                            sent_method = "sent (button)"
                            break
                if not invoked:
                    _send_enter()
                    sent_method = "sent (Enter)"
                time.sleep(0.16)

            return True, f"Đã gửi sang {chosen_label} ({sent_method})"
        except Exception as exc:
            return False, f"Lỗi gửi Copilot: {exc}"
        finally:
            if restore_focus and prev_hwnd:
                _restore_foreground_hwnd(prev_hwnd)
            if prev_clip is not None:
                time.sleep(0.08)
                set_clipboard_text(prev_clip)


def format_copilot_batch(lines: List[PendingCaptionLine], prompt_header: str = DEFAULT_COPILOT_PROMPT) -> str:
    body = "\n".join(f"[{ln.time}] {ln.speaker}: {ln.text}" for ln in lines if ln.text.strip())
    if not body:
        return ""
    return f"{prompt_header}\n\n{body}"


class CopilotBatchDispatcher:
    """Background batcher that queues raw captions and auto-sends to Copilot on schedule without spamming."""

    def __init__(
        self,
        on_status: Callable[[str], None],
        *,
        interval_seconds: int = 18,
        min_lines_for_early_send: int = 6,
    ) -> None:
        self.on_status = on_status
        self.interval_seconds = interval_seconds
        self.min_lines_for_early_send = min_lines_for_early_send
        self.enabled: bool = False
        self.auto_send: bool = True
        self.auto_submit: bool = True
        self.target_label: str = "Tự động"

        self._lock = threading.Lock()
        self._pending: List[PendingCaptionLine] = []
        self._last_flush_ts: float = time.monotonic()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sending = False
        self.total_batches_sent = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="CopilotDispatcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def enqueue(self, timestamp: str, speaker: str, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        with self._lock:
            # Avoid exact duplicate back-to-back line
            if self._pending and self._pending[-1].speaker == speaker and self._pending[-1].text == clean:
                return
            self._pending.append(PendingCaptionLine(time=timestamp, speaker=speaker, text=clean))
            cnt = len(self._pending)
        if self.enabled:
            self.on_status(f"🤖 Copilot: đang gom {cnt} câu mới...")

    def clear_pending(self) -> None:
        with self._lock:
            self._pending.clear()
            self._last_flush_ts = time.monotonic()

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def copy_pending_to_clipboard(self) -> Tuple[bool, str]:
        with self._lock:
            if not self._pending:
                return False, "Chưa có câu sub mới nào để copy."
            batch = list(self._pending)
            self._pending.clear()
            self._last_flush_ts = time.monotonic()
        payload = format_copilot_batch(batch)
        if set_clipboard_text(payload):
            msg = f"📋 Đã copy {len(batch)} câu kèm prompt vào Clipboard (Ctrl+V để dán)."
            self.on_status(msg)
            return True, msg
        return False, "Không ghi được vào Clipboard."

    def flush_now(self, *, ignore_idle_guard: bool = True) -> Tuple[bool, str]:
        with self._lock:
            if self._sending:
                return False, "Đang gửi lượt trước..."
            if not self._pending:
                return False, "Chưa có câu sub mới để gửi."
            batch = list(self._pending)
            self._sending = True

        try:
            if not ignore_idle_guard and idle_seconds_since_user_input() < 2.2:
                self.on_status(f"🤖 Copilot: đợi bạn ngừng gõ ({len(batch)} câu đang chờ)...")
                return False, "USER_TYPING"

            payload = format_copilot_batch(batch)
            ok, msg = paste_and_send_to_copilot(
                payload,
                target_label=self.target_label,
                auto_submit=self.auto_submit,
                restore_focus=True,
            )
            if ok:
                with self._lock:
                    # Drop only the lines we sent (keep any newly arrived lines during paste!)
                    self._pending = self._pending[len(batch) :]
                    self._last_flush_ts = time.monotonic()
                    self.total_batches_sent += 1
                status = f"✅ {msg} ({len(batch)} câu · tổng {self.total_batches_sent} lượt)"
                self.on_status(status)
                return True, status

            if msg == "BUSY":
                self.on_status(f"⏳ Copilot đang trả lời — giữ {len(batch)} câu chờ lượt sau...")
                return False, "BUSY"

            self.on_status(f"⚠ {msg}")
            return False, msg
        finally:
            with self._lock:
                self._sending = False

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(1.0)
            if not self.enabled or not self.auto_send:
                continue
            with self._lock:
                cnt = len(self._pending)
                elapsed = time.monotonic() - self._last_flush_ts
                sending = self._sending
            if cnt == 0 or sending:
                continue
            due = (elapsed >= self.interval_seconds) or (cnt >= self.min_lines_for_early_send and elapsed >= 6.0)
            if due:
                self.flush_now(ignore_idle_guard=False)
            else:
                rem = max(1, int(self.interval_seconds - elapsed))
                self.on_status(f"🤖 Copilot ({self.target_label}): gom {cnt} câu · tự gửi sau {rem}s")
