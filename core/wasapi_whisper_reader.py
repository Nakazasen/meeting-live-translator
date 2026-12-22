"""Standalone audio reader using built-in WASAPI COM capture + Groq Whisper Turbo or local faster-whisper."""

from __future__ import annotations

import array
import io
import math
import queue
import re
import threading
import time
from typing import Callable, List, Optional
import wave

import httpx
import numpy as np

from core.teams_caption_reader import CaptionCommitEvent, _extract_caption_pairs, find_teams_captions_control
from core.wasapi_capture import SOURCE_MICROPHONE, SOURCE_SYSTEM_LOOPBACK, WasapiAudioBackend

_HALLUCINATION_EXACT = {
    "ご視聴ありがとうございました",
    "ご視聴ありがとうございました。",
    "ありがとうございました",
    "ありがとうございました。",
    "お疲れ様でした",
    "お疲れ様でした。",
    "チャンネル登録よろしくお願いします",
    "チャンネル登録よろしくお願いします。",
    "おやすみなさい",
    "おやすみなさい。",
    "ではまた",
    "ではまた。",
    "thank you",
    "thank you.",
    "thank you for watching",
    "thank you for watching.",
    "thanks for watching",
    "thanks for watching.",
    "you",
    "bye",
    "bye.",
    "goodbye",
    "goodbye.",
    "subtitles by the amara.org community",
    "cảm ơn các bạn đã theo dõi",
    "cảm ơn các bạn đã theo dõi.",
    "hãy đăng ký kênh",
    "hẹn gặp lại",
    "tạm biệt",
    "tạm biệt.",
    "gracias",
    "gracias.",
    "merci",
    "merci.",
    "danke",
    "danke.",
    "спасибо",
    "спасибо.",
    "감사합니다",
    "감사합니다.",
    "bueno, pues...",
    "i love you",
    "i love you.",
    "you.",
    "thanks for listening",
    "thanks for listening.",
    "thank you for listening",
    "thank you for listening.",
    "...",
    "…",
}

_HALLUCINATION_SUBSTRINGS = (
    "ご視聴ありがとう",
    "チャンネル登録",
    "thank you for watching",
    "thanks for watching",
    "subscribe",
    "amara.org",
    "mbc 뉴스",
    "theo dõi video",
    "đăng ký kênh",
    "subtitles by",
    "transcribed by",
    "translated by",
)

_ACRONYM_NOISE_RE = re.compile(r"^([A-Za-z]\.){1,5}[A-Za-z]?\.?$")
_BRACKET_ONLY_RE = re.compile(r"^[\[\(（【♪♫].{0,20}[\]\)）】♪♫]$")


def _compute_mic_threshold(noise_floor: float) -> float:
    """Adaptive RMS speech threshold sensitive to quiet laptop array mics without triggering on room hiss."""
    return max(0.0075, min(0.045, max(0.0, noise_floor) * 3.5))


def _normalize_speech_pcm(pcm_bytes: bytes, target_peak: float = 0.45, max_gain: float = 8.0) -> bytes:
    """Apply gentle peak normalization to quiet voice chunks so STT recognizes soft/distant speech reliably."""
    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 2:
        return pcm_bytes
    arr = np.frombuffer(pcm_bytes[:usable_len], dtype=np.int16).astype(np.float32) / 32768.0
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak < 0.002 or peak >= target_peak:
        return pcm_bytes[:usable_len]
    gain = min(max_gain, target_peak / peak)
    if gain <= 1.05:
        return pcm_bytes[:usable_len]
    boosted = np.clip(arr * gain * 32767.0, -32768.0, 32767.0).astype(np.int16)
    return boosted.tobytes()


def _should_keep_whisper_segment(no_speech_prob: float, avg_logprob: float, compression_ratio: float) -> bool:
    """Filter Whisper silence hallucinations while retaining soft Vietnamese/Japanese speech."""
    if no_speech_prob > 0.72:
        return False
    if no_speech_prob > 0.50 and avg_logprob < -0.85:
        return False
    if avg_logprob < -1.20 or compression_ratio > 2.35:
        return False
    return True


def _is_whisper_hallucination(text: str) -> bool:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) < 2:
        return True
    low = s.lower()
    if low in _HALLUCINATION_EXACT:
        return True
    for sub in _HALLUCINATION_SUBSTRINGS:
        if sub in low:
            return True
    if _ACRONYM_NOISE_RE.match(s) or _BRACKET_ONLY_RE.match(s):
        return True
    stripped = re.sub(r"[\s.,!?;:\-。、！？・…]+", "", s)
    if len(stripped) < 2:
        return True
    return False


