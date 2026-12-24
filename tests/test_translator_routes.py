"""Unit tests for translator multi-provider route generation including Command Code DeepSeek V4.1 Ultrafast."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.settings_store import AppSettings  # noqa: E402
from core.translator import build_routes_from_settings  # noqa: E402


def test_commandcode_routes_include_deepseek_v41_ultrafast_and_fast_without_duplicates() -> None:
    cfg = AppSettings(
        custom_label="DeepSeek 4.1 Ultrafast (~0.8s)",
        custom_base_url="https://api.commandcode.ai/provider/v1",
        custom_api_key="DUMMY_TEST_TOKEN",
        custom_model="deepseek/deepseek-v4.1-flash-ultrafast",
        custom_reasoning_off=True,
    )
    routes = build_routes_from_settings(cfg)
    models = [r.model for r in routes]
    assert models == [
        "deepseek/deepseek-v4.1-flash-ultrafast",
        "deepseek/deepseek-v4.1-flash-fast",
        "deepseek/deepseek-v4.1-flash",
    ]
    assert all(r.extra_body == {"reasoning_effort": "off"} for r in routes)


def test_generic_custom_endpoint_supports_comma_separated_models_only() -> None:
    cfg = AppSettings(
        custom_label="My Primary",
        custom_base_url="https://api.example.com/v1",
        custom_api_key="DUMMY_TEST_TOKEN",
        custom_model="vendor/model-a, vendor/model-b",
        custom_reasoning_off=False,
    )
    routes = build_routes_from_settings(cfg)
    assert [(r.label, r.model) for r in routes] == [
        ("My Primary", "vendor/model-a"),
        ("model-b", "vendor/model-b"),
    ]
    assert all(r.extra_body == {} for r in routes)
