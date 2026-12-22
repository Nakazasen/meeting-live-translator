"""End-to-end unit & integration tests for CAS Delta Auto-Update engine and launcher."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import zipfile

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.updater import (  # noqa: E402
    LAUNCHER_EXE_NAME,
    DeltaUpdateEngine,
    SafeArchiveExtractor,
    UpdateSource,
    acquire_update_lock,
    atomic_write_json,
    check_for_updates,
    compute_file_sha256,
    prune_old_versions,
    sync_root_launcher,
    verify_manifest_files,
)
from launcher import promote_pending_update, resolve_active_app_dir  # noqa: E402
from scripts.build_delta_release import build_release  # noqa: E402


def _make_fake_app_tree(target: Path, version: str, *, extra_files: dict[str, bytes] | None = None, drop_files: set[str] | None = None) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    # 15 unchanged heavy blobs (simulating PyInstaller DLLs/.pyc) + 2 code files
    for i in range(15):
        name = f"_internal/lib_{i:02d}.bin"
        if drop_files and name in drop_files:
            continue
        p = target / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes((f"STATIC_BINARY_PAYLOAD_{i}_" * 400).encode("ascii"))

    (target / "main.py").write_text(f"VERSION = '{version}'\n", encoding="utf-8")
    (target / "release.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    if extra_files:
        for rel, content in extra_files.items():
            ep = target / rel
            ep.parent.mkdir(parents=True, exist_ok=True)
            ep.write_bytes(content)
    return target


def test_delta_build_hardlink_staging_and_atomic_swap(tmp_path: Path) -> None:
    """Full E2E: build v1.0.0 -> install -> build v1.0.1 delta -> apply delta -> verify NTFS hardlink + untouched base."""
    src_v1 = _make_fake_app_tree(tmp_path / "src_1.0.0", "1.0.0", extra_files={"obsolete.txt": b"remove me"})
    src_v2 = _make_fake_app_tree(
        tmp_path / "src_1.0.1",
        "1.0.1",
        extra_files={"new_feature.py": b"print('hello delta')\n"},
        drop_files=set(),
    )

    out_dir = tmp_path / "release_out"
    hist_dir = tmp_path / "history"
    pub_dir = tmp_path / "lan_share"

    cat_v1 = build_release(source_dir=src_v1, version="1.0.0", notes="v1.0.0", out_dir=out_dir, history_dir=hist_dir, publish_dir=pub_dir)
    cat_v2 = build_release(source_dir=src_v2, version="1.0.1", notes="v1.0.1 patch", out_dir=out_dir, history_dir=hist_dir, publish_dir=pub_dir)

    assert "1.0.0" in cat_v2["deltas"]
    d_info = cat_v2["deltas"]["1.0.0"]
    assert d_info["size"] < cat_v2["full_package"]["size"]
    assert d_info["deleted_files"] == 1  # obsolete.txt deleted

    # Install v1.0.0 into simulated workstation install_root
    install_root = tmp_path / "install_root"
    engine = DeltaUpdateEngine(install_root)
    stage_v1, v1, mf_v1, _ = engine.stage_full_archive(pub_dir / cat_v1["full_package"]["filename"])
    engine.activate_staged_update(stage_v1, v1, mf_v1, skip_reverify=True)
    assert engine.current_version() == "1.0.0"

    # Discover and apply delta v1.0.0 -> v1.0.1 via LAN/path source
    src = UpdateSource("lan_test", "path", str(pub_dir / "latest.json"), str(pub_dir), 4.0)
    chk = check_for_updates("1.0.0", [src])
    assert chk.available and chk.latest_version == "1.0.1"
    assert chk.delta_package is not None

    res = engine.apply_update(chk)
    assert res.success, res.message
    assert res.used_mode == "delta"
    assert res.hardlinked_files >= 15
    assert engine.current_version() == "1.0.1"

    # Verify unchanged file shares inode (NTFS hardlink) while modified main.py did NOT overwrite v1.0.0!
    v1_bin = install_root / "apps" / "1.0.0" / "_internal" / "lib_00.bin"
    v2_bin = install_root / "apps" / "1.0.1" / "_internal" / "lib_00.bin"
    assert os.stat(v1_bin).st_ino == os.stat(v2_bin).st_ino

    v1_main = install_root / "apps" / "1.0.0" / "main.py"
    v2_main = install_root / "apps" / "1.0.1" / "main.py"
    assert os.stat(v1_main).st_ino != os.stat(v2_main).st_ino
    assert "1.0.0" in v1_main.read_text(encoding="utf-8")
    assert "1.0.1" in v2_main.read_text(encoding="utf-8")
    assert not (install_root / "apps" / "1.0.1" / "obsolete.txt").exists()
    assert (install_root / "apps" / "1.0.1" / "new_feature.py").is_file()

    # Verify previous.json recorded v1.0.0
    prev = json.loads((install_root / "previous.json").read_text(encoding="utf-8"))
    assert prev["version"] == "1.0.0"


def test_corrupted_delta_falls_back_to_full_package_fail_closed(tmp_path: Path) -> None:
    src_v1 = _make_fake_app_tree(tmp_path / "src1", "1.0.0")
    src_v2 = _make_fake_app_tree(tmp_path / "src2", "1.0.1")
    out_dir = tmp_path / "out"
    hist_dir = tmp_path / "hist"
    pub_dir = tmp_path / "pub"

    cat_v1 = build_release(source_dir=src_v1, version="1.0.0", notes="v1", out_dir=out_dir, history_dir=hist_dir, publish_dir=pub_dir)
    cat_v2 = build_release(source_dir=src_v2, version="1.0.1", notes="v2", out_dir=out_dir, history_dir=hist_dir, publish_dir=pub_dir)

    install_root = tmp_path / "install"
    engine = DeltaUpdateEngine(install_root)
    st1, v1, mf1, _ = engine.stage_full_archive(pub_dir / cat_v1["full_package"]["filename"])
    engine.activate_staged_update(st1, v1, mf1, skip_reverify=True)

    # Corrupt delta archive on server -> engine must detect SHA mismatch and fall back to full .mpupdate
    delta_file = pub_dir / cat_v2["deltas"]["1.0.0"]["filename"]
    delta_file.write_bytes(b"CORRUPTED_DELTA_BYTES")

    src = UpdateSource("lan_test", "path", str(pub_dir / "latest.json"), str(pub_dir), 4.0)
    chk = check_for_updates("1.0.0", [src])
    res = engine.apply_update(chk)
    assert res.success, res.message
    assert res.used_mode == "full_fallback"
    assert engine.current_version() == "1.0.1"


def test_zip_slip_blocked(tmp_path: Path) -> None:
    evil_zip = tmp_path / "evil.mpdelta"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("files/../../escape.txt", "pwned")
    with pytest.raises(ValueError, match="Unsafe"):
        SafeArchiveExtractor().validate_zip(evil_zip)


def test_single_instance_update_mutex_blocks_reentry(tmp_path: Path) -> None:
    lock1 = acquire_update_lock(tmp_path)
    assert lock1 is not None
    try:
        lock2 = acquire_update_lock(tmp_path)
        assert lock2 is None
    finally:
        lock1.release()
    lock3 = acquire_update_lock(tmp_path)
    assert lock3 is not None
    lock3.release()


def test_atomic_root_launcher_self_sync_and_pruning(tmp_path: Path) -> None:
    install_root = tmp_path / "app_root"
    install_root.mkdir()
    root_launcher = install_root / LAUNCHER_EXE_NAME
    root_launcher.write_bytes(b"OLD_LAUNCHER_V1")

    active_v = install_root / "apps" / "1.0.2"
    bundled = active_v / "launcher" / LAUNCHER_EXE_NAME
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"NEW_LAUNCHER_V2_UPGRADED")

    ok, msg = sync_root_launcher(install_root, active_v)
    assert ok, msg
    assert compute_file_sha256(root_launcher) == compute_file_sha256(bundled)

    # Deferred pruning keeps current + previous + 1 extra, deletes ancient versions
    for v in ("1.0.0", "1.0.1", "1.0.2", "1.0.3", "1.0.4"):
        (install_root / "apps" / v).mkdir(parents=True, exist_ok=True)
    atomic_write_json(install_root / "current.json", {"version": "1.0.4"})
    atomic_write_json(install_root / "previous.json", {"version": "1.0.3"})

    removed = prune_old_versions(install_root, keep_extra=1)
    assert "1.0.0" in removed and "1.0.1" in removed
    assert (install_root / "apps" / "1.0.4").is_dir()
    assert (install_root / "apps" / "1.0.3").is_dir()
    assert (install_root / "apps" / "1.0.2").is_dir()


def test_startup_pending_promotion_via_launcher(tmp_path: Path) -> None:
    src_v1 = _make_fake_app_tree(tmp_path / "s1", "1.0.0")
    src_v2 = _make_fake_app_tree(tmp_path / "s2", "1.0.1")
    out_dir = tmp_path / "out"
    hist_dir = tmp_path / "hist"
    cat1 = build_release(source_dir=src_v1, version="1.0.0", notes="v1", out_dir=out_dir, history_dir=hist_dir)
    cat2 = build_release(source_dir=src_v2, version="1.0.1", notes="v2", out_dir=out_dir, history_dir=hist_dir)

    install_root = tmp_path / "workstation"
    engine = DeltaUpdateEngine(install_root)
    st1, v1, mf1, _ = engine.stage_full_archive(out_dir / cat1["full_package"]["filename"])
    engine.activate_staged_update(st1, v1, mf1, skip_reverify=True)

    # Queue pending delta for next startup promotion
    atomic_write_json(
        install_root / ".updates" / "pending_update.json",
        {
            "kind": "delta",
            "from_version": "1.0.0",
            "to_version": "1.0.1",
            "archive_path": str(out_dir / cat2["deltas"]["1.0.0"]["filename"]),
        },
    )
    assert promote_pending_update(install_root) is True
    active = resolve_active_app_dir(install_root)
    assert active is not None and active.name == "1.0.1"
    mf = json.loads((active / "manifest.json").read_text(encoding="utf-8"))
    ok, _ = verify_manifest_files(active, mf)
    assert ok
