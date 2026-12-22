"""Unit tests for WASAPI Whisper Reader VAD threshold, auto-gain normalization, and hallucination filtering."""

from __future__ import annotations

from pathlib import Path
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.wasapi_whisper_reader import (  # noqa: E402
    _compute_mic_threshold,
    _is_whisper_hallucination,
    _normalize_speech_pcm,
    _should_keep_whisper_segment,
)


def test_compute_mic_threshold_sensitive_for_quiet_mic_and_capped() -> None:
    assert _compute_mic_threshold(0.0003) == 0.0075
    assert abs(_compute_mic_threshold(0.004) - 0.014) < 1e-6
    assert _compute_mic_threshold(0.05) == 0.045


def test_normalize_speech_pcm_boosts_quiet_voice_without_clipping() -> None:
    # Quiet sine wave with peak ~0.025 (typical soft/distant laptop mic voice)
    t = np.linspace(0, 0.5, 8000, endpoint=False)
    quiet = (np.sin(2 * np.pi * 440 * t) * 0.025 * 32767.0).astype(np.int16)
    boosted_bytes = _normalize_speech_pcm(quiet.tobytes())
    boosted = np.frombuffer(boosted_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    peak = float(np.max(np.abs(boosted)))
    # Gain capped at 8x -> ~0.20 peak, clearly audible without clipping
    assert 0.18 <= peak <= 0.22

    # Loud voice already >= 0.45 is left untouched
    loud = (np.sin(2 * np.pi * 440 * t) * 0.65 * 32767.0).astype(np.int16)
    assert _normalize_speech_pcm(loud.tobytes()) == loud.tobytes()

    # Pure silence is left untouched (never amplifies digital zero/floor hiss)
    silence = np.zeros(1600, dtype=np.int16)
    assert _normalize_speech_pcm(silence.tobytes()) == silence.tobytes()


def test_hallucination_and_segment_filters() -> None:
    for bad in ("Gracias.", "Merci.", "Thank you for watching.", "ご視聴ありがとうございました。", "M.O.P.", "[音楽]"):
        assert _is_whisper_hallucination(bad), f"Expected hallucination: {bad}"

    for good in ("Xin chào mọi người, mình thử mic nhé.", "はい、わかりました。", "Ok, let's check the schedule."):
        assert not _is_whisper_hallucination(good), f"False positive on real speech: {good}"

    assert not _should_keep_whisper_segment(0.80, -0.40, 1.2)
    assert not _should_keep_whisper_segment(0.60, -0.92, 1.3)
    assert not _should_keep_whisper_segment(0.10, -1.35, 1.2)
    assert not _should_keep_whisper_segment(0.10, -0.40, 2.6)
    # Soft real Vietnamese speech with moderate logprob must pass
    assert _should_keep_whisper_segment(0.42, -0.98, 1.35)
    assert _should_keep_whisper_segment(0.12, -0.45, 1.20)
