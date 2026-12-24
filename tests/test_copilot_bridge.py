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

    # Fail-closed: if send_to_copilot_session fails, queued lines are preserved
    import core.copilot_bridge as cb

    monkeypatch.setattr(
        cb,
        "send_to_copilot_session",
        lambda *a, **kw: cb.CopilotSendResult(False, "Simulated failure", code="ERROR"),
    )
    disp.enqueue("17:10:00", "Micro trực tiếp", "Xin chào")
    ok2, _ = disp.flush_now(ignore_idle_guard=True)
    assert not ok2
    assert disp.pending_count() == 1
    assert any("Simulated failure" in s for s in statuses)


def test_dedicated_session_chat_pinning_and_draft_protection(monkeypatch) -> None:
    import core.copilot_bridge as cb

    calls = []

    def fake_send(payload, **kwargs):
        calls.append((payload, kwargs))
        if len(calls) == 1:
            return cb.CopilotSendResult(True, "Đã gửi sang Copilot App", chat_id="11111111-2222-3333-4444-555555555555", chat_title="Phiên dịch cuộc họp", code="OK")
        if len(calls) == 2:
            return cb.CopilotSendResult(False, "DRAFT_PROTECTED", chat_id="11111111-2222-3333-4444-555555555555", code="DRAFT_PROTECTED")
        return cb.CopilotSendResult(True, "Đã gửi sang Copilot App", chat_id="11111111-2222-3333-4444-555555555555", chat_title="Phiên dịch cuộc họp", code="OK")

    monkeypatch.setattr(cb, "send_to_copilot_session", fake_send)
    statuses = []
    disp = CopilotBatchDispatcher(on_status=statuses.append, interval_seconds=15)
    disp.enabled = True

    # Batch 1: no pinned chat yet -> initial prompt, pins returned UUID
    disp.enqueue("17:20:00", "Speaker A", "こんにちは")
    ok1, _ = disp.flush_now(ignore_idle_guard=True)
    assert ok1
    assert calls[0][1]["session_chat_id"] is None
    assert "Cuộc trò chuyện mới" in calls[0][0]
    assert disp.session_chat_id == "11111111-2222-3333-4444-555555555555"

    # Batch 2: draft protected -> keeps queued line and preserves session_chat_id
    disp.enqueue("17:20:20", "Speaker A", "次の議題です")
    ok2, code2 = disp.flush_now(ignore_idle_guard=True)
    assert not ok2 and code2 == "DRAFT_PROTECTED"
    assert disp.pending_count() == 1
    assert any("bản nháp" in s for s in statuses)

    # Batch 3 (retry): passes pinned session_chat_id and continuation prompt
    ok3, _ = disp.flush_now(ignore_idle_guard=True)
    assert ok3
    assert calls[2][1]["session_chat_id"] == "11111111-2222-3333-4444-555555555555"
    assert "Tiếp tục dịch" in calls[2][0]
    assert disp.pending_count() == 0

    # Reset detaches pinned chat for next meeting
    disp.reset_session_chat()
    assert disp.session_chat_id is None


def test_delayed_uuid_from_batch1_never_opens_second_new_chat(monkeypatch) -> None:
    """Regression test: when M365 Copilot takes >5s to title Batch #1's chat, Batch #2 must stay in Batch #1's chat."""
    import core.copilot_bridge as cb

    calls = []

    def fake_send(payload, **kwargs):
        calls.append((payload, kwargs))
        if len(calls) == 1:
            # Batch 1 succeeds BEFORE Copilot finishes adding the new UUID to Recent sidebar -> chat_id=None
            return cb.CopilotSendResult(
                True,
                "Đã gửi sang Copilot App",
                chat_id=None,
                chat_title="",
                code="OK",
                before_chat_ids=("old-chat-1", "old-chat-2"),
            )
        # Batch 2 lazily discovers and locks the UUID created by Batch 1
        return cb.CopilotSendResult(
            True,
            "Đã gửi sang Copilot App · [Dịch phụ đề]",
            chat_id="new-session-uuid",
            chat_title="Dịch phụ đề",
            code="OK",
        )

    monkeypatch.setattr(cb, "send_to_copilot_session", fake_send)
    disp = CopilotBatchDispatcher(on_status=lambda _s: None, interval_seconds=15)
    disp.enabled = True

    disp.enqueue("09:10:00", "Speaker A", "First line")
    ok1, _ = disp.flush_now(ignore_idle_guard=True)
    assert ok1
    assert calls[0][1]["session_started"] is False
    assert "Cuộc trò chuyện mới" in calls[0][0]
    assert disp.session_chat_id is None  # Still delayed!

    disp.enqueue("09:10:20", "Speaker A", "Second line")
    ok2, _ = disp.flush_now(ignore_idle_guard=True)
    assert ok2
    # Must pass session_started=True + before_session_chat_ids so send_to_copilot_session NEVER clicks New again!
    assert calls[1][1]["session_started"] is True
    assert calls[1][1]["before_session_chat_ids"] == {"old-chat-1", "old-chat-2"}
    assert "Tiếp tục dịch" in calls[1][0]
    assert disp.session_chat_id == "new-session-uuid"

    disp.enqueue("09:10:40", "Speaker A", "Third line")
    ok3, _ = disp.flush_now(ignore_idle_guard=True)
    assert ok3
    assert calls[2][1]["session_started"] is True
    assert calls[2][1]["session_chat_id"] == "new-session-uuid"


def test_discover_installed_copilot_aumids_returns_list() -> None:
    res = discover_installed_copilot_aumids()
    assert isinstance(res, list)
    for item in res:
        assert "!" in item
