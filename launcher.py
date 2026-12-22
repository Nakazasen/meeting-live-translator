"""Lean zero-Tkinter Windows Launcher with Startup Delta Auto-Promote, Pure Win32 Splash & Rollback.

Follows Windows Desktop Updater rules:
- Zero tkinter/_tkinter imports (onefile launcher stays <= 10 MB, instant cold start).
- Promotes cached .updates/pending_update.json BEFORE starting main app (zero file locks).
- Guarded by per-install-root single-instance Named Mutex (released before child launch).
- Pure Win32 ctypes splash window for promotion steps (>1.5s), disabled automatically under pytest.
- Atomic root launcher self-sync & automatic rollback to previous.json if current version fails verification.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Optional

PROJECT_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.updater import (  # noqa: E402
    APP_NAME,
    DeltaUpdateEngine,
    acquire_update_lock,
    compute_file_sha256,
    schedule_deferred_cleanup,
    sync_root_launcher,
    verify_manifest_files,
    wait_for_parent_pid,
)


# ---- Pure Win32 Progress Splash (Zero Tcl/Tk, 64-bit safe ctypes) ----
class _Win32Splash:
    """Minimal native Win32 progress banner shown only during update promotion."""

    def __init__(self, title: str = "AI Live Interpreter · Updating...") -> None:
        self.title = title
        self._message = "Đang áp dụng bản cập nhật..."
        self._hwnd = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._wndproc_ref = None

    def start(self) -> None:
        if sys.platform != "win32" or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        self._thread = threading.Thread(target=self._run, name="Win32Splash", daemon=True)
        self._thread.start()

    def set_text(self, text: str) -> None:
        self._message = text
        if self._hwnd and sys.platform == "win32":
            try:
                user32 = ctypes.WinDLL("user32")
                user32.InvalidateRect.argtypes = [wintypes.HWND, wintypes.LPVOID, wintypes.BOOL]
                user32.InvalidateRect.restype = wintypes.BOOL
                user32.InvalidateRect(self._hwnd, None, True)
            except Exception:
                pass

    def close(self) -> None:
        self._stop.set()
        if self._hwnd and sys.platform == "win32":
            try:
                user32 = ctypes.WinDLL("user32")
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            LRESULT = ctypes.c_ssize_t
            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HANDLE),
                    ("hCursor", wintypes.HANDLE),  # Avoid wintypes.HCURSOR missing on Python 3.11
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                    ("hIconSm", wintypes.HANDLE),
                ]

            class PAINTSTRUCT(ctypes.Structure):
                _fields_ = [
                    ("hdc", wintypes.HDC),
                    ("fErase", wintypes.BOOL),
                    ("rcPaint", wintypes.RECT),
                    ("fRestore", wintypes.BOOL),
                    ("fIncUpdate", wintypes.BOOL),
                    ("rgbReserved", ctypes.c_byte * 32),
                ]

            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = LRESULT
            user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
            user32.BeginPaint.restype = wintypes.HDC
            user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
            user32.EndPaint.restype = wintypes.BOOL
            user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
            user32.DrawTextW.restype = ctypes.c_int
            gdi32.CreateSolidBrush.argtypes = [wintypes.DWORD]
            gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
            gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
            gdi32.SetBkMode.restype = ctypes.c_int
            gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.DWORD]
            gdi32.SetTextColor.restype = wintypes.DWORD

            def _wndproc(hwnd, msg, wparam, lparam):
                if msg == 0x000F:  # WM_PAINT
                    ps = PAINTSTRUCT()
                    hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                    gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
                    gdi32.SetTextColor(hdc, 0x00F3EDE6)  # BGR soft white
                    rc = wintypes.RECT(20, 22, 400, 95)
                    user32.DrawTextW(hdc, self._message, -1, ctypes.byref(rc), 0x0010 | 0x0001)
                    user32.EndPaint(hwnd, ctypes.byref(ps))
                    return 0
                if msg == 0x0002:  # WM_DESTROY
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = WNDPROC(_wndproc)
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"{APP_NAME}SplashWnd_{os.getpid()}"
            bg_brush = gdi32.CreateSolidBrush(0x0017110D)  # BGR for #0D1117

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.hbrBackground = bg_brush
            wc.lpszClassName = cls_name

            user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            user32.RegisterClassExW.restype = wintypes.ATOM
            user32.RegisterClassExW(ctypes.byref(wc))

            sw = user32.GetSystemMetrics(0)
            sh = user32.GetSystemMetrics(1)
            w, h = 420, 110
            x, y = (sw - w) // 2, (sh - h) // 2

            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            self._hwnd = user32.CreateWindowExW(
                0x00000008,  # WS_EX_TOPMOST
                cls_name,
                self.title,
                0x80000000 | 0x00800000,  # WS_POPUP | WS_BORDER
                x, y, w, h, None, None, hinst, None,
            )
            if not self._hwnd:
                return
            user32.ShowWindow(self._hwnd, 5)
            user32.UpdateWindow(self._hwnd)

            msg = wintypes.MSG()
            while not self._stop.is_set():
                if user32.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass


def promote_pending_update(install_root: Path) -> bool:
    """Apply cached .updates/pending_update.json if present before app boots."""
    pending_file = install_root / ".updates" / "pending_update.json"
    if not pending_file.is_file():
        return False

    splash = _Win32Splash()
    try:
        meta = json.loads(pending_file.read_text(encoding="utf-8"))
        archive_path = Path(str(meta.get("archive_path") or ""))
        kind = str(meta.get("kind") or "full")
        from_ver = str(meta.get("from_version") or "")
        if not archive_path.is_file():
            pending_file.unlink(missing_ok=True)
            return False

        splash.start()
        engine = DeltaUpdateEngine(install_root)
        if kind == "delta" and from_ver and (install_root / "apps" / from_ver).is_dir():
            stage_dir, to_ver, manifest, _, _ = engine.stage_delta_archive(
                archive_path,
                install_root / "apps" / from_ver,
                on_progress=lambda m, _f: splash.set_text(m),
            )
            engine.activate_staged_update(stage_dir, to_ver, manifest, skip_reverify=True)
        else:
            stage_dir, to_ver, manifest, _ = engine.stage_full_archive(
                archive_path,
                on_progress=lambda m, _f: splash.set_text(m),
            )
            engine.activate_staged_update(stage_dir, to_ver, manifest, skip_reverify=True)
        pending_file.unlink(missing_ok=True)
        return True
    except Exception:
        # Fail-Closed: leave active version intact and clear broken pending pointer
        pending_file.unlink(missing_ok=True)
        return False
    finally:
        splash.close()


def resolve_active_app_dir(install_root: Path) -> Optional[Path]:
    """Read current.json (falling back to previous.json if corrupted) and verify manifest hash."""
    for ptr_name in ("current.json", "previous.json"):
        ptr_file = install_root / ptr_name
        if not ptr_file.is_file():
            continue
        try:
            data = json.loads(ptr_file.read_text(encoding="utf-8"))
            app_dir = (install_root / str(data.get("app_dir") or f"apps/{data.get('version')}")).resolve()
            manifest_file = app_dir / "manifest.json"
            expected_sha = str(data.get("manifest_sha256") or "").strip().lower()
            if manifest_file.is_file() and expected_sha:
                if compute_file_sha256(manifest_file) == expected_sha:
                    return app_dir
        except Exception:
            continue
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} Launcher")
    parser.add_argument("--wait-for-pid", type=int, default=0, help="Wait for old app PID before launching")
    parser.add_argument("--health-check", action="store_true", help="Verify active installation manifest and exit")
    parser.add_argument("--foreground", action="store_true", help="Keep launcher attached to child process")
    parser.add_argument("--mic", action="store_true", help="Forward --mic to main app")
    args = parser.parse_args()

    if args.wait_for_pid > 0:
        wait_for_parent_pid(args.wait_for_pid)

    install_root = PROJECT_ROOT

    # Promote pending updates under single-instance mutex, then release BEFORE launching child (Rule #9)
    lock = acquire_update_lock(install_root)
    if lock is not None:
        try:
            promote_pending_update(install_root)
            active_dir = resolve_active_app_dir(install_root)
            if active_dir is not None:
                sync_root_launcher(install_root, active_dir)
        finally:
            lock.release()

    active_dir = resolve_active_app_dir(install_root)
    if args.health_check:
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        if active_dir is None:
            print("HEALTH_CHECK_FAIL: No verified apps/<ver> found.")
            return 2
        manifest = json.loads((active_dir / "manifest.json").read_text(encoding="utf-8"))
        ok, detail = verify_manifest_files(active_dir, manifest)
        print(f"HEALTH_CHECK={'OK' if ok else 'FAIL'}: {active_dir.name} | {detail}")
        return 0 if ok else 3

    # Build launch command (packaged versioned exe if present, otherwise source pythonw)
    extra = ["--mic"] if args.mic else []
    if active_dir is not None and (active_dir / f"{APP_NAME}.exe").is_file():
        cmd = [str(active_dir / f"{APP_NAME}.exe"), *extra]
        cwd = str(active_dir)
    elif active_dir is not None and (active_dir / "main.py").is_file():
        pyw = shutil.which("pythonw.exe") or sys.executable
        cmd = [pyw, str(active_dir / "main.py"), *extra]
        cwd = str(active_dir)
    else:
        pyw = shutil.which("pythonw.exe") or sys.executable
        cmd = [pyw, str(install_root / "main.py"), *extra]
        cwd = str(install_root)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
    proc = subprocess.Popen(cmd, cwd=cwd, creationflags=creationflags)
    schedule_deferred_cleanup(install_root, delay_seconds=3.0)
    if args.foreground:
        return proc.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
