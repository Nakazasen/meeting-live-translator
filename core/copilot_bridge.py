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
import os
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


def _is_window_usable(hwnd: int) -> bool:
    """Return True if HWND is a real visible (or minimized-restorable), non-cloaked top-level window."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32")
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return False
        dwmapi = ctypes.WinDLL("dwmapi")
        cloaked = ctypes.c_int(0)
        hr = dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        if hr == 0 and cloaked.value != 0:
            return False
        return True
    except Exception:
        return True


def _bring_window_to_front(hwnd: int, win_ctrl=None) -> None:
    """Restore minimized window and reliably bring HWND to the foreground."""
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.WinDLL("user32")
        if hwnd and user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.12)
        if win_ctrl is not None:
            try:
                win_ctrl.SetActive()
            except Exception:
                pass
        if hwnd:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _click_control_center(ctrl) -> bool:
    """Click the center of a UIA control via Win32 mouse_event as fallback when SetFocus alone misses WebView2."""
    if sys.platform != "win32":
        return False
    try:
        rect = ctrl.BoundingRectangle
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w <= 4 or h <= 4:
            return False
        cx = int((rect.left + rect.right) / 2)
        cy = int((rect.top + rect.bottom) / 2)
        user32 = ctypes.WinDLL("user32")
        user32.SetCursorPos(cx, cy)
        time.sleep(0.03)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
        time.sleep(0.02)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
        return True
    except Exception:
        return False


def _read_editor_text(editor_ctrl) -> str:
    """Read current text in Copilot Lexical editor to verify Ctrl+V actually landed."""
    for getter in (
        lambda: editor_ctrl.GetValuePattern().Value,
        lambda: editor_ctrl.GetTextPattern().DocumentRange.GetText(120),
    ):
        try:
            val = getter()
            if val:
                cleaned = str(val).replace("\u200f", "").replace("\u200b", "").strip()
                if cleaned:
                    return cleaned
        except Exception:
            continue
    return ""


def _find_enabled_send_button(editor_ctrl):
    """Return an enabled Send/Submit ButtonControl near the Copilot composer, or None."""
    for aid, name, enabled, btn in _scan_nearby_buttons(editor_ctrl):
        low = f"{aid} {name}".lower()
        if enabled and any(k == name.strip().lower() or k in low for k in _SEND_BUTTON_KEYWORDS):
            if "feedback" in low or "loop" in low:
                continue
            return btn
    return None


def discover_installed_copilot_aumids() -> List[str]:
    """Discover installed Microsoft 365 Copilot / Windows Copilot AppUserModelIDs from HKCU registry (zero PowerShell)."""
    if sys.platform != "win32":
        return []
    import winreg

    aumids: List[str] = []
    seen = set()
    reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
            idx = 0
            while True:
                try:
                    pkg = winreg.EnumKey(key, idx)
                    idx += 1
                except OSError:
                    break
                low = pkg.lower()
                if low.startswith("microsoft.microsoftofficehub_"):
                    cand = "Microsoft.MicrosoftOfficeHub_8wekyb3d8bbwe!Microsoft.MicrosoftOfficeHub"
                    if cand not in seen:
                        seen.add(cand)
                        aumids.insert(0, cand)  # Prefer M365 Copilot on work PCs
                elif low.startswith("microsoft.copilot_"):
                    cand = "Microsoft.Copilot_8wekyb3d8bbwe!App"
                    if cand not in seen:
                        seen.add(cand)
                        aumids.append(cand)
    except OSError:
        pass
    return aumids


def _wait_for_copilot_window_ready(auto, wait_timeout: float) -> Tuple[bool, str]:
    """Poll using an already-initialized UIA context until a visible Copilot window + chat editor appear."""
    deadline = time.monotonic() + max(2.0, wait_timeout)
    while time.monotonic() < deadline:
        time.sleep(0.45)
        try:
            root = auto.GetRootControl()
            for win in root.GetChildren():
                title = (win.Name or "").strip()
                if "copilot" not in title.lower():
                    continue
                hwnd = int(win.NativeWindowHandle or 0)
                if not _is_window_usable(hwnd):
                    continue
                ed = _find_copilot_editor_in_window(win, title)
                if ed is not None:
                    return True, f"Đã mở sẵn {title}"
        except Exception:
            continue
    return False, "Đã mở Copilot nhưng quá thời gian chờ khung chat tải xong (hãy thử bấm Gửi ngay lại)."


def launch_copilot_app(
    *,
    wait_timeout: float = 10.0,
    on_progress: Optional[Callable[[str], None]] = None,
    _auto=None,
) -> Tuple[bool, str]:
    """Launch installed Microsoft Copilot desktop app via pure Win32 ShellExecute and wait until chat input is ready."""
    if sys.platform != "win32":
        return False, "Chỉ hỗ trợ tự mở Copilot trên Windows."

    launch_targets: List[str] = [f"shell:AppsFolder\\{a}" for a in discover_installed_copilot_aumids()]
    # Fallback URI protocols if present in HKCR
    import winreg

    for proto in ("m365copilot", "ms-copilot"):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, proto):
                launch_targets.append(f"{proto}:")
        except OSError:
            continue

    if not launch_targets:
        return False, "Không tìm thấy ứng dụng Microsoft Copilot được cài trên máy."

    launched_any = False
    last_err = ""
    for target in launch_targets:
        try:
            if on_progress:
                on_progress("🚀 Đang tự mở ứng dụng Microsoft Copilot...")
            os.startfile(target)  # Pure Win32 ShellExecuteW (no PowerShell/VBS)
            launched_any = True
            break
        except Exception as exc:
            last_err = str(exc)

    if not launched_any:
        return False, f"Không khởi chạy được Copilot: {last_err or 'unknown'}"

    if _auto is not None:
        return _wait_for_copilot_window_ready(_auto, wait_timeout)

    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        return _wait_for_copilot_window_ready(auto, wait_timeout)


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


_TREE_SCOPE_DESCENDANTS = 4
_COPILOT_EDITOR_NAME_HINTS = ("message copilot", "ask copilot", "ask anything", "nhắn tin cho copilot")


def _find_copilot_editor_in_window(win, title: str = ""):
    """Locate the M365 Copilot chat editor quickly via native C++ IUIAutomation::FindFirst/FindAll (never hangs on long chats)."""
    try:
        import uiautomation as auto
        from uiautomation.uiautomation import _AutomationClient

        uia = _AutomationClient.instance().IUIAutomation

        # 1. Exact AutomationId (fast C++ FindFirst — works in new chats & Teams Copilot panel)
        cond_aid = uia.CreatePropertyCondition(auto.PropertyId.AutomationIdProperty, COPILOT_EDITOR_AUTOMATION_ID)
        el = win.Element.FindFirst(_TREE_SCOPE_DESCENDANTS, cond_aid)
        if el:
            return auto.Control.CreateControlFromElement(el)

        # 2. For Copilot windows where existing long chats drop AutomationId, match exact composer Name in C++
        if "copilot" in (title or "").lower():
            cond_edit = uia.CreatePropertyCondition(auto.PropertyId.ControlTypeProperty, auto.ControlType.EditControl)
            for exact_name in ("Message Copilot", "Ask Copilot", "Ask anything"):
                cond_nm = uia.CreatePropertyCondition(auto.PropertyId.NameProperty, exact_name)
                cond_and = uia.CreateAndCondition(cond_edit, cond_nm)
                el2 = win.Element.FindFirst(_TREE_SCOPE_DESCENDANTS, cond_and)
                if el2:
                    return auto.Control.CreateControlFromElement(el2)

            # 3. Reverse scan of EditControls (composer is at the bottom of DOM; matches fai-EditorInput__input)
            arr = win.Element.FindAll(_TREE_SCOPE_DESCENDANTS, cond_edit)
            if arr and arr.Length > 0:
                for i in range(arr.Length - 1, -1, -1):
                    try:
                        c = auto.Control.CreateControlFromElement(arr.GetElement(i))
                        cls_low = (c.ClassName or "").lower()
                        nm_low = (c.Name or "").lower()
                        if "fai-editorinput" in cls_low or any(h in nm_low for h in _COPILOT_EDITOR_NAME_HINTS):
                            return c
                    except Exception:
                        continue
    except Exception:
        pass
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
                hwnd = int(win.NativeWindowHandle or 0)
                if not _is_window_usable(hwnd):
                    continue
                low = title.lower()
                ed = _find_copilot_editor_in_window(win, title)
                if ed is None:
                    continue
                ed_name = (ed.Name or "").strip()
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


def _locate_copilot_window_and_editor(auto, target_label: str):
    """Find a visible usable Copilot top-level window and its chat editor."""
    root = auto.GetRootControl()
    chosen_win = None
    chosen_ed = None
    chosen_label = ""
    chosen_hwnd = 0

    for win in root.GetChildren():
        try:
            title = (win.Name or "").strip()
            if not _is_candidate_copilot_window(title):
                continue
            hwnd = int(win.NativeWindowHandle or 0)
            if not _is_window_usable(hwnd):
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
                chosen_hwnd = hwnd
                if not target_label or target_label == "Tự động":
                    if lbl == "Copilot App":
                        break
                else:
                    break
        except Exception:
            continue
    return chosen_win, chosen_ed, chosen_label, chosen_hwnd


def paste_and_send_to_copilot(
    payload_text: str,
    *,
    target_label: str = "",
    auto_submit: bool = True,
    restore_focus: bool = True,
    auto_launch: bool = True,
    on_progress: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """Paste `payload_text` into Microsoft Copilot chat input, verify paste landed, and optionally invoke Send."""
    if sys.platform != "win32":
        return False, "Auto-Copilot chỉ hỗ trợ trên Windows."
    if not (payload_text or "").strip():
        return False, "Không có nội dung mới để gửi."

    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        chosen_win, chosen_ed, chosen_label, chosen_hwnd = _locate_copilot_window_and_editor(auto, target_label)

        # Auto-launch Microsoft Copilot App when closed or hidden in tray (only for Auto or Copilot App target)
        if chosen_ed is None and auto_launch and (not target_label or target_label in ("Tự động", "Copilot App")):
            launched, launch_msg = launch_copilot_app(wait_timeout=10.0, on_progress=on_progress, _auto=auto)
            if not launched:
                return False, launch_msg
            # Re-resolve newly launched Copilot window
            chosen_win, chosen_ed, chosen_label, chosen_hwnd = _locate_copilot_window_and_editor(auto, "Copilot App")
            if chosen_ed is None:
                chosen_win, chosen_ed, chosen_label, chosen_hwnd = _locate_copilot_window_and_editor(auto, "")

        if chosen_ed is None or chosen_win is None:
            return False, "Chưa thấy khung chat Copilot (hãy mở app Copilot hoặc bật panel Copilot trong Teams)."

        if is_copilot_busy_in_editor(chosen_ed):
            return False, "BUSY"

        prev_hwnd = _get_foreground_hwnd()
        prev_clip = get_clipboard_text()

        if not set_clipboard_text(payload_text):
            return False, "Không thể ghi nội dung vào Clipboard Windows."

        try:
            before_text = _read_editor_text(chosen_ed)
            pasted_ok = False
            for attempt in range(2):
                _bring_window_to_front(chosen_hwnd, chosen_win)
                time.sleep(0.14 if attempt == 0 else 0.22)
                if attempt == 0:
                    try:
                        chosen_ed.SetFocus()
                    except Exception:
                        _click_control_center(chosen_ed)
                else:
                    # Fallback on attempt 2: click directly inside editor + re-set clipboard
                    set_clipboard_text(payload_text)
                    _click_control_center(chosen_ed)
                time.sleep(0.12)
                _send_ctrl_v()
                time.sleep(0.30)

                after_text = _read_editor_text(chosen_ed)
                if (after_text and after_text != before_text) or (not before_text and _find_enabled_send_button(chosen_ed) is not None):
                    pasted_ok = True
                    break

            if not pasted_ok:
                return False, f"Không dán được nội dung vào {chosen_label} (cửa sổ chưa nhận focus)."

            sent_method = "pasted"
            if auto_submit:
                send_btn = _find_enabled_send_button(chosen_ed)
                invoked = False
                if send_btn is not None:
                    try:
                        inv = send_btn.GetInvokePattern()
                        if inv is not None:
                            inv.Invoke()
                            invoked = True
                            sent_method = "sent (button)"
                    except Exception:
                        invoked = False
                if not invoked:
                    _send_enter()
                    sent_method = "sent (Enter)"
                time.sleep(0.20)

            return True, f"Đã gửi sang {chosen_label} ({sent_method})"
        except Exception as exc:
            return False, f"Lỗi gửi Copilot: {exc}"
        finally:
            if restore_focus and prev_hwnd and prev_hwnd != chosen_hwnd:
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

    def copy_pending_to_clipboard(self, fallback_lines: Optional[List[PendingCaptionLine]] = None) -> Tuple[bool, str]:
        with self._lock:
            if self._pending:
                batch = list(self._pending)
                self._pending.clear()
                self._last_flush_ts = time.monotonic()
            elif fallback_lines:
                batch = list(fallback_lines)
            else:
                msg = "⚠ Chưa có câu sub mới nào để copy."
                self.on_status(msg)
                return False, msg
        payload = format_copilot_batch(batch)
        if set_clipboard_text(payload):
            msg = f"📋 Đã copy {len(batch)} câu kèm prompt vào Clipboard (Ctrl+V để dán)."
            self.on_status(msg)
            return True, msg
        msg = "⚠ Không ghi được vào Clipboard."
        self.on_status(msg)
        return False, msg

    def flush_now(
        self,
        *,
        ignore_idle_guard: bool = True,
        fallback_lines: Optional[List[PendingCaptionLine]] = None,
    ) -> Tuple[bool, str]:
        from_pending = True
        with self._lock:
            if self._sending:
                msg = "⏳ Đang gửi lượt trước..."
                self.on_status(msg)
                return False, msg
            if self._pending:
                batch = list(self._pending)
            elif fallback_lines:
                batch = list(fallback_lines)
                from_pending = False
            else:
                msg = "⚠ Chưa có câu sub mới để gửi — hãy nói vào Mic hoặc bật Live Captions Teams."
                self.on_status(msg)
                return False, msg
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
                auto_launch=True,
                on_progress=self.on_status,
            )
            if ok:
                with self._lock:
                    if from_pending:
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
