"""Production-grade CAS Delta Auto-Updater for Windows Desktop.

Implements:
- Safe archive extraction (Zip-Slip / path-traversal & zip-bomb guards).
- CAS Delta (.mpdelta) staging with NTFS hardlinking for unchanged files (os.link -> shutil.copy2 fallback)
  and strict unlink-before-extract so hardlinked base files are never overwritten in place.
- Single-pass SHA-256 verification before atomic swap (current.json / previous.json).
- Automatic fallback to full package (.mpupdate) on delta miss or integrity mismatch (Fail-Closed).
- Per-install-root single-instance Windows Named Mutex + in-process lock guard.
- Fail-closed atomic root launcher self-sync (NTFS rename-while-running: .new -> .old -> replace).
- Deferred asynchronous cleanup of obsolete version directories after restart.
- Multi-source discovery supporting GitHub Releases / HTTP(S) and LAN SMB / local folders (>= 4.0s probe timeout).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import ctypes
from dataclasses import dataclass, field
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import posixpath
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import zipfile

import httpx

logger = logging.getLogger("live_interpreter.updater")

APP_NAME = "LiveInterpreter"
LAUNCHER_EXE_NAME = f"{APP_NAME}_Launcher.exe"
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024  # 1 GiB safety ceiling
MAX_EXTRACTED_FILES = 20_000
CHUNK_BYTES = 65536
DEFAULT_SMB_TIMEOUT_SECONDS = 4.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 6.0

_IN_PROCESS_LOCK_GUARD = threading.Lock()
_IN_PROCESS_HELD_LOCKS: set[str] = set()


# ---- Version & Hash Utilities ----
def parse_semver(version: str) -> Tuple[int, ...]:
    raw = (version or "0.0.0").strip().lstrip("vV")
    core = raw.split("-", 1)[0].split("+", 1)[0]
    parts: List[int] = []
    for tok in core.split("."):
        try:
            parts.append(int(tok))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def is_newer_version(candidate: str, current: str) -> bool:
    return parse_semver(candidate) > parse_semver(current)


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def is_safe_relative_path(rel_path: str) -> bool:
    if not rel_path or "\x00" in rel_path:
        return False
    norm = rel_path.replace("\\", "/")
    if norm.startswith("/") or norm.startswith("~"):
        return False
    if len(norm) >= 2 and norm[1] == ":":
        return False
    cleaned = posixpath.normpath(norm)
    if cleaned in (".", "..") or cleaned.startswith("../") or "/../" in cleaned:
        return False
    return True


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def link_or_copy(src: Path, dst: Path) -> bool:
    """Hardlink an immutable file on same NTFS volume; fall back to shutil.copy2 across volumes.

    Returns True if hardlinked, False if copied.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
        return True
    except OSError:
        shutil.copy2(src, dst)
        return False


def build_directory_manifest(root_dir: Path, *, exclude_names: Tuple[str, ...] = ("manifest.json",)) -> Dict[str, Dict[str, Any]]:
    """Build deterministic {rel_posix_path: {sha256, size}} manifest for a versioned app tree."""
    manifest: Dict[str, Dict[str, Any]] = {}
    root = root_dir.resolve()
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel in exclude_names or rel.startswith(".staging/") or "__pycache__/" in rel:
            continue
        manifest[rel] = {
            "sha256": compute_file_sha256(p),
            "size": p.stat().st_size,
        }
    return manifest


def verify_manifest_files(version_dir: Path, manifest: Dict[str, Dict[str, Any]]) -> Tuple[bool, str]:
    """Verify every file declared in manifest exists, matches size and SHA-256 (single pass)."""
    root = version_dir.resolve()
    for rel, meta in manifest.items():
        if not is_safe_relative_path(rel):
            return False, f"Unsafe manifest path: {rel}"
        target = root / Path(rel)
        if not target.is_file():
            return False, f"Missing file: {rel}"
        expected_size = int(meta.get("size", -1))
        actual_size = target.stat().st_size
        if expected_size >= 0 and actual_size != expected_size:
            return False, f"Size mismatch for {rel}: expected {expected_size}, got {actual_size}"
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        actual_sha = compute_file_sha256(target)
        if actual_sha != expected_sha:
            return False, f"SHA-256 mismatch for {rel}"
    return True, f"Verified {len(manifest)} files"