class WasapiWhisperReader:
    """Self-contained WASAPI Loopback / Microphone reader with adaptive noise floor and anti-hallucination."""

    def __init__(
        self,
        on_commit: Callable[[CaptionCommitEvent], None],
        on_draft: Callable[[str, str], None],
        on_status: Callable[[str, str], None],
        *,
        groq_api_key: str = "",
        on_level: Optional[Callable[[float], None]] = None,
        audio_source: str = "loopback",  # "loopback" | "microphone"
        stt_backend: str = "groq",  # "groq" | "offline"
        whisper_model_name: str = "base",
        source_language: str = "auto",
        sample_rate: int = 16000,
    ) -> None:
        self.on_commit = on_commit
        self.on_draft = on_draft
        self.on_status = on_status
        self.on_level = on_level
        self.audio_source = audio_source
        self.stt_backend = stt_backend
        self.whisper_model_name = whisper_model_name
        self.source_language = source_language
        self.sample_rate = sample_rate
        self._groq_key = (groq_api_key or "").strip()

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pcm_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=1200)
        self._worker_thread: Optional[threading.Thread] = None
        self._speaker_thread: Optional[threading.Thread] = None
        self._backend: Optional[WasapiAudioBackend] = None
        self._local_model = None
        self._http = httpx.Client(timeout=14.0)
        self._uid_counter = 0
        self._latest_teams_speaker = "Loa hệ thống"
        self._latest_speaker_ts = 0.0
        self.meeting_title = ""

    def start(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._run, name="WasapiSttReader", daemon=True)
        self._worker_thread.start()
        if self.audio_source == "loopback":
            self._speaker_thread = threading.Thread(target=self._poll_active_speaker, name="SpeakerHint", daemon=True)
            self._speaker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._backend is not None:
            try:
                self._backend.stop_capture()
            except Exception:
                pass
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        if self.on_level:
            try:
                self.on_level(0.0)
            except Exception:
                pass
        try:
            self._http.close()
        except Exception:
            pass

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause_event.set()
            if self.on_level:
                self.on_level(0.0)
        else:
            self._pause_event.clear()

    def _poll_active_speaker(self) -> None:
        try:
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                cached_lc = None
                while not self._stop_event.is_set():
                    try:
                        if cached_lc is None or not cached_lc.Exists(0.15, 0):
                            _, cached_lc, title = find_teams_captions_control(auto)
                            if title:
                                self.meeting_title = title.split("|")[0].strip()
                        if cached_lc is not None:
                            pairs = _extract_caption_pairs(cached_lc)
                            if pairs:
                                self._latest_teams_speaker = pairs[-1][0]
                                self._latest_speaker_ts = time.monotonic()
                    except Exception:
                        cached_lc = None
                    time.sleep(1.2)
        except Exception:
            pass

    def _current_speaker_label(self) -> str:
        if self.audio_source == "microphone":
            return "Micro trực tiếp"
        if time.monotonic() - self._latest_speaker_ts <= 12.0 and self._latest_teams_speaker:
            return self._latest_teams_speaker
        return "Loa hệ thống"

    def _on_pcm(self, pcm_bytes: bytes) -> None:
        if self._stop_event.is_set() or self._pause_event.is_set() or not pcm_bytes:
            return
        try:
            self._pcm_queue.put_nowait(pcm_bytes)
        except queue.Full:
            pass

    @staticmethod
    def _rms_int16(pcm_bytes: bytes) -> float:
        if len(pcm_bytes) < 2:
            return 0.0
        samples = array.array("h")
        samples.frombytes(pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)])
        if not samples:
            return 0.0
        sq = sum(s * s for s in samples) / len(samples)
        return math.sqrt(sq) / 32768.0

    def _pcm_to_wav_bytes(self, pcm_bytes: bytes) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(pcm_bytes)
        return buf.getvalue()

    def _run(self) -> None:
        try:
            want_src = SOURCE_MICROPHONE if self.audio_source == "microphone" else SOURCE_SYSTEM_LOOPBACK
            src_title = "Micro trực tiếp" if self.audio_source == "microphone" else "Loa hệ thống"

            if self.stt_backend == "groq":
                if not self._groq_key:
                    self.on_status("error", "Cần nhập Groq API Key (bấm nút '⚙ API') để dùng Mic sống / Loa.")
                    return
                self.on_status("loading", f"Đang bật {src_title} → Groq Whisper-V3-Turbo...")
            else:
                self.on_status("loading", f"Đang nạp Whisper cục bộ ({self.whisper_model_name})...")
                from faster_whisper import WhisperModel

                self._local_model = WhisperModel(
                    self.whisper_model_name,
                    device="cpu",
                    compute_type="int8",
                )

            self._backend = WasapiAudioBackend(device_role="console")
            probed = self._backend.probe_sources()
            ep = probed.get(want_src)
            if not ep or not ep.available:
                self.on_status("error", f"Không mở được {src_title}: {getattr(ep, 'reason', 'unknown')}")
                return

            self._backend.start_capture(
                target_sample_rate=self.sample_rate,
                active_sources=[want_src],
                on_loopback_pcm=self._on_pcm if want_src == SOURCE_SYSTEM_LOOPBACK else (lambda _b: None),
                on_mic_pcm=self._on_pcm if want_src == SOURCE_MICROPHONE else (lambda _b: None),
                on_runtime_error=lambda src, err: self.on_status("error", f"Lỗi thu âm {src}: {err}"),
            )
        except Exception as exc:
            self.on_status("error", f"Không khởi động được chế độ thu âm: {exc}")
            return

        is_mic = self.audio_source == "microphone"

        noise_floor = 0.0015 if is_mic else 0.003
        if is_mic:
            self.on_status("loading", "Đang đo độ ồn nền phòng (0.8 giây)...")
            cal_samples: List[float] = []
            cal_end = time.monotonic() + 0.8
            while not self._stop_event.is_set() and time.monotonic() < cal_end:
                try:
                    pcm = self._pcm_queue.get(timeout=0.1)
                    cal_samples.append(self._rms_int16(pcm))
                except queue.Empty:
                    pass
            if cal_samples:
                cal_samples.sort()
                # Use P25 (quiet gaps) capped at 0.015 so talking immediately at startup never poisons noise_floor
                p25 = cal_samples[int(len(cal_samples) * 0.25)]
                noise_floor = min(0.015, p25)

        rms_threshold = _compute_mic_threshold(noise_floor) if is_mic else 0.008
        min_speech_sec = 0.55 if is_mic else 1.5
        silence_break_sec = 0.70 if is_mic else 0.80
        max_chunk_sec = 7.5 if is_mic else 6.5
        min_voiced_sec = 0.14 if is_mic else 0.18

        tag = "Groq Whisper-V3-Turbo" if self.stt_backend == "groq" else f"Whisper {self.whisper_model_name} (cục bộ)"
        if is_mic:
            self.on_status("connected", f"Mic sống · {tag}")
            self.on_draft("Micro trực tiếp", "Im lặng — sẵn sàng nghe bạn nói tiếng Việt hoặc tiếng Nhật...")
        else:
            self.on_status("connected", f"Loa hệ thống · {tag}")
            self.on_draft("Loa hệ thống", "Đang chờ âm thanh từ loa máy tính...")

        buf = bytearray()
        pre_roll = bytearray()
        pre_roll_max = int(self.sample_rate * 2 * 0.30)
        speech_active = False
        voiced_bytes = 0
        peak_rms = 0.0
        last_speech_ts = time.monotonic()
        chunk_start_ts = time.monotonic()
        last_level_emit = 0.0
        bytes_per_sec = self.sample_rate * 2

        while not self._stop_event.is_set():
            try:
                pcm = self._pcm_queue.get(timeout=0.15)
            except queue.Empty:
                pcm = b""

            now = time.monotonic()
            if pcm:
                rms = self._rms_int16(pcm)
                if self.on_level and (now - last_level_emit >= 0.08):
                    last_level_emit = now
                    raw_rel = max(0.0, (rms - noise_floor * 1.1) / max(0.025, rms_threshold * 5.0))
                    self.on_level(min(1.0, math.sqrt(raw_rel)))

                if rms >= rms_threshold:
                    voiced_bytes += len(pcm)
                    if not speech_active:
                        speech_active = True
                        peak_rms = rms
                        chunk_start_ts = now
                        buf.extend(pre_roll)
                        pre_roll.clear()
                        sp = self._current_speaker_label()
                        self.on_draft(sp, "🎙️ Đang nghe bạn nói..." if is_mic else "🔊 Đang thu âm thanh...")
                    else:
                        peak_rms = max(peak_rms, rms)
                    last_speech_ts = now
                    buf.extend(pcm)
                elif speech_active:
                    buf.extend(pcm)
                else:
                    if is_mic and rms < rms_threshold * 0.85:
                        # Track downward quickly if room gets quieter, upward gently
                        alpha = 0.10 if rms < noise_floor else 0.015
                        noise_floor = noise_floor * (1.0 - alpha) + rms * alpha
                        rms_threshold = _compute_mic_threshold(noise_floor)
                    pre_roll.extend(pcm)
                    if len(pre_roll) > pre_roll_max:
                        del pre_roll[: len(pre_roll) - pre_roll_max]
            elif self.on_level and (now - last_level_emit >= 0.25):
                last_level_emit = now
                self.on_level(0.0)

            dur = len(buf) / bytes_per_sec
            silence_dur = now - last_speech_ts
            should_flush = speech_active and (
                (dur >= min_speech_sec and silence_dur >= silence_break_sec)
                or dur >= max_chunk_sec
                or (now - chunk_start_ts >= max_chunk_sec + 0.8 and dur >= 0.6)
            )

            if should_flush:
                raw_audio = bytes(buf)
                captured_peak = peak_rms
                captured_voiced_sec = voiced_bytes / bytes_per_sec
                buf.clear()
                speech_active = False
                peak_rms = 0.0
                voiced_bytes = 0
                if captured_voiced_sec >= min_voiced_sec and captured_peak >= rms_threshold * 1.15:
                    speaker = self._current_speaker_label()
                    self.on_draft(speaker, "⏳ Đang nhận dạng giọng nói...")
                    self._transcribe_buffer(raw_audio, speaker)
                else:
                    self.on_draft(
                        self._current_speaker_label(),
                        "Im lặng — sẵn sàng nghe bạn nói..." if is_mic else "Đang chờ âm thanh từ loa...",
                    )

        try:
            self._backend.stop_capture()
        except Exception:
            pass

    def _transcribe_buffer(self, pcm_bytes: bytes, speaker: str) -> None:
        if len(pcm_bytes) < int(self.sample_rate * 0.6):
            return
        norm_pcm = _normalize_speech_pcm(pcm_bytes)
        text = ""
        try:
            if self.stt_backend == "groq":
                wav_data = self._pcm_to_wav_bytes(norm_pcm)
                form = {
                    "model": "whisper-large-v3-turbo",
                    "response_format": "verbose_json",
                    "temperature": "0",
                }
                if self.source_language != "auto":
                    form["language"] = self.source_language
                r = self._http.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {self._groq_key}"},
                    files={"file": ("chunk.wav", wav_data, "audio/wav")},
                    data=form,
                )
                if r.status_code != 200:
                    self.on_status("error", f"Groq STT HTTP {r.status_code}: {r.text[:90]}")
                    return
                payload = r.json()
                segs = payload.get("segments") or []
                if segs:
                    kept = []
                    for seg in segs:
                        nsp = float(seg.get("no_speech_prob") or 0.0)
                        alp = float(seg.get("avg_logprob") or 0.0)
                        cr = float(seg.get("compression_ratio") or 1.0)
                        stxt = (seg.get("text") or "").strip()
                        if not _should_keep_whisper_segment(nsp, alp, cr):
                            continue
                        if stxt and not _is_whisper_hallucination(stxt):
                            kept.append(stxt)
                    text = " ".join(kept).strip()
                else:
                    cand = (payload.get("text") or "").strip()
                    text = "" if _is_whisper_hallucination(cand) else cand
            else:
                if not self._local_model:
                    return
                audio = np.frombuffer(norm_pcm, dtype=np.int16).astype(np.float32) / 32768.0
                segments, _ = self._local_model.transcribe(
                    audio,
                    language=self.source_language if self.source_language != "auto" else None,
                    beam_size=1,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 400, "threshold": 0.45},
                    no_speech_threshold=0.72,
                    log_prob_threshold=-1.20,
                    compression_ratio_threshold=2.35,
                    condition_on_previous_text=False,
                )
                kept = []
                for seg in segments:
                    nsp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
                    alp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
                    cr = float(getattr(seg, "compression_ratio", 1.0) or 1.0)
                    if not _should_keep_whisper_segment(nsp, alp, cr):
                        continue
                    stxt = (seg.text or "").strip()
                    if stxt and not _is_whisper_hallucination(stxt):
                        kept.append(stxt)
                text = " ".join(kept).strip()
        except Exception as exc:
            self.on_status("error", f"Lỗi nhận diện âm thanh: {exc}")
            return

        if not text or _is_whisper_hallucination(text):
            self.on_draft(speaker, "Im lặng — sẵn sàng nghe bạn nói..." if self.audio_source == "microphone" else "Đang chờ âm thanh...")
            return

        self._uid_counter += 1
        evt = CaptionCommitEvent(
            uid=f"au_{self._uid_counter:05d}",
            speaker=speaker,
            text=text,
            timestamp=time.strftime("%H:%M:%S"),
            is_update=False,
        )
        self.on_draft(speaker, text)
        self.on_commit(evt)
