"""CAS Delta Release Packager & Atomic Publisher for LiveInterpreter.

Creates:
- LiveInterpreter-<ver>.mpupdate (full archive with manifest.json + package_meta.json + files/*)
- LiveInterpreter-<old>_to_<ver>.mpdelta (CAS delta archive containing ONLY added/modified files)
- latest.json (catalog with full_package + deltas map)
- SHA256SUMS.txt

Optionally publishes atomically to a LAN/SMB or local release directory (.tmp -> os.replace, latest.json LAST).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple
import zipfile

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.updater import (  # noqa: E402
    APP_NAME,
    LAUNCHER_EXE_NAME,
    atomic_write_json,
    build_directory_manifest,
    compute_file_sha256,
)

_SOURCE_EXCLUDE_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    "transcripts",
    "dist",
    "build",
    "release_update",
    "release_history",
    "apps",
    ".updates",
    ".venv",
    "venv",
}
_SOURCE_EXCLUDE_FILES = {".env", "glossary.json", "update_sources.local.json", "demo_defaults.json"}


def collect_source_tree(
    source_dir: Path,
    staging_copy: Path,
    *,
    launcher_exe: Optional[Path] = None,
    demo_nvidia_api_key: str = "",
) -> Path:
    """Copy a build/source tree cleanly into staging_copy, embed launcher, and optionally inject NVIDIA-only demo key."""
    if staging_copy.exists():
        shutil.rmtree(staging_copy)
    staging_copy.mkdir(parents=True, exist_ok=True)
    src_root = source_dir.resolve()
    # PyInstaller noarchive=True builds store compiled bytecode as individual .pyc CAS blobs under _internal/
    is_frozen_build = (src_root / f"{APP_NAME}.exe").is_file()

    for p in sorted(src_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src_root)
        if any(part in _SOURCE_EXCLUDE_DIRS for part in rel.parts):
            continue
        if rel.name in _SOURCE_EXCLUDE_FILES or rel.suffix == ".log":
            continue
        if not is_frozen_build and rel.suffix in (".pyc", ".pyo"):
            continue
        dst = staging_copy / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)

    # Optional local demo packaging: write ONLY nvidia_api_key (never Groq or paid Custom/Command Code keys)
    clean_nv = (demo_nvidia_api_key or "").strip()
    if clean_nv:
        demo_payload = {
            "nvidia_api_key": clean_nv,
            "note": "Demo-only NVIDIA NIM key bundled for internal evaluation. Replace with your own key in Settings.",
        }
        atomic_write_json(staging_copy / "demo_defaults.json", demo_payload)

    # Rule #11: Embed updated root launcher inside apps/<ver>/launcher/<Launcher>.exe BEFORE computing manifest.json
    if launcher_exe is not None and launcher_exe.is_file():
        dst_launcher = staging_copy / "launcher" / LAUNCHER_EXE_NAME
        dst_launcher.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(launcher_exe, dst_launcher)

    return staging_copy


def build_full_package(
    version: str,
    staged_dir: Path,
    manifest: Dict[str, Dict[str, Any]],
    out_dir: Path,
    notes: str = "",
) -> Tuple[Path, str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pkg_path = out_dir / f"{APP_NAME}-{version}.mpupdate"
    meta = {
        "name": APP_NAME,
        "version": version,
        "notes": notes,
        "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "file_count": len(manifest),
    }
    with zipfile.ZipFile(pkg_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("package_meta.json", json.dumps(meta, ensure_ascii=False, indent=2))
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for rel in sorted(manifest):
            zf.write(staged_dir / Path(rel), arcname=f"files/{rel}")
    sha = compute_file_sha256(pkg_path)
    return pkg_path, sha, pkg_path.stat().st_size


def build_delta_package(
    from_version: str,
    to_version: str,
    old_manifest: Dict[str, Dict[str, Any]],
    new_manifest: Dict[str, Dict[str, Any]],
    new_staged_dir: Path,
    out_dir: Path,
) -> Tuple[Path, str, int, int, int]:
    """Create CAS .mpdelta archive containing ONLY files added or whose SHA-256 changed."""
    added_or_modified: List[str] = []
    deleted: List[str] = []

    for rel, new_meta in sorted(new_manifest.items()):
        old_meta = old_manifest.get(rel)
        if old_meta is None or str(old_meta.get("sha256")).lower() != str(new_meta.get("sha256")).lower():
            added_or_modified.append(rel)

    for rel in sorted(old_manifest):
        if rel not in new_manifest:
            deleted.append(rel)

    unchanged_count = len(new_manifest) - len(added_or_modified)
    delta_manifest = {
        "name": APP_NAME,
        "from_version": from_version,
        "to_version": to_version,
        "added_or_modified": added_or_modified,
        "deleted": deleted,
        "unchanged_count": unchanged_count,
        "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    pkg_path = out_dir / f"{APP_NAME}-{from_version}_to_{to_version}.mpdelta"
    with zipfile.ZipFile(pkg_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("delta_manifest.json", json.dumps(delta_manifest, ensure_ascii=False, indent=2))
        zf.writestr("target_manifest.json", json.dumps(new_manifest, ensure_ascii=False, indent=2))
        for rel in added_or_modified:
            zf.write(new_staged_dir / Path(rel), arcname=f"files/{rel}")

    sha = compute_file_sha256(pkg_path)
    return pkg_path, sha, pkg_path.stat().st_size, len(added_or_modified), len(deleted)


def atomic_copy_verified(src: Path, dst: Path, expected_sha: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    actual_sha = compute_file_sha256(dst)
    if actual_sha != expected_sha.lower():
        raise RuntimeError(f"Post-publish SHA-256 mismatch for {dst.name}")


def build_release(
    *,
    source_dir: Path,
    version: str,
    notes: str,
    out_dir: Path,
    history_dir: Path,
    launcher_exe: Optional[Path] = None,
    publish_dir: Optional[Path] = None,
    demo_nvidia_api_key: str = "",
) -> Dict[str, Any]:
    out_dir = out_dir.resolve()
    history_dir = history_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    history_dir.mkdir(parents=True, exist_ok=True)

    staging_copy = out_dir / f".build_stage_{version}"
    try:
        collect_source_tree(
            source_dir,
            staging_copy,
            launcher_exe=launcher_exe,
            demo_nvidia_api_key=demo_nvidia_api_key,
        )
        manifest = build_directory_manifest(staging_copy)
        full_path, full_sha, full_size = build_full_package(version, staging_copy, manifest, out_dir, notes=notes)

        # Persist target manifest in history_dir for future delta builds
        atomic_write_json(history_dir / f"{version}.manifest.json", manifest)

        # Build .mpdelta against every prior manifest stored in history_dir
        deltas: Dict[str, Dict[str, Any]] = {}
        checksum_lines = [f"{full_sha}  {full_path.name}"]

        for mf in sorted(history_dir.glob("*.manifest.json")):
            old_ver = mf.name[: -len(".manifest.json")]
            if not old_ver or old_ver == version:
                continue
            old_manifest = json.loads(mf.read_text(encoding="utf-8"))
            d_path, d_sha, d_size, n_changed, n_deleted = build_delta_package(
                old_ver, version, old_manifest, manifest, staging_copy, out_dir
            )
            saving_pct = max(0.0, (1.0 - (d_size / max(1, full_size))) * 100.0)
            deltas[old_ver] = {
                "filename": d_path.name,
                "sha256": d_sha,
                "size": d_size,
                "changed_files": n_changed,
                "deleted_files": n_deleted,
                "savings_percent": round(saving_pct, 1),
            }
            checksum_lines.append(f"{d_sha}  {d_path.name}")

        catalog: Dict[str, Any] = {
            "name": APP_NAME,
            "version": version,
            "channel": "stable",
            "notes": notes,
            "published_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "full_package": {
                "filename": full_path.name,
                "sha256": full_sha,
                "size": full_size,
            },
            "deltas": deltas,
        }
        latest_path = out_dir / "latest.json"
        atomic_write_json(latest_path, catalog)
        sums_path = out_dir / "SHA256SUMS.txt"
        sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

        # Optional atomic publish to LAN/SMB or release directory (payloads FIRST, latest.json LAST)
        if publish_dir is not None:
            pub = publish_dir.resolve()
            pub.mkdir(parents=True, exist_ok=True)
            atomic_copy_verified(full_path, pub / full_path.name, full_sha)
            for d_info in deltas.values():
                df = out_dir / d_info["filename"]
                atomic_copy_verified(df, pub / df.name, d_info["sha256"])
            atomic_copy_verified(sums_path, pub / sums_path.name, compute_file_sha256(sums_path))
            atomic_copy_verified(latest_path, pub / latest_path.name, compute_file_sha256(latest_path))

        return catalog
    finally:
        shutil.rmtree(staging_copy, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build CAS Full (.mpupdate) + Delta (.mpdelta) release packages")
    parser.add_argument("--source-dir", type=Path, default=REPO_ROOT, help="Directory of unpacked build (e.g. dist/LiveInterpreter) or source tree")
    parser.add_argument("--version", type=str, default="", help="Release version (defaults to release.json)")
    parser.add_argument("--notes", type=str, default="", help="Release notes (defaults to release.json)")
    parser.add_argument("--out-dir", type=Path, default=REPO_ROOT / "release_update", help="Output directory for packages & latest.json")
    parser.add_argument("--history-dir", type=Path, default=REPO_ROOT / "release_history", help="Directory storing prior <ver>.manifest.json snapshots")
    parser.add_argument("--launcher-exe", type=Path, default=None, help="Optional root launcher .exe to bundle inside apps/<ver>/launcher/")
    parser.add_argument("--publish-dir", type=Path, default=None, help="Optional LAN/SMB/local folder for atomic release publish")
    parser.add_argument(
        "--demo-nvidia-key-from-local-config",
        action="store_true",
        help="Bundle ONLY nvidia_api_key from local user DPAPI config into package demo_defaults.json (never includes Groq/Custom paid keys)",
    )
    args = parser.parse_args()

    rel_meta = {}
    rel_file = REPO_ROOT / "release.json"
    if rel_file.is_file():
        rel_meta = json.loads(rel_file.read_text(encoding="utf-8"))

    version = args.version.strip() or str(rel_meta.get("version") or "").strip()
    if not version:
        raise SystemExit("Version is required (pass --version or set version in release.json)")
    notes = args.notes.strip() or str(rel_meta.get("notes") or "").strip()

    demo_nv_key = ""
    if args.demo_nvidia_key_from_local_config:
        from core.settings_store import load_settings

        demo_nv_key = load_settings().nvidia_api_key.strip()
        if not demo_nv_key:
            raise SystemExit("No local nvidia_api_key found in user config/env for --demo-nvidia-key-from-local-config.")

    catalog = build_release(
        source_dir=args.source_dir,
        version=version,
        notes=notes,
        out_dir=args.out_dir,
        history_dir=args.history_dir,
        launcher_exe=args.launcher_exe,
        publish_dir=args.publish_dir,
        demo_nvidia_api_key=demo_nv_key,
    )
    print(json.dumps(catalog, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