# ---- Safe Archive Extractor ----
class SafeArchiveExtractor:
    """Zip extractor with strict Zip-Slip, symlink, size, and file-count protections."""

    def __init__(self, *, max_bytes: int = MAX_EXTRACTED_BYTES, max_files: int = MAX_EXTRACTED_FILES) -> None:
        self.max_bytes = max_bytes
        self.max_files = max_files

    def validate_zip(self, zip_path: Path) -> Tuple[int, int]:
        total_bytes = 0
        file_count = 0
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if not is_safe_relative_path(info.filename):
                    raise ValueError(f"Unsafe archive entry path: {info.filename}")
                # Block Unix symlink entries inside zip
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise ValueError(f"Symlink entry blocked in archive: {info.filename}")
                file_count += 1
                total_bytes += info.file_size
                if file_count > self.max_files:
                    raise ValueError(f"Archive exceeds max file count ({self.max_files})")
                if total_bytes > self.max_bytes:
                    raise ValueError(f"Archive exceeds max extracted size ({self.max_bytes} bytes)")
        return file_count, total_bytes

    def extract_files_prefix(
        self,
        zip_path: Path,
        dest_dir: Path,
        *,
        prefix: str = "files/",
        on_progress: Optional[Callable[[int, int], None]] = None,
    ) -> int:
        """Extract entries under `prefix` into `dest_dir`, strictly unlinking target before write."""
        self.validate_zip(zip_path)
        dest_root = dest_dir.resolve()
        extracted = 0
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = [i for i in zf.infolist() if not i.is_dir() and i.filename.startswith(prefix)]
            total = len(members)
            for idx, info in enumerate(members, 1):
                rel = info.filename[len(prefix) :]
                if not is_safe_relative_path(rel):
                    raise ValueError(f"Unsafe extracted relative path: {rel}")
                out_path = (dest_root / Path(rel)).resolve()
                if dest_root not in out_path.parents and out_path != dest_root:
                    raise ValueError(f"Path escape detected: {rel}")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                # CRITICAL RULE #2: Always unlink before opening for write so hardlinked base files are untouched
                out_path.unlink(missing_ok=True)
                with zf.open(info, "r") as src_fh, out_path.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh, CHUNK_BYTES)
                extracted += 1
                if on_progress:
                    on_progress(idx, total)
        return extracted


# ---- Single-Instance Per-Install-Root Update Mutex (Rule #9) ----
class UpdateInstanceLock:
    """Non-blocking per-install-root lock using Win32 Named Mutex + in-process guard."""

    def __init__(
        self,
        key: str,
        *,
        handle: Any = None,
        kernel32: Any = None,
        lock_file: Optional[Path] = None,
    ) -> None:
        self.key = key
        self._handle = handle
        self._kernel32 = kernel32
        self._lock_file = lock_file
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            if self._handle and self._kernel32 is not None:
                try:
                    self._kernel32.ReleaseMutex(self._handle)
                except Exception:
                    pass
                try:
                    self._kernel32.CloseHandle(self._handle)
                except Exception:
                    pass
            if self._lock_file is not None:
                try:
                    self._lock_file.unlink(missing_ok=True)
                except OSError:
                    pass
        finally:
            with _IN_PROCESS_LOCK_GUARD:
                _IN_PROCESS_HELD_LOCKS.discard(self.key)

    def __enter__(self) -> "UpdateInstanceLock":
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


def acquire_update_lock(install_root: Path) -> Optional[UpdateInstanceLock]:
    """Acquire non-blocking single-instance update mutex for `install_root`."""
    norm_root = str(Path(install_root).resolve()).lower()
    digest = hashlib.sha256(norm_root.encode("utf-8")).hexdigest()[:16]
    lock_key = f"Local\\{APP_NAME}_Update_{digest}"

    with _IN_PROCESS_LOCK_GUARD:
        if lock_key in _IN_PROCESS_HELD_LOCKS:
            return None
        _IN_PROCESS_HELD_LOCKS.add(lock_key)

    if sys.platform == "win32":
        from ctypes import wintypes

        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            kernel32.ReleaseMutex.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.CreateMutexW(None, False, lock_key)
            if not handle:
                return UpdateInstanceLock(lock_key)
            wait_res = kernel32.WaitForSingleObject(handle, 0)
            if wait_res in (0x00000000, 0x00000080):  # WAIT_OBJECT_0 / WAIT_ABANDONED
                return UpdateInstanceLock(lock_key, handle=handle, kernel32=kernel32)
            kernel32.CloseHandle(handle)
            with _IN_PROCESS_LOCK_GUARD:
                _IN_PROCESS_HELD_LOCKS.discard(lock_key)
            return None
        except Exception as exc:
            logger.debug("Win32 mutex fallback: %s", exc)
            return UpdateInstanceLock(lock_key)

    lock_file = Path(install_root).resolve() / ".updates" / f".lock_{digest}"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return UpdateInstanceLock(lock_key, lock_file=lock_file)
    except FileExistsError:
        with _IN_PROCESS_LOCK_GUARD:
            _IN_PROCESS_HELD_LOCKS.discard(lock_key)
        return None


