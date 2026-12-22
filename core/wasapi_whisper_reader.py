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
)

_ACRONYM_NOISE_RE = re.compile(r"^([A-Za-z]\.){1,5}[A-Za-z]?\.?$")
_BRACKET_ONLY_RE = re.compile(r"^[\[\(（【♪♫].{0,20}[\]\)）】♪♫]$")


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
        self._pcm_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=450)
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

        noise_floor = 0.008
        if is_mic:
            self.on_status("loading", "Đang đo độ ồn nền phòng (1 giây)...")
            cal_samples: List[float] = []
            cal_end = time.monotonic() + 1.0
            while not self._stop_event.is_set() and time.monotonic() < cal_end:
                try:
                    pcm = self._pcm_queue.get(timeout=0.1)
                    cal_samples.append(self._rms_int16(pcm))
                except queue.Empty:
                    pass
            if cal_samples:
                cal_samples.sort()
                noise_floor = cal_samples[int(len(cal_samples) * 0.75)]

        rms_threshold = max(0.026, min(0.09, noise_floor * 2.8)) if is_mic else 0.012
        min_speech_sec = 0.9 if is_mic else 1.8
        silence_break_sec = 0.75 if is_mic else 0.80
        max_chunk_sec = 6.5

        tag = "Groq Whisper-V3-Turbo" if self.stt_backend == "groq" else f"Whisper {self.whisper_model_name} (cục bộ)"
        if is_mic:
            self.on_status("connected", f"Mic sống · {tag}")
            self.on_draft("Micro trực tiếp", "Im lặng — sẵn sàng nghe bạn nói tiếng Việt hoặc tiếng Nhật...")
        else:
            self.on_status("connected", f"Loa hệ thống · {tag}")
            self.on_draft("Loa hệ thống", "Đang chờ âm thanh từ loa máy tính...")

        buf = bytearray()
        pre_roll = bytearray()
        pre_roll_max = int(self.sample_rate * 2 * 0.25)
        speech_active = False
        voiced_frames = 0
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
                if self.on_level and (now - last_level_emit >= 0.10):
                    last_level_emit = now
                    rel = max(0.0, (rms - noise_floor * 1.2) / max(0.06, rms_threshold * 3.0))
                    self.on_level(min(1.0, rel))

                if rms >= rms_threshold:
                    voiced_frames += 1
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
                    if is_mic and rms < rms_threshold * 0.7:
                        noise_floor = noise_floor * 0.98 + rms * 0.02
                        rms_threshold = max(0.026, min(0.09, noise_floor * 2.8))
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
                or (now - chunk_start_ts >= max_chunk_sec + 0.8 and dur >= 0.9)
            )

            if should_flush:
                raw_audio = bytes(buf)
                captured_peak = peak_rms
                captured_voiced = voiced_frames
                buf.clear()
                speech_active = False
                peak_rms = 0.0
                voiced_frames = 0
                if captured_voiced >= 5 and captured_peak >= rms_threshold * 1.25:
                    speaker = self._current_speaker_label()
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
        text = ""
        try:
            if self.stt_backend == "groq":
                wav_data = self._pcm_to_wav_bytes(pcm_bytes)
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
                        if nsp > 0.55 or alp < -0.95 or cr > 2.2:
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
                audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                segments, _ = self._local_model.transcribe(
                    audio,
                    language=self.source_language if self.source_language != "auto" else None,
                    beam_size=1,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 400, "threshold": 0.6},
                    no_speech_threshold=0.55,
                    log_prob_threshold=-0.90,
                    compression_ratio_threshold=2.2,
                    condition_on_previous_text=False,
                )
                kept = []
                for seg in segments:
                    if getattr(seg, "no_speech_prob", 0.0) > 0.55:
                        continue
                    if getattr(seg, "avg_logprob", 0.0) < -0.90:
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
