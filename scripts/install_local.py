"""Zero-Admin Windows Auto-Installer & Portable Demo Kit packager for AI Live Interpreter.

Features:
- Installs from a built `.mpupdate` archive into `%LOCALAPPDATA%\\LiveMeetingInterpreter\\App`
  using `DeltaUpdateEngine` (full SHA-256 verification + `current.json` + root launcher sync).
- Preserves existing `%LOCALAPPDATA%\\LiveMeetingInterpreter\\config.json` (DPAPI user API keys untouched).
- Creates Desktop & Start Menu `.lnk` shortcuts via pure Python Win32 COM (`IShellLinkW` / `IPersistFile`)
  with ZERO PowerShell `.vbs` / `wscript.exe` / `Startup` persistence (CrowdStrike EDR compliant).
- Optionally builds a ready-to-share Portable Demo ZIP (`LiveInterpreter-<ver>-Demo-Portable.zip`)
  containing ONLY the verified `apps/<ver>/` tree + `LiveInterpreter_Launcher.exe` + `current.json`.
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
import zipfile

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.updater import (  # noqa: E402
    APP_NAME,
    LAUNCHER_EXE_NAME,
    DeltaUpdateEngine,
    sync_root_launcher,
)


def default_install_root() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return base / "LiveMeetingInterpreter" / "App"


def _create_windows_shortcut(
    lnk_path: Path,
    target_path: Path,
    *,
    arguments: str = "",
    working_dir: Path | None = None,
    description: str = "",
) -> bool:
    """Create a Windows .lnk shortcut using pure COM IShellLinkW (no PowerShell/VBS)."""
    if sys.platform != "win32":
        return False
    try:
        import comtypes
        from comtypes.client import CreateObject
        from comtypes.persist import IPersistFile
        from comtypes.shelllink import ShellLink
    except Exception:
        return _create_shortcut_raw_ctypes(
            lnk_path, target_path, arguments=arguments, working_dir=working_dir, description=description
        )

    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    comtypes.CoInitialize()
    try:
        shell = CreateObject(ShellLink)
        shell.SetPath(str(target_path))
        if arguments:
            shell.SetArguments(arguments)
        shell.SetWorkingDirectory(str(working_dir or target_path.parent))
        if description:
            shell.SetDescription(description)
        shell.SetIconLocation(str(target_path), 0)
        pf = shell.QueryInterface(IPersistFile)
        pf.Save(str(lnk_path), True)
        return lnk_path.is_file()
    finally:
        comtypes.CoUninitialize()


def _create_shortcut_raw_ctypes(
    lnk_path: Path,
    target_path: Path,
    *,
    arguments: str = "",
    working_dir: Path | None = None,
    description: str = "",
) -> bool:
    """Fallback pure-ctypes IShellLinkW + IPersistFile creator (zero external deps, zero VBS/PowerShell)."""
    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

        @classmethod
        def from_str(cls, s: str) -> "GUID":
            p = s.strip("{}").split("-")
            tail = bytes.fromhex(p[3] + p[4])
            return cls(int(p[0], 16), int(p[1], 16), int(p[2], 16), (ctypes.c_ubyte * 8)(*tail))

    CLSID_ShellLink = GUID.from_str("00021401-0000-0000-C000-000000000046")
    IID_IShellLinkW = GUID.from_str("000214F9-0000-0000-C000-000000000046")
    IID_IPersistFile = GUID.from_str("0000010B-0000-0000-C000-000000000046")

    def _vcall(ptr, slot, restype, *argtypes):
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[slot])

    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_int32
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
    ]
    ole32.CoCreateInstance.restype = ctypes.c_int32

    hr_init = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    need_uninit = hr_init >= 0
    sl = ctypes.c_void_p()
    pf = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(ctypes.byref(CLSID_ShellLink), None, 1, ctypes.byref(IID_IShellLinkW), ctypes.byref(sl))
        if hr < 0 or not sl.value:
            return False
        # IShellLinkW vtable: 7=SetDescription, 9=SetWorkingDirectory, 11=SetArguments, 17=SetIconLocation, 20=SetPath
        _vcall(sl, 20, ctypes.c_int32, wintypes.LPCWSTR)(sl, str(target_path))
        _vcall(sl, 9, ctypes.c_int32, wintypes.LPCWSTR)(sl, str(working_dir or target_path.parent))
        if arguments:
            _vcall(sl, 11, ctypes.c_int32, wintypes.LPCWSTR)(sl, arguments)
        if description:
            _vcall(sl, 7, ctypes.c_int32, wintypes.LPCWSTR)(sl, description)
        _vcall(sl, 17, ctypes.c_int32, wintypes.LPCWSTR, ctypes.c_int)(sl, str(target_path), 0)

        # QueryInterface -> IPersistFile (slot 0)
        qi = _vcall(sl, 0, ctypes.c_int32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
        if qi(sl, ctypes.byref(IID_IPersistFile), ctypes.byref(pf)) < 0 or not pf.value:
            return False
        lnk_path.parent.mkdir(parents=True, exist_ok=True)
        # IPersistFile::Save (slot 6)
        save_fn = _vcall(pf, 6, ctypes.c_int32, wintypes.LPCWSTR, wintypes.BOOL)
        return save_fn(pf, str(lnk_path), True) >= 0 and lnk_path.is_file()
    finally:
        if pf.value:
            _vcall(pf, 2, ctypes.c_uint32)(pf)
        if sl.value:
            _vcall(sl, 2, ctypes.c_uint32)(sl)
        if need_uninit:
            ole32.CoUninitialize()


def _resolve_desktop_and_start_menu() -> tuple[Path, Path]:
    home = Path.home()
    desktop = home / "Desktop"
    # Support OneDrive Desktop redirection if present
    onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveCommercial") or ""
    if onedrive and (Path(onedrive) / "Desktop").is_dir():
        desktop = Path(onedrive) / "Desktop"
    appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
    start_menu = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "AI Live Interpreter"
    return desktop, start_menu


def install_from_mpupdate(
    mpupdate_path: Path,
    install_root: Path,
    *,
    launcher_exe: Path | None = None,
    create_shortcuts: bool = True,
) -> dict:
    """Install/upgrade `install_root` cleanly from a verified `.mpupdate` archive without touching user DPAPI config."""
    install_root = install_root.resolve()
    install_root.mkdir(parents=True, exist_ok=True)
    engine = DeltaUpdateEngine(install_root)
    stage_dir, version, manifest, extracted = engine.stage_full_archive(mpupdate_path)
    final_dir = engine.activate_staged_update(stage_dir, version, manifest, skip_reverify=True)

    # Ensure root launcher executable is synced in place
    root_launcher = install_root / LAUNCHER_EXE_NAME
    if not root_launcher.is_file() and launcher_exe is not None and launcher_exe.is_file():
        shutil.copy2(launcher_exe, root_launcher)
    else:
        sync_root_launcher(install_root, final_dir)

    shortcuts_created: list[str] = []
    if create_shortcuts and sys.platform == "win32" and root_launcher.is_file():
        desktop, start_menu = _resolve_desktop_and_start_menu()
        pairs = [
            (desktop / "AI Live Interpreter.lnk", "", "AI Live Interpreter — Phụ đề họp & Giao tiếp sống"),
            (start_menu / "AI Live Interpreter.lnk", "", "AI Live Interpreter — Phụ đề họp & Giao tiếp sống"),
            (start_menu / "AI Live Interpreter (Mic sống).lnk", "--mic", "Mở thẳng chế độ Mic sống 2 chiều (JP <-> VI)"),
        ]
        for lnk, arg_str, desc in pairs:
            if _create_windows_shortcut(lnk, root_launcher, arguments=arg_str, working_dir=install_root, description=desc):
                shortcuts_created.append(str(lnk))

    # Run launcher --health-check to verify manifest SHA-256 post-install
    health_out = ""
    if root_launcher.is_file():
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
        proc = subprocess.run(
            [str(root_launcher), "--health-check"],
            cwd=str(install_root),
            capture_output=True,
            text=True,
            creationflags=creationflags,
            timeout=30,
        )
        health_out = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"Post-install health check failed (rc={proc.returncode}): {health_out}")

    return {
        "install_root": str(install_root),
        "version": version,
        "extracted_files": extracted,
        "launcher_exe": str(root_launcher),
        "health_check": health_out,
        "shortcuts": shortcuts_created,
    }


def build_portable_demo_zip(mpupdate_path: Path, out_zip: Path, *, launcher_exe: Path | None = None) -> Path:
    """Create a self-contained portable Demo ZIP that colleagues can extract and run immediately."""
    tmp_root = out_zip.parent / f".portable_stage_{os.getpid()}"
    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    try:
        info = install_from_mpupdate(mpupdate_path, tmp_root, launcher_exe=launcher_exe, create_shortcuts=False)
        readme_text = (
            f"AI Live Interpreter v{info['version']} — Bộ Demo chạy ngay (Windows 10/11)\n"
            "========================================================================\n\n"
            "1. Giải nén thư mục này vào máy tính (ví dụ D:\\Tools\\LiveInterpreter).\n"
            "2. Nhấp đúp `LiveInterpreter_Launcher.exe` để mở chương trình (không cần cài Python).\n"
            "3. Bộ demo đã tích hợp sẵn duy nhất NVIDIA NIM Demo Key (dùng thử miễn phí 6 model nhanh)\n"
            "   và hỗ trợ chế độ `Copilot Auto-Paste (0 API)` dùng trực tiếp Microsoft 365 Copilot.\n"
            "4. Bạn có thể bấm nút `⚙ API` trên ứng dụng để nhập khóa Groq (cho Mic sống / Loa)\n"
            "   hoặc khóa LLM cá nhân của riêng bạn (lưu mã hóa DPAPI tại %LOCALAPPDATA%\\LiveMeetingInterpreter).\n"
        )
        (tmp_root / "HUONG_DAN_CHAY.txt").write_text(readme_text, encoding="utf-8")

        out_zip.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = out_zip.with_suffix(".zip.tmp")
        tmp_zip.unlink(missing_ok=True)
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for p in sorted(tmp_root.rglob("*")):
                if p.is_file():
                    rel = p.relative_to(tmp_root).as_posix()
                    zf.write(p, arcname=f"AI_Live_Interpreter_v{info['version']}/{rel}")
        os.replace(tmp_zip, out_zip)
        return out_zip
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-install AI Live Interpreter on Windows (zero Admin)")
    parser.add_argument("--mpupdate", type=Path, default=None, help="Path to LiveInterpreter-<ver>.mpupdate (auto-detected from release_update/ if omitted)")
    parser.add_argument("--install-root", type=Path, default=default_install_root(), help="Target installation directory")
    parser.add_argument("--launcher-exe", type=Path, default=REPO_ROOT / "dist" / LAUNCHER_EXE_NAME)
    parser.add_argument("--no-shortcuts", action="store_true", help="Skip creating Desktop & Start Menu shortcuts")
    parser.add_argument("--export-portable-zip", type=Path, default=None, help="Also export a ready-to-share Portable Demo ZIP")
    args = parser.parse_args()

    mp = args.mpupdate
    if mp is None:
        cands = sorted((REPO_ROOT / "release_update").glob(f"{APP_NAME}-*.mpupdate"))
        if not cands:
            raise SystemExit("No .mpupdate archive found in release_update/. Run scripts/build_delta_release.py first.")
        mp = cands[-1]

    result = install_from_mpupdate(
        mp,
        args.install_root,
        launcher_exe=args.launcher_exe if args.launcher_exe.is_file() else None,
        create_shortcuts=not args.no_shortcuts,
    )
    if args.export_portable_zip is not None:
        zip_path = build_portable_demo_zip(
            mp,
            args.export_portable_zip,
            launcher_exe=args.launcher_exe if args.launcher_exe.is_file() else None,
        )
        result["portable_demo_zip"] = str(zip_path)
        result["portable_demo_zip_mb"] = round(zip_path.stat().st_size / (1024 * 1024), 2)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