# ---- Atomic Root Launcher Self-Sync (Rule #11) ----
def sync_root_launcher(install_root: Path, active_version_dir: Path) -> Tuple[bool, str]:
    """Fail-closed atomic self-sync of root Launcher executable via NTFS rename-while-running."""
    root = Path(install_root).resolve()
    root_exe = root / LAUNCHER_EXE_NAME
    bundled_exe = Path(active_version_dir).resolve() / "launcher" / LAUNCHER_EXE_NAME
    new_tmp = root / f"{LAUNCHER_EXE_NAME}.new"
    old_bak = root / f"{LAUNCHER_EXE_NAME}.old"

    # Best-effort cleanup of stale artifacts from prior boot
    for stale in (old_bak, new_tmp):
        if stale.exists():
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass

    if not bundled_exe.is_file():
        return False, "No bundled launcher executable in active version."

    bundled_sha = compute_file_sha256(bundled_exe)
    if root_exe.is_file() and compute_file_sha256(root_exe) == bundled_sha:
        return True, "Root launcher already up to date."

    try:
        shutil.copy2(bundled_exe, new_tmp)
        if compute_file_sha256(new_tmp) != bundled_sha:
            new_tmp.unlink(missing_ok=True)
            return False, "Staged launcher SHA-256 verification failed."

        renamed_old = False
        if root_exe.is_file():
            try:
                os.replace(root_exe, old_bak)
                renamed_old = True
            except OSError as exc:
                new_tmp.unlink(missing_ok=True)
                return False, f"Unable to stage running root launcher rename: {exc}"

        try:
            os.replace(new_tmp, root_exe)
        except OSError as exc:
            if renamed_old and old_bak.is_file() and not root_exe.is_file():
                try:
                    os.replace(old_bak, root_exe)
                except OSError:
                    pass
            new_tmp.unlink(missing_ok=True)
            return False, f"Atomic launcher replace failed (rolled back): {exc}"

        if compute_file_sha256(root_exe) != bundled_sha:
            if renamed_old and old_bak.is_file():
                try:
                    os.replace(old_bak, root_exe)
                except OSError:
                    pass
            return False, "Post-swap root launcher hash mismatch (rolled back)."

        # Try immediate cleanup of .old; if still locked by running process, next boot cleans it
        try:
            old_bak.unlink(missing_ok=True)
        except OSError:
            pass
        return True, f"Root launcher synced ({bundled_sha[:12]})."
    except Exception as exc:
        new_tmp.unlink(missing_ok=True)
        return False, f"Root launcher sync error: {exc}"


# ---- Deferred Async Old-Version Cleanup (Rule #4) ----
def prune_old_versions(install_root: Path, *, keep_extra: int = 1) -> List[str]:
    """Prune obsolete apps/<ver> trees while strictly preserving active (current) and previous versions."""
    root = Path(install_root).resolve()
    apps_dir = root / "apps"
    if not apps_dir.is_dir():
        return []

    protected: set[str] = set()
    for pointer in ("current.json", "previous.json"):
        pf = root / pointer
        if pf.is_file():
            try:
                ver = str(json.loads(pf.read_text(encoding="utf-8")).get("version") or "").strip()
                if ver:
                    protected.add(ver)
            except Exception:
                pass

    candidates = [d for d in apps_dir.iterdir() if d.is_dir() and d.name not in protected]
    candidates.sort(key=lambda d: parse_semver(d.name), reverse=True)
    to_remove = candidates[max(0, keep_extra) :]
    removed: List[str] = []
    for d in to_remove:
        try:
            shutil.rmtree(d, ignore_errors=False)
            removed.append(d.name)
        except OSError:
            pass
    return removed


def schedule_deferred_cleanup(install_root: Path, *, delay_seconds: float = 4.0) -> None:
    """Run old version pruning and root launcher post-boot sync asynchronously after startup."""
    def _worker() -> None:
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        try:
            cur_ptr = Path(install_root).resolve() / "current.json"
            if cur_ptr.is_file():
                cur_ver = str(json.loads(cur_ptr.read_text(encoding="utf-8")).get("version") or "").strip()
                if cur_ver:
                    sync_root_launcher(install_root, Path(install_root) / "apps" / cur_ver)
            prune_old_versions(install_root)
        except Exception as exc:
            logger.debug("Deferred cleanup skipped: %s", exc)

    threading.Thread(target=_worker, name="DeferredUpdateCleanup", daemon=True).start()


