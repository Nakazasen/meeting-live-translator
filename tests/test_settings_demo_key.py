"""Unit tests for NVIDIA-only demo_defaults.json fallback and strict key isolation during packaging."""

from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.settings_store import AppSettings, load_settings, save_settings  # noqa: E402
from scripts.build_delta_release import collect_source_tree  # noqa: E402


def test_demo_defaults_loads_only_nvidia_key_and_never_paid_keys(tmp_path: Path, monkeypatch) -> None:
    for env_k in ("GROQ_API_KEY", "NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY", "CUSTOM_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_k, raising=False)

    demo_dir = tmp_path / "bundle"
    demo_dir.mkdir()
    # Even if someone maliciously put groq/custom keys into demo_defaults.json, loader MUST ignore them
    (demo_dir / "demo_defaults.json").write_text(
        json.dumps(
            {
                "nvidia_api_key": "DEMO_NVIDIA_TOKEN_01",
                "groq_api_key": "IGNORED_GROQ_TOKEN_01",
                "custom_api_key": "IGNORED_PAID_TOKEN_01",
            }
        ),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "user" / "config.json"
    loaded = load_settings(config_path=cfg_path, demo_dir=demo_dir)
    assert loaded.nvidia_api_key == "DEMO_NVIDIA_TOKEN_01"
    assert loaded.nvidia_key_is_demo is True
    assert loaded.groq_api_key == ""
    assert loaded.custom_api_key == ""

    # Saving settings must NOT copy the bundled demo key into user's personal config.json
    save_settings(loaded, config_path=cfg_path)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["nvidia_api_key"] == ""
    assert "nvidia_key_is_demo" not in raw


def test_user_personal_config_overrides_demo_key_and_preserves_all_keys(tmp_path: Path, monkeypatch) -> None:
    for env_k in ("GROQ_API_KEY", "NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY", "CUSTOM_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_k, raising=False)

    demo_dir = tmp_path / "bundle"
    demo_dir.mkdir()
    (demo_dir / "demo_defaults.json").write_text(json.dumps({"nvidia_api_key": "DEMO_NVIDIA_TOKEN_02"}), encoding="utf-8")

    cfg_path = tmp_path / "user" / "config.json"
    personal = AppSettings(
        groq_api_key="PERSONAL_GROQ_TOKEN",
        nvidia_api_key="PERSONAL_NVIDIA_TOKEN",
        custom_api_key="PERSONAL_PAID_TOKEN",
        custom_base_url="https://api.example.com/v1",
        custom_model="deepseek-v4.1-flash",
    )
    save_settings(personal, config_path=cfg_path)

    loaded = load_settings(config_path=cfg_path, demo_dir=demo_dir)
    assert loaded.nvidia_api_key == "PERSONAL_NVIDIA_TOKEN"
    assert loaded.nvidia_key_is_demo is False
    assert loaded.groq_api_key == "PERSONAL_GROQ_TOKEN"
    assert loaded.custom_api_key == "PERSONAL_PAID_TOKEN"


def test_collect_source_tree_preserves_frozen_pyc_and_injects_nvidia_only(tmp_path: Path) -> None:
    fake_dist = tmp_path / "dist_app"
    (fake_dist / "_internal" / "core").mkdir(parents=True)
    (fake_dist / "LiveInterpreter.exe").write_bytes(b"MZ-fake-exe")
    (fake_dist / "_internal" / "core" / "translator.pyc").write_bytes(b"pyc-bytes")

    stage = tmp_path / "stage"
    collect_source_tree(fake_dist, stage, demo_nvidia_api_key="DEMO_NVIDIA_TOKEN_03")

    assert (stage / "_internal" / "core" / "translator.pyc").is_file()
    demo_json = json.loads((stage / "demo_defaults.json").read_text(encoding="utf-8"))
    assert demo_json["nvidia_api_key"] == "DEMO_NVIDIA_TOKEN_03"
    assert "groq_api_key" not in demo_json
    assert "custom_api_key" not in demo_json
