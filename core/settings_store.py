"""Local user settings & DPAPI-protected API key storage (stored outside the Git repository)."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sys
from typing import Dict


def get_user_config_path() -> Path:
    """Store user API settings outside the repository (under %LOCALAPPDATA% on Windows)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "LiveMeetingInterpreter" / "config.json"


# ---- Windows DPAPI helper (protects stored API keys for current Windows user only) ----
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(plaintext: str) -> str:
    if not plaintext:
        return ""
    if sys.platform != "win32":
        return plaintext
    try:
        raw = plaintext.encode("utf-8")
        in_blob = _DATA_BLOB(len(raw), ctypes.create_string_buffer(raw, len(raw)))
        out_blob = _DATA_BLOB()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if not crypt32.CryptProtectData(
            ctypes.byref(in_blob), "LiveMeetingInterpreter", None, None, None, 0, ctypes.byref(out_blob)
        ):
            return plaintext
        try:
            enc = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return "dpapi:" + base64.b64encode(enc).decode("ascii")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return plaintext


def _dpapi_unprotect(stored: str) -> str:
    if not stored:
        return ""
    if not stored.startswith("dpapi:"):
        return stored
    if sys.platform != "win32":
        return ""
    try:
        enc = base64.b64decode(stored[6:])
        in_blob = _DATA_BLOB(len(enc), ctypes.create_string_buffer(enc, len(enc)))
        out_blob = _DATA_BLOB()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if not crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        ):
            return ""
        try:
            raw = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            return raw.decode("utf-8")
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        return ""


@dataclass
class AppSettings:
    groq_api_key: str = ""
    nvidia_api_key: str = ""
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    custom_label: str = "Custom LLM"
    custom_base_url: str = ""
    custom_api_key: str = ""
    custom_model: str = ""
    custom_reasoning_off: bool = True
    preferred_model: str = ""
    glossary_file: str = ""
    update_source_url: str = ""
    nvidia_key_is_demo: bool = False

    def has_any_llm_key(self) -> bool:
        return bool(
            self.groq_api_key.strip()
            or self.nvidia_api_key.strip()
            or (self.custom_api_key.strip() and self.custom_base_url.strip() and self.custom_model.strip())
        )


_SECRET_FIELDS = ("groq_api_key", "nvidia_api_key", "custom_api_key")
_DEMO_DEFAULTS_FILENAME = "demo_defaults.json"


def _candidate_demo_defaults_paths(demo_dir: Path | None = None) -> list[Path]:
    dirs: list[Path] = []
    if demo_dir is not None:
        dirs.extend([Path(demo_dir), Path(demo_dir) / "_internal"])
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        dirs.extend([exe_dir, exe_dir / "_internal"])
    else:
        repo_dir = Path(__file__).resolve().parent.parent
        dirs.append(repo_dir)
    out: list[Path] = []
    seen = set()
    for d in dirs:
        p = d / _DEMO_DEFAULTS_FILENAME
        k = str(p)
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def load_bundled_demo_nvidia_key(demo_dir: Path | None = None) -> str:
    """Optionally load ONLY a demo NVIDIA NIM key from a gitignored local bundle (`demo_defaults.json`).

    Strictly ignores any non-NVIDIA keys (Groq, Custom/paid keys) by design.
    """
    for path in _candidate_demo_defaults_paths(demo_dir):
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                key = str(raw.get("nvidia_api_key") or "").strip()
                if key:
                    return key
        except Exception:
            continue
    return ""


def load_settings(config_path: Path | None = None, *, demo_dir: Path | None = None) -> AppSettings:
    """Load settings from user DPAPI config -> env vars -> optional bundled NVIDIA-only demo fallback."""
    path = config_path or get_user_config_path()
    data: Dict[str, object] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}

    def _get_secret(field_name: str, *env_names: str) -> str:
        val = str(data.get(field_name) or "").strip()
        if val:
            unp = _dpapi_unprotect(val).strip()
            if unp:
                return unp
        for env_name in env_names:
            ev = os.environ.get(env_name, "").strip()
            if ev:
                return ev
        return ""

    nvidia_key = _get_secret("nvidia_api_key", "NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")
    nvidia_is_demo = False
    if not nvidia_key:
        demo_nv = load_bundled_demo_nvidia_key(demo_dir=demo_dir)
        if demo_nv:
            nvidia_key = demo_nv
            nvidia_is_demo = True

    return AppSettings(
        groq_api_key=_get_secret("groq_api_key", "GROQ_API_KEY"),
        nvidia_api_key=nvidia_key,
        nvidia_base_url=str(data.get("nvidia_base_url") or os.environ.get("NVIDIA_BASE_URL") or "https://integrate.api.nvidia.com/v1").strip(),
        custom_label=str(data.get("custom_label") or os.environ.get("CUSTOM_LLM_LABEL") or "Custom LLM").strip(),
        custom_base_url=str(data.get("custom_base_url") or os.environ.get("CUSTOM_BASE_URL") or os.environ.get("OPENAI_BASE_URL") or "").strip(),
        custom_api_key=_get_secret("custom_api_key", "CUSTOM_API_KEY", "OPENAI_API_KEY"),
        custom_model=str(data.get("custom_model") or os.environ.get("CUSTOM_MODEL") or os.environ.get("OPENAI_MODEL") or "").strip(),
        custom_reasoning_off=bool(data.get("custom_reasoning_off", True)),
        preferred_model=str(data.get("preferred_model") or "").strip(),
        glossary_file=str(data.get("glossary_file") or "").strip(),
        update_source_url=str(data.get("update_source_url") or os.environ.get("LIVE_INTERPRETER_UPDATE_SOURCE") or "").strip(),
        nvidia_key_is_demo=nvidia_is_demo,
    )


def save_settings(settings: AppSettings, config_path: Path | None = None) -> Path:
    """Persist settings outside the repo with DPAPI encryption on Windows (never persists demo fallback key)."""
    path = config_path or get_user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(settings)
    is_demo_nv = bool(payload.pop("nvidia_key_is_demo", False))
    if is_demo_nv:
        # Never copy a bundled demo key into the user's personal config.json
        payload["nvidia_api_key"] = ""
    for sf in _SECRET_FIELDS:
        val = str(payload.get(sf) or "").strip()
        payload[sf] = _dpapi_protect(val) if val else ""
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path