# ---- Update Discovery & Multi-Source Catalog ----
@dataclass
class UpdateSource:
    name: str
    kind: str  # "http" | "path"
    manifest_location: str
    base_location: str
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS


@dataclass
class PackageDescriptor:
    kind: str  # "delta" | "full"
    filename: str
    sha256: str
    size: int
    from_version: str = ""
    changed_files: int = 0
    deleted_files: int = 0


@dataclass
class UpdateCheckResult:
    available: bool
    current_version: str
    latest_version: str
    notes: str = ""
    source: Optional[UpdateSource] = None
    delta_package: Optional[PackageDescriptor] = None
    full_package: Optional[PackageDescriptor] = None
    error: str = ""

    @property
    def preferred_package(self) -> Optional[PackageDescriptor]:
        return self.delta_package or self.full_package


@dataclass
class UpdateApplyResult:
    success: bool
    from_version: str
    to_version: str
    used_mode: str  # "delta" | "full_fallback" | "full" | "none"
    hardlinked_files: int = 0
    extracted_files: int = 0
    message: str = ""


def read_local_release_version(project_or_install_root: Path) -> str:
    root = Path(project_or_install_root).resolve()
    cur_json = root / "current.json"
    if cur_json.is_file():
        try:
            v = str(json.loads(cur_json.read_text(encoding="utf-8")).get("version") or "").strip()
            if v:
                return v
        except Exception:
            pass
    rel_candidates = [root / "release.json"]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        rel_candidates.extend([exe_dir / "release.json", exe_dir / "_internal" / "release.json"])
    for rel_json in rel_candidates:
        if rel_json.is_file():
            try:
                v = str(json.loads(rel_json.read_text(encoding="utf-8")).get("version") or "").strip()
                if v:
                    return v
            except Exception:
                pass
    return "1.0.0"


def resolve_update_sources(project_root: Path, custom_source: str = "") -> List[UpdateSource]:
    sources: List[UpdateSource] = []

    def _add_location(name: str, loc: str) -> None:
        raw = (loc or "").strip()
        if not raw:
            return
        if raw.lower().startswith(("http://", "https://")):
            if raw.lower().endswith(".json"):
                manifest_url = raw
                base_url = raw.rsplit("/", 1)[0]
            else:
                base_url = raw.rstrip("/")
                manifest_url = f"{base_url}/latest.json"
            sources.append(UpdateSource(name, "http", manifest_url, base_url, DEFAULT_HTTP_TIMEOUT_SECONDS))
        else:
            p = Path(raw)
            if p.suffix.lower() == ".json":
                manifest_path = str(p)
                base_path = str(p.parent)
            else:
                base_path = str(p)
                manifest_path = str(p / "latest.json")
            sources.append(UpdateSource(name, "path", manifest_path, base_path, DEFAULT_SMB_TIMEOUT_SECONDS))

    # 1. User-configured source (SettingsStore / env var)
    if custom_source:
        _add_location("user_configured", custom_source)
    env_src = os.environ.get("LIVE_INTERPRETER_UPDATE_SOURCE", "").strip()
    if env_src:
        _add_location("env_source", env_src)

    # 2. Local override file (gitignored) and default sources file (also check frozen exe/_internal dirs)
    search_roots = [Path(project_root)]
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        for extra_dir in (exe_dir, exe_dir / "_internal"):
            if extra_dir not in search_roots:
                search_roots.append(extra_dir)

    seen_cfg_files = set()
    for fname in ("update_sources.local.json", "update_sources.default.json"):
        for base_dir in search_roots:
            cfg_file = base_dir / fname
            key_str = str(cfg_file.resolve()) if cfg_file.exists() else str(cfg_file)
            if key_str in seen_cfg_files or not cfg_file.is_file():
                continue
            seen_cfg_files.add(key_str)
            try:
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
                for item in data.get("sources") or []:
                    kind = str(item.get("type") or "http").lower()
                    if kind in ("smb", "lan", "path", "dir"):
                        manifest_loc = str(item.get("manifest_path") or item.get("path") or "").strip()
                        base_loc = str(item.get("base_path") or (str(Path(manifest_loc).parent) if manifest_loc else "")).strip()
                        timeout = max(DEFAULT_SMB_TIMEOUT_SECONDS, float(item.get("timeout_seconds") or DEFAULT_SMB_TIMEOUT_SECONDS))
                        if manifest_loc:
                            sources.append(UpdateSource(str(item.get("name") or fname), "path", manifest_loc, base_loc, timeout))
                    else:
                        manifest_loc = str(item.get("manifest_url") or "").strip()
                        base_loc = str(item.get("base_url") or (manifest_loc.rsplit("/", 1)[0] if "/" in manifest_loc else "")).strip()
                        timeout = max(2.5, float(item.get("timeout_seconds") or DEFAULT_HTTP_TIMEOUT_SECONDS))
                        if manifest_loc:
                            sources.append(UpdateSource(str(item.get("name") or fname), "http", manifest_loc, base_loc, timeout))
            except Exception as exc:
                logger.debug("Skipping invalid update source file %s: %s", cfg_file, exc)

    return sources


