"""Central application state, ergonomic speaker formatting, and color tokens."""

from __future__ import annotations

from dataclasses import dataclass, field
import queue
import re
from typing import Dict, List


# Soft, low-glare ergonomic speaker accents (calibrated for dark #0D1117 background)
SPEAKER_PALETTE = [
    "#58A6FF",  # Soft sky blue
    "#3FB950",  # Calm emerald
    "#D29922",  # Warm amber
    "#BC8CFF",  # Soft lavender
    "#F778BA",  # Soft rose
    "#39C5CF",  # Muted cyan
    "#FFA657",  # Soft peach
    "#A5D6FF",  # Ice blue
]


def format_speaker_short(raw: str) -> str:
    """Shorten verbose Teams names like 'Tanaka，Taro(田中太郎)' to 'Tanaka · 田中太郎'."""
    s = (raw or "Speaker").strip()
    m = re.match(r"^([^,(（]+)[,，]\s*[^(（]+[(（]([^)）]+)[)）]$", s)
    if m:
        last_name = m.group(1).strip()
        jp_name = m.group(2).strip()
        return f"{last_name} · {jp_name}"
    m2 = re.match(r"^([^(（]+)[(（]([^)）]+)[)）]$", s)
    if m2:
        a = m2.group(1).strip()
        b = m2.group(2).strip()
        # Avoid duplicated Vietnamese name with/without diacritics
        if len(a) > 0 and len(b) > 0 and a[0].lower() == b[0].lower():
            return a
        return f"{a} · {b}"
    return s


@dataclass
class UtteranceRecord:
    uid: str
    time: str
    speaker: str
    source: str
    vi: str
    source_lang: str = "ja"
    target_lang: str = "vi"
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    is_noise: bool = False
    error: str = ""


@dataclass
class AppState:
    source_mode: str = "teams"  # "teams" | "groq_audio" | "live_mic" | "offline_audio"
    layout_mode: str = "side"  # "side" | "ribbon"
    compact_toolbar: bool = False
    is_paused: bool = False
    always_on_top: bool = True
    show_original: bool = False  # Ergonomic default: clean reading
    bidirectional_ja: bool = True  # Auto JP <-> VI in Live Mic mode
    hide_noise: bool = True
    opacity: float = 0.95
    font_size: int = 14
    meeting_title: str = "Cuộc họp trực tiếp"
    records: List[UtteranceRecord] = field(default_factory=list)
    records_by_uid: Dict[str, UtteranceRecord] = field(default_factory=dict)
    speaker_colors: Dict[str, str] = field(default_factory=dict)
    ui_queue: "queue.Queue[tuple]" = field(default_factory=queue.Queue)

    def color_for_speaker(self, speaker: str) -> str:
        sp = format_speaker_short(speaker)
        if sp not in self.speaker_colors:
            idx = len(self.speaker_colors) % len(SPEAKER_PALETTE)
            self.speaker_colors[sp] = SPEAKER_PALETTE[idx]
        return self.speaker_colors[sp]

    def upsert_record(self, rec: UtteranceRecord) -> bool:
        existing = self.records_by_uid.get(rec.uid)
        if existing is not None:
            existing.speaker = rec.speaker
            existing.source = rec.source
            existing.vi = rec.vi
            existing.source_lang = rec.source_lang
            existing.target_lang = rec.target_lang
            existing.provider = rec.provider
            existing.model = rec.model
            existing.latency_ms = rec.latency_ms
            existing.is_noise = rec.is_noise
            existing.error = rec.error
            return True
        self.records.append(rec)
        self.records_by_uid[rec.uid] = rec
        return False
