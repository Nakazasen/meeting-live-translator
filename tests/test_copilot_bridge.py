"""Unit tests for Copilot Auto-Paste bridge (batch formatting, dedup, clipboard Unicode roundtrip)."""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.copilot_bridge import (  # noqa: E402
    CopilotBatchDispatcher,
    PendingCaptionLine,
    discover_installed_copilot_aumids,
    format_copilot_batch,
    get_clipboard_text,
    set_clipboard_text,
)


def test_format_copilot_batch_preserves_speaker_and_unicode() -> None:
    lines = [
        PendingCaptionLine("17:05:10", "Tanaka · 田中", "61台目からRev.Bに切り替えます。"),
        PendingCaptionLine("17:05:15", "Sato · 佐藤", "はい、承知しました。"),
    ]
    out = format_copilot_batch(lines)
    assert "[17:05:10] Tanaka · 田中: 61台目からRev.Bに切り替えます。" in out
    assert "[17:05:15] Sato · 佐藤: はい、承知しました。" in out
    assert "tiếng Việt" in out


def test_dispatcher_dedups_and_copies_to_clipboard() -> None:
    statuses = []
    disp = CopilotBatchDispatcher(on_status=statuses.append, interval_seconds=20)
    disp.enabled = True
    disp.enqueue("17:06:01", "Speaker A", "こんにちは")
    disp.enqueue("17:06:01", "Speaker A", "こんにちは")  # duplicate ignored
    disp.enqueue("17:06:04", "Speaker B", "お疲れ様です")
    assert disp.pending_count() == 2

    prev = get_clipboard_text()
    try:
        ok, msg = disp.copy_pending_to_clipboard()
        assert ok, msg
        assert disp.pending_count() == 0
        clip = get_clipboard_text() or ""
        assert "こんにちは" in clip and "お疲れ様です" in clip
    finally:
        if prev is not None:
            set_clipboard_text(prev)


def test_empty_flush_and_copy_always_emit_status(monkeypatch) -> None:
    statuses = []
    disp = CopilotBatchDispatcher(on_status=statuses.append, interval_seconds=15)
    ok_flush, msg_flush = disp.flush_now(ignore_idle_guard=True)
    assert not ok_flush
    assert statuses and statuses[-1] == msg_flush

    ok_copy, msg_copy = disp.copy_pending_to_clipboard()
    assert not ok_copy
    assert statuses[-1] == msg_copy

    # Fail-closed: if paste_and_send_to_copilot fails, queued lines are preserved
    import core.copilot_bridge as cb

    monkeypatch.setattr(cb, "paste_and_send_to_copilot", lambda *a, **kw: (False, "Simulated failure"))
    disp.enqueue("17:10:00", "Micro trực tiếp", "Xin chào")
    ok2, _ = disp.flush_now(ignore_idle_guard=True)
    assert not ok2
    assert disp.pending_count() == 1
    assert any("Simulated failure" in s for s in statuses)


def test_discover_installed_copilot_aumids_returns_list() -> None:
    res = discover_installed_copilot_aumids()
    assert isinstance(res, list)
    for item in res:
        assert "!" in item