def _read_path_with_timeout(path_str: str, timeout_seconds: float) -> bytes:
    """Probe and read a local/UNC SMB file with a hard timeout (>= 4.0s per Rule #6)."""
    def _do_read() -> bytes:
        return Path(path_str).read_bytes()

    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(_do_read)
        try:
            return fut.result(timeout=max(DEFAULT_SMB_TIMEOUT_SECONDS, timeout_seconds))
        except FutureTimeoutError as exc:
            raise TimeoutError(f"SMB/path probe timed out after {timeout_seconds:.1f}s: {path_str}") from exc


def fetch_catalog(source: UpdateSource) -> Dict[str, Any]:
    if source.kind == "http":
        with httpx.Client(timeout=source.timeout_seconds, follow_redirects=True) as cli:
            r = cli.get(source.manifest_location)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} fetching {source.manifest_location}")
            return r.json()
    raw = _read_path_with_timeout(source.manifest_location, source.timeout_seconds)
    return json.loads(raw.decode("utf-8"))


def check_for_updates(
    current_version: str,
    sources: List[UpdateSource],
) -> UpdateCheckResult:
    if not sources:
        return UpdateCheckResult(False, current_version, current_version, error="Chưa cấu hình nguồn cập nhật.")

    last_err = ""
    for src in sources:
        try:
            catalog = fetch_catalog(src)
            latest_ver = str(catalog.get("version") or "").strip()
            if not latest_ver:
                raise ValueError("latest.json missing 'version'")
            notes = str(catalog.get("notes") or "").strip()

            full_raw = catalog.get("full_package") or {}
            full_pkg = None
            if isinstance(full_raw, dict) and full_raw.get("filename") and full_raw.get("sha256"):
                full_pkg = PackageDescriptor(
                    kind="full",
                    filename=str(full_raw["filename"]),
                    sha256=str(full_raw["sha256"]).lower(),
                    size=int(full_raw.get("size") or 0),
                )

            delta_pkg = None
            deltas = catalog.get("deltas") or {}
            if isinstance(deltas, dict) and current_version in deltas:
                d_raw = deltas[current_version]
                if isinstance(d_raw, dict) and d_raw.get("filename") and d_raw.get("sha256"):
                    delta_pkg = PackageDescriptor(
                        kind="delta",
                        filename=str(d_raw["filename"]),
                        sha256=str(d_raw["sha256"]).lower(),
                        size=int(d_raw.get("size") or 0),
                        from_version=current_version,
                        changed_files=int(d_raw.get("changed_files") or 0),
                        deleted_files=int(d_raw.get("deleted_files") or 0),
                    )

            return UpdateCheckResult(
                available=is_newer_version(latest_ver, current_version),
                current_version=current_version,
                latest_version=latest_ver,
                notes=notes,
                source=src,
                delta_package=delta_pkg,
                full_package=full_pkg,
            )
        except Exception as exc:
            last_err = f"{src.name}: {exc}"
            continue

    return UpdateCheckResult(False, current_version, current_version, error=last_err)


def download_package(
    source: UpdateSource,
    pkg: PackageDescriptor,
    dest_dir: Path,
    *,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Download or copy a release archive into dest_dir and strictly verify SHA-256."""
    if not is_safe_relative_path(pkg.filename) or "/" in pkg.filename or "\\" in pkg.filename:
        raise ValueError(f"Unsafe package filename: {pkg.filename}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / pkg.filename
    if final_path.is_file() and compute_file_sha256(final_path) == pkg.sha256.lower():
        if on_progress:
            sz = final_path.stat().st_size
            on_progress(sz, sz)
        return final_path

    tmp_path = dest_dir / f".{pkg.filename}.{os.getpid()}.part"
    tmp_path.unlink(missing_ok=True)

    try:
        if source.kind == "http":
            url = f"{source.base_location.rstrip('/')}/{pkg.filename}"
            with httpx.Client(timeout=30.0, follow_redirects=True) as cli:
                with cli.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code} downloading {pkg.filename}")
                    total = int(resp.headers.get("Content-Length") or pkg.size or 0)
                    done = 0
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(CHUNK_BYTES):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            if on_progress:
                                on_progress(done, total)
        else:
            src_file = Path(source.base_location) / pkg.filename
            if not src_file.is_file():
                raise FileNotFoundError(f"Package not found at {src_file}")
            total = src_file.stat().st_size
            done = 0
            with src_file.open("rb") as sf, tmp_path.open("wb") as df:
                while True:
                    chunk = sf.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    df.write(chunk)
                    done += len(chunk)
                    if on_progress:
                        on_progress(done, total)

        actual_sha = compute_file_sha256(tmp_path)
        if actual_sha != pkg.sha256.lower():
            raise ValueError(f"SHA-256 mismatch for {pkg.filename}: expected {pkg.sha256}, got {actual_sha}")
        os.replace(tmp_path, final_path)
        return final_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# ---- Core Delta & Full Staging Engine ----
class DeltaUpdateEngine:
    """Applies CAS .mpdelta (with NTFS hardlinks) or .mpupdate archives atomically under install_root."""

    def __init__(self, install_root: Path) -> None:
        self.install_root = Path(install_root).resolve()
        self.apps_dir = self.install_root / "apps"
        self.updates_dir = self.install_root / ".updates"
        self.staging_root = self.updates_dir / ".staging"
        self.downloads_dir = self.updates_dir / "downloads"
        self.extractor = SafeArchiveExtractor()

    def current_version(self) -> str:
        return read_local_release_version(self.install_root)

    def stage_delta_archive(
        self,
        delta_zip: Path,
        base_version_dir: Path,
        *,
        on_progress: Optional[Callable[[str, float], None]] = None,
    ) -> Tuple[Path, str, Dict[str, Dict[str, Any]], int, int]:
        """Stage a .mpdelta archive into .staging/<to_version> using NTFS hardlinks for unchanged files."""
        self.extractor.validate_zip(delta_zip)
        with zipfile.ZipFile(delta_zip, "r") as zf:
            delta_meta = json.loads(zf.read("delta_manifest.json").decode("utf-8"))
            target_manifest = json.loads(zf.read("target_manifest.json").decode("utf-8"))

        to_version = str(delta_meta.get("to_version") or "").strip()
        if not to_version or not is_safe_relative_path(to_version):
            raise ValueError("Invalid to_version in delta_manifest.json")

        added_or_modified = set(delta_meta.get("added_or_modified") or [])
        deleted = set(delta_meta.get("deleted") or [])

        stage_dir = self.staging_root / to_version
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)

        # 1. Hardlink (or copy across volumes) every unchanged file from base_version_dir
        hardlinked = 0
        unchanged_paths = [rel for rel in target_manifest if rel not in added_or_modified and rel not in deleted]
        total_unchanged = max(1, len(unchanged_paths))
        for idx, rel in enumerate(unchanged_paths, 1):
            if not is_safe_relative_path(rel):
                raise ValueError(f"Unsafe unchanged path: {rel}")
            src_file = base_version_dir / Path(rel)
            if not src_file.is_file():
                raise FileNotFoundError(f"Base file missing for delta hardlink: {rel}")
            if link_or_copy(src_file, stage_dir / Path(rel)):
                hardlinked += 1
            if on_progress and idx % 25 == 0:
                on_progress("Đang liên kết tệp không đổi (NTFS hardlink)...", 0.35 * (idx / total_unchanged))

        # 2. Extract only added/modified files (unlink-before-write guaranteed by SafeArchiveExtractor)
        extracted = self.extractor.extract_files_prefix(
            delta_zip,
            stage_dir,
            prefix="files/",
            on_progress=lambda i, t: on_progress(
                f"Đang giải nén gói delta ({i}/{t})...", 0.35 + 0.35 * (i / max(1, t))
            )
            if on_progress
            else None,
        )

        # 3. Write manifest.json into staged tree and verify integrity ONCE (Rule #3)
        atomic_write_json(stage_dir / "manifest.json", target_manifest)
        if on_progress:
            on_progress("Đang xác minh toàn vẹn SHA-256...", 0.80)
        ok, detail = verify_manifest_files(stage_dir, target_manifest)
        if not ok:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise ValueError(f"Delta staging integrity check failed: {detail}")

        return stage_dir, to_version, target_manifest, hardlinked, extracted

    def stage_full_archive(
        self,
        full_zip: Path,
        *,
        on_progress: Optional[Callable[[str, float], None]] = None,
    ) -> Tuple[Path, str, Dict[str, Dict[str, Any]], int]:
        """Stage a full .mpupdate archive into .staging/<version> and verify SHA-256 once."""
        self.extractor.validate_zip(full_zip)
        with zipfile.ZipFile(full_zip, "r") as zf:
            meta = json.loads(zf.read("package_meta.json").decode("utf-8"))
            target_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

        to_version = str(meta.get("version") or "").strip()
        if not to_version or not is_safe_relative_path(to_version):
            raise ValueError("Invalid version in package_meta.json")

        stage_dir = self.staging_root / to_version
        if stage_dir.exists():
            shutil.rmtree(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)

        extracted = self.extractor.extract_files_prefix(
            full_zip,
            stage_dir,
            prefix="files/",
            on_progress=lambda i, t: on_progress(
                f"Đang giải nén gói đầy đủ ({i}/{t})...", 0.65 * (i / max(1, t))
            )
            if on_progress
            else None,
        )
        atomic_write_json(stage_dir / "manifest.json", target_manifest)
        if on_progress:
            on_progress("Đang xác minh toàn vẹn SHA-256...", 0.85)
        ok, detail = verify_manifest_files(stage_dir, target_manifest)
        if not ok:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise ValueError(f"Full staging integrity check failed: {detail}")

        return stage_dir, to_version, target_manifest, extracted

    def activate_staged_update(
        self,
        stage_dir: Path,
        to_version: str,
        target_manifest: Dict[str, Dict[str, Any]],
        *,
        skip_reverify: bool = False,
    ) -> Path:
        """Atomically promote verified stage_dir into apps/<to_version> and flip current.json."""
        if not skip_reverify:
            ok, detail = verify_manifest_files(stage_dir, target_manifest)
            if not ok:
                raise ValueError(f"Standalone activation verify failed: {detail}")

        self.apps_dir.mkdir(parents=True, exist_ok=True)
        final_dir = self.apps_dir / to_version
        if final_dir.exists():
            # Keep previous intact if same version is re-installed: replace via temp backup
            backup_same = self.apps_dir / f".{to_version}.replacing.{os.getpid()}"
            if backup_same.exists():
                shutil.rmtree(backup_same, ignore_errors=True)
            os.replace(final_dir, backup_same)
            try:
                os.replace(stage_dir, final_dir)
            except Exception:
                os.replace(backup_same, final_dir)
                raise
            shutil.rmtree(backup_same, ignore_errors=True)
        else:
            os.replace(stage_dir, final_dir)

        manifest_sha = compute_file_sha256(final_dir / "manifest.json")
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Save previous pointer before flipping current.json
        cur_file = self.install_root / "current.json"
        if cur_file.is_file():
            try:
                prev_data = json.loads(cur_file.read_text(encoding="utf-8"))
                if prev_data.get("version") and prev_data.get("version") != to_version:
                    atomic_write_json(self.install_root / "previous.json", prev_data)
            except Exception:
                pass

        atomic_write_json(
            cur_file,
            {
                "name": APP_NAME,
                "version": to_version,
                "app_dir": f"apps/{to_version}",
                "manifest_sha256": manifest_sha,
                "activated_at": now_iso,
            },
        )
        sync_root_launcher(self.install_root, final_dir)
        return final_dir

    def apply_update(
        self,
        check: UpdateCheckResult,
        *,
        on_progress: Optional[Callable[[str, float], None]] = None,
    ) -> UpdateApplyResult:
        """Download and apply delta update with automatic Fail-Closed fallback to full package."""
        if not check.available or not check.source:
            return UpdateApplyResult(False, check.current_version, check.latest_version, "none", message="Không có bản cập nhật mới.")

        lock = acquire_update_lock(self.install_root)
        if lock is None:
            return UpdateApplyResult(
                False,
                check.current_version,
                check.latest_version,
                "none",
                message="Một tiến trình cập nhật khác đang chạy trên cùng thư mục cài đặt.",
            )

        try:
            base_dir = self.apps_dir / check.current_version
            # Try Delta first if delta descriptor exists AND base version directory is present
            if check.delta_package is not None and base_dir.is_dir():
                try:
                    if on_progress:
                        on_progress(f"Đang tải gói Delta ({check.delta_package.filename})...", 0.10)
                    delta_path = download_package(
                        check.source,
                        check.delta_package,
                        self.downloads_dir,
                        on_progress=lambda d, t: on_progress(
                            f"Đang tải gói Delta: {d // 1024} KB / {max(1, t // 1024)} KB",
                            0.05 + 0.25 * (d / max(1, t)),
                        )
                        if on_progress
                        else None,
                    )
                    stage_dir, to_ver, manifest, hardlinked, extracted = self.stage_delta_archive(
                        delta_path,
                        base_dir,
                        on_progress=lambda msg, frac: on_progress(msg, 0.30 + 0.60 * frac) if on_progress else None,
                    )
                    self.activate_staged_update(stage_dir, to_ver, manifest, skip_reverify=True)
                    if on_progress:
                        on_progress(f"Đã cập nhật Delta lên v{to_ver}!", 1.0)
                    return UpdateApplyResult(
                        success=True,
                        from_version=check.current_version,
                        to_version=to_ver,
                        used_mode="delta",
                        hardlinked_files=hardlinked,
                        extracted_files=extracted,
                        message=f"Cập nhật Delta thành công v{check.current_version} → v{to_ver} ({extracted} tệp đổi, {hardlinked} hardlink).",
                    )
                except Exception as delta_exc:
                    logger.warning("Delta update failed, falling back to full package: %s", delta_exc)
                    if check.full_package is None:
                        return UpdateApplyResult(
                            False,
                            check.current_version,
                            check.latest_version,
                            "none",
                            message=f"Gói Delta lỗi và không có gói đầy đủ dự phòng: {delta_exc}",
                        )

            # Full package path (first-time upgrade, missing base tree, or delta fallback)
            if check.full_package is None:
                return UpdateApplyResult(
                    False,
                    check.current_version,
                    check.latest_version,
                    "none",
                    message="Catalog không có gói cài đặt đầy đủ (.mpupdate).",
                )

            used_mode = "full_fallback" if check.delta_package is not None else "full"
            if on_progress:
                on_progress(f"Đang tải gói đầy đủ ({check.full_package.filename})...", 0.10)
            full_path = download_package(
                check.source,
                check.full_package,
                self.downloads_dir,
                on_progress=lambda d, t: on_progress(
                    f"Đang tải gói đầy đủ: {d // 1024} KB / {max(1, t // 1024)} KB",
                    0.05 + 0.30 * (d / max(1, t)),
                )
                if on_progress
                else None,
            )
            stage_dir, to_ver, manifest, extracted = self.stage_full_archive(
                full_path,
                on_progress=lambda msg, frac: on_progress(msg, 0.35 + 0.55 * frac) if on_progress else None,
            )
            self.activate_staged_update(stage_dir, to_ver, manifest, skip_reverify=True)
            if on_progress:
                on_progress(f"Đã cập nhật lên v{to_ver}!", 1.0)
            return UpdateApplyResult(
                success=True,
                from_version=check.current_version,
                to_version=to_ver,
                used_mode=used_mode,
                hardlinked_files=0,
                extracted_files=extracted,
                message=f"Cập nhật thành công lên v{to_ver} ({extracted} tệp).",
            )
        except Exception as exc:
            return UpdateApplyResult(
                False,
                check.current_version,
                check.latest_version,
                "none",
                message=f"Cập nhật thất bại (đã giữ nguyên bản cũ an toàn): {exc}",
            )
        finally:
            lock.release()


def wait_for_parent_pid(pid: int, timeout_seconds: float = 15.0) -> None:
    """Block until previous app PID exits cleanly during deterministic self-update handoff (Rule #5)."""
    if pid <= 0 or pid == os.getpid():
        return
    if sys.platform == "win32":
        from ctypes import wintypes

        SYNCHRONIZE = 0x00100000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return
        try:
            kernel32.WaitForSingleObject(handle, int(timeout_seconds * 1000))
        finally:
            kernel32.CloseHandle(handle)
        return

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
            time.sleep(0.15)
        except OSError:
            break


def spawn_relaunch_and_exit(install_root: Path, *, cleanup_callback: Optional[Callable[[], None]] = None) -> None:
    """Spawn updated launcher/app with --wait-for-pid and perform deterministic exit (Rule #5)."""
    root = Path(install_root).resolve()
    launcher_exe = root / LAUNCHER_EXE_NAME
    pyw = shutil.which("pythonw.exe") or sys.executable
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0

    if launcher_exe.is_file():
        cmd = [str(launcher_exe), "--wait-for-pid", str(os.getpid())]
    else:
        cmd = [pyw, str(root / "launcher.py"), "--wait-for-pid", str(os.getpid())]

    subprocess.Popen(cmd, cwd=str(root), creationflags=creationflags)

    if cleanup_callback is not None:
        try:
            cleanup_callback()
        except Exception:
            pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        os._exit(0)
