"""Multi-provider live translator configured cleanly via user SettingsStore or standard env vars."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import re
import threading
import time
from typing import Deque, Dict, List, Optional, Tuple

import httpx

from core.glossary import build_system_prompt, build_vi_to_ja_prompt
from core.settings_store import AppSettings, load_settings

_JA_ZH_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
_VI_DIACRITIC_RE = re.compile(
    r"[ăâđêôơưĂÂĐÊÔƠƯáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ]"
)

_SHORT_VI_PASSTHROUGH = {
    "vâng", "vâng.", "vâng, vâng.", "đúng vậy", "đúng vậy.", "đúng rồi", "đúng rồi.",
    "tôi hiểu rồi", "tôi hiểu rồi.", "tôi không biết", "tôi không biết.", "tôi không hiểu",
    "vậy.", "ừ.", "có.", "không.", "ok", "ok.", "cảm ơn", "cảm ơn.",
}

_NOISE_PATTERNS = [
    re.compile(r"\bhey cortana\b", re.I),
    re.compile(r"\bnày cortana\b", re.I),
    re.compile(r"\bsalad baby\b", re.I),
    re.compile(r"\btick it\.\s*tick it\b", re.I),
    re.compile(r"\bgoogle langing\b", re.I),
    re.compile(r"^(uh,?\s*)?(i mean,?\s*){2,}\.?$", re.I),
    re.compile(r"^([A-Za-z]\.){1,5}[A-Za-z]?\.?$"),
    re.compile(r"^[\[\(（【].{1,8}[\]\)）】]$"),
    re.compile(r"^(bye\.?|goodbye\.?|thank you\.?|thanks\.?|you\.?|mbc\.?|ok\.?|oh\.?|ah\.?|um\.?|uh\.?)$", re.I),
]


@dataclass
class ProviderRoute:
    route_id: str
    label: str
    name: str
    model: str
    url: str
    api_key: str
    extra_body: Dict[str, object]
    cooldown_until: float = 0.0
    fail_count: int = 0


@dataclass
class TranslationResult:
    translated_text: str
    source_lang: str
    provider: str
    model: str
    latency_ms: int
    target_lang: str = "vi"
    is_noise: bool = False
    error: str = ""


def detect_language_tag(text: str) -> str:
    clean = (text or "").strip()
    if not clean:
        return "empty"
    if _JA_ZH_RE.search(clean):
        return "ja"
    if _VI_DIACRITIC_RE.search(clean):
        return "vi"
    return "en"


def is_obvious_asr_noise(text: str) -> bool:
    s = (text or "").strip()
    if not s or len(s) <= 1:
        return True
    for pat in _NOISE_PATTERNS:
        if pat.search(s):
            return True
    return False


def build_routes_from_settings(settings: AppSettings) -> List[ProviderRoute]:
    routes: List[ProviderRoute] = []

    # 1. Custom OpenAI-compatible provider (DeepSeek, Command Code, OpenRouter, OpenAI, Ollama, etc.)
    if settings.custom_api_key.strip() and settings.custom_base_url.strip() and settings.custom_model.strip():
        base = settings.custom_base_url.strip().rstrip("/")
        chat_url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        extra: Dict[str, object] = {"reasoning_effort": "off"} if settings.custom_reasoning_off else {}
        custom_key = settings.custom_api_key.strip()

        # Support comma-separated custom models plus automatic Command Code DeepSeek V4.1 fast/ultrafast tiers
        raw_models = [m.strip() for m in settings.custom_model.split(",") if m.strip()]
        seen_models = set()
        for idx, mid in enumerate(raw_models):
            if mid in seen_models:
                continue
            seen_models.add(mid)
            if idx == 0 and settings.custom_label.strip():
                lbl = settings.custom_label.strip()
            else:
                lbl = mid.split("/")[-1]
            routes.append(
                ProviderRoute(
                    route_id="custom_llm" if idx == 0 else f"custom_llm_{idx}",
                    label=lbl,
                    name="custom",
                    model=mid,
                    url=chat_url,
                    api_key=custom_key,
                    extra_body=extra,
                )
            )

        if "commandcode.ai" in base.lower():
            cc_deepseek_tiers = [
                ("cc_ds41_ultrafast", "DeepSeek 4.1 Ultrafast (~0.8s)", "deepseek/deepseek-v4.1-flash-ultrafast"),
                ("cc_ds41_fast", "DeepSeek 4.1 Fast (~0.65s)", "deepseek/deepseek-v4.1-flash-fast"),
                ("cc_ds41_flash", "DeepSeek 4.1 Flash (~1.5s)", "deepseek/deepseek-v4.1-flash"),
            ]
            for rid, lbl, mid in cc_deepseek_tiers:
                if mid in seen_models:
                    continue
                seen_models.add(mid)
                routes.append(
                    ProviderRoute(
                        route_id=rid,
                        label=lbl,
                        name="custom",
                        model=mid,
                        url=chat_url,
                        api_key=custom_key,
                        extra_body=extra,
                    )
                )

    # 2. NVIDIA NIM (all verified live fast chat models < 1s warm latency)
    if settings.nvidia_api_key.strip():
        nim_base = (settings.nvidia_base_url.strip() or "https://integrate.api.nvidia.com/v1").rstrip("/")
        nim_url = nim_base if nim_base.endswith("/chat/completions") else f"{nim_base}/chat/completions"
        nim_key = settings.nvidia_api_key.strip()
        nim_no_think = {"chat_template_kwargs": {"enable_thinking": False}}
        nim_catalog = [
            ("nim_ultra550", "NIM Ultra-550B (~0.7s)", "nvidia/nemotron-3-ultra-550b-a55b"),
            ("nim_super120", "NIM Super-120B (~0.6s)", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
            ("nim_qwen4", "NIM Qwen4-35B (~0.7s)", "qwen/qwen4-35b-a3b"),
            ("nim_omni30", "NIM Omni-30B (~0.6s)", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"),
            ("nim_lightning30", "NIM Lightning-30B (~0.7s)", "nvidia/nemotron-3.5-lightning-30b-a3b"),
            ("nim_laguna", "NIM Laguna-XS (~0.9s)", "poolside/laguna-xs-2.1"),
        ]
        for rid, lbl, mid in nim_catalog:
            routes.append(
                ProviderRoute(
                    route_id=rid,
                    label=lbl,
                    name="nvidia_nim",
                    model=mid,
                    url=nim_url,
                    api_key=nim_key,
                    extra_body=nim_no_think,
                )
            )

    # 3. Groq
    if settings.groq_api_key.strip():
        routes.append(
            ProviderRoute(
                route_id="groq_qwen38",
                label="Groq Qwen3.8-27B",
                name="groq",
                model="qwen/qwen3.8-27b",
                url="https://api.groq.com/openai/v1/chat/completions",
                api_key=settings.groq_api_key.strip(),
                extra_body={"reasoning_effort": "none"},
            )
        )
        routes.append(
            ProviderRoute(
                route_id="groq_gpt20b",
                label="Groq GPT-20B (~0.8s)",
                name="groq",
                model="openai/gpt-oss-20b",
                url="https://api.groq.com/openai/v1/chat/completions",
                api_key=settings.groq_api_key.strip(),
                extra_body={"reasoning_effort": "low"},
            )
        )

    return routes


class LiveTranslatorEngine:
    """Context-aware multi-provider translator with hot settings reload and automatic failover."""

    def __init__(
        self,
        settings: Optional[AppSettings] = None,
        meeting_title: str = "",
        domain_mode: str = "general",
    ) -> None:
        self.settings = settings or load_settings()
        self.meeting_title = meeting_title
        self.domain_mode = domain_mode
        self._lock = threading.Lock()
        self._history: Deque[Tuple[str, str, str]] = deque(maxlen=6)
        self._cache: Dict[str, TranslationResult] = {}
        self._client = httpx.Client(timeout=14.0)
        self._routes: List[ProviderRoute] = []
        self._preferred_route_id: str = ""
        self.active_route_label: str = "Chưa có API Key"
        self._system_prompt = ""
        self._vi_to_ja_prompt = ""
        self.reload_settings(self.settings)

    def _rebuild_prompts(self) -> None:
        gf = self.settings.glossary_file
        self._system_prompt = build_system_prompt(self.meeting_title, domain_mode=self.domain_mode, glossary_file=gf)
        self._vi_to_ja_prompt = build_vi_to_ja_prompt(self.meeting_title, domain_mode=self.domain_mode, glossary_file=gf)

    def reload_settings(self, settings: AppSettings) -> None:
        with self._lock:
            self.settings = settings
            self._routes = build_routes_from_settings(settings)
            self._cache.clear()
            self._rebuild_prompts()
            if not self._routes:
                self._preferred_route_id = ""
                self.active_route_label = "Chưa có API Key"
                return
            # Honor saved preferred_model if present, else pick NIM Qwen4 or first route
            chosen = ""
            if settings.preferred_model:
                for r in self._routes:
                    if r.label == settings.preferred_model or r.route_id == settings.preferred_model:
                        chosen = r.route_id
                        break
            if not chosen:
                for pref_id in ("custom_llm", "nim_ultra550", "nim_super120", "nim_qwen4"):
                    if any(r.route_id == pref_id for r in self._routes):
                        chosen = pref_id
                        break
            if not chosen:
                chosen = self._routes[0].route_id
            self._preferred_route_id = chosen
            self.active_route_label = self._get_preferred_label_unlocked()

    def has_routes(self) -> bool:
        with self._lock:
            return len(self._routes) > 0

    def get_model_labels(self) -> List[str]:
        with self._lock:
            return [r.label for r in self._routes]

    def _get_preferred_label_unlocked(self) -> str:
        for r in self._routes:
            if r.route_id == self._preferred_route_id:
                return r.label
        return self._routes[0].label if self._routes else "Chưa có API Key"

    def get_preferred_label(self) -> str:
        with self._lock:
            return self._get_preferred_label_unlocked()

    def set_preferred_by_label(self, label: str) -> str:
        with self._lock:
            for r in self._routes:
                if r.label == label:
                    self._preferred_route_id = r.route_id
                    r.cooldown_until = 0.0
                    r.fail_count = 0
                    self._cache.clear()
                    self.active_route_label = r.label
                    return r.label
            return self._get_preferred_label_unlocked()

    def set_context_mode(self, domain_mode: str, meeting_title: str = "", *, clear_history: bool = True) -> None:
        with self._lock:
            self.domain_mode = domain_mode
            self.meeting_title = meeting_title
            self._rebuild_prompts()
            if clear_history:
                self._history.clear()
                self._cache.clear()

    def clear_context(self) -> None:
        with self._lock:
            self._history.clear()
            self._cache.clear()

    def update_meeting_title(self, title: str) -> None:
        if title and title != self.meeting_title:
            with self._lock:
                self.meeting_title = title
                self._rebuild_prompts()

    def _call_route(self, route: ProviderRoute, messages: List[Dict[str, str]], max_tokens: int = 240) -> str:
        payload: Dict[str, object] = {
            "model": route.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.1,
        }
        payload.update(route.extra_body)
        resp = self._client.post(
            route.url,
            headers={
                "Authorization": f"Bearer {route.api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=12.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:140]}")
        data = resp.json()
        msg = data["choices"][0]["message"]
        content = (msg.get("content") or "").strip()
        if not content:
            raise RuntimeError("Empty model response")
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
        content = content.strip('"').strip("'").strip()
        return content

    def _ordered_routes(self) -> List[ProviderRoute]:
        now = time.monotonic()
        with self._lock:
            pref = [r for r in self._routes if r.route_id == self._preferred_route_id]
            others = [r for r in self._routes if r.route_id != self._preferred_route_id]
        ordered = pref + others
        healthy = [r for r in ordered if r.cooldown_until <= now]
        cooling = [r for r in ordered if r.cooldown_until > now]
        return healthy + cooling

    def test_single_route(self, route: ProviderRoute) -> Tuple[bool, str]:
        t0 = time.perf_counter()
        try:
            out = self._call_route(
                route,
                [{"role": "user", "content": "Translate to Vietnamese (only translation): こんにちは"}],
                max_tokens=40,
            )
            dt = int((time.perf_counter() - t0) * 1000)
            return True, f"OK ({dt}ms): {out[:40]}"
        except Exception as exc:
            return False, str(exc)[:110]

    def translate(self, speaker: str, text: str, *, bidirectional_ja: bool = False) -> TranslationResult:
        clean = re.sub(r"\s+", " ", (text or "").strip())
        lang = detect_language_tag(clean)
        if not clean:
            return TranslationResult("", lang, "local", "none", 0, target_lang="vi", is_noise=True)

        if is_obvious_asr_noise(clean):
            return TranslationResult("[Nhiễu âm thanh]", lang, "filter", "noise-rule", 0, target_lang="vi", is_noise=True)

        target_lang = "ja" if (bidirectional_ja and lang == "vi") else "vi"

        if target_lang == "vi" and lang == "vi" and clean.lower() in _SHORT_VI_PASSTHROUGH:
            return TranslationResult(clean, "vi", "passthrough", "local", 0, target_lang="vi")

        routes = self._ordered_routes()
        if not routes:
            return TranslationResult(
                translated_text=clean,
                source_lang=lang,
                provider="unconfigured",
                model="none",
                latency_ms=0,
                target_lang=target_lang,
                error="Chưa cấu hình API Key — bấm nút '⚙ API' để nhập key.",
            )

        cache_key = hashlib.sha1(f"{lang}>{target_lang}|{clean}".encode("utf-8")).hexdigest()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached
            recent_ctx = list(self._history)
            sys_prompt = self._vi_to_ja_prompt if target_lang == "ja" else self._system_prompt

        ctx_block = ""
        if recent_ctx:
            lines = [f"- {sp}: {tr}" for sp, _, tr in recent_ctx[-5:] if tr and not tr.startswith("[Nhiễu")]
            if lines:
                ctx_block = "Ngữ cảnh các câu ngay trước đó:\n" + "\n".join(lines) + "\n\n"

        if target_lang == "ja":
            instruction = f"{ctx_block}Câu tiếng Việt cần dịch sang tiếng Nhật lịch sự:\n{clean}"
        elif lang == "vi":
            instruction = (
                f"{ctx_block}Người nói: {speaker or 'Unknown'}\n"
                f"Câu tiếng Việt từ phụ đề tự động (chỉnh nhẹ lỗi dịch máy nếu có, giữ nguyên ý):\n{clean}"
            )
        else:
            instruction = (
                f"{ctx_block}Người nói: {speaker or 'Unknown'}\n"
                f"Câu gốc ({lang.upper()}):\n{clean}"
            )

        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": instruction},
        ]

        last_err = ""
        for route in routes:
            t0 = time.perf_counter()
            try:
                out = self._call_route(route, messages, max_tokens=240)
                if target_lang == "vi" and _JA_ZH_RE.search(out) and not out.startswith("[Nhiễu"):
                    out = re.sub(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+", "", out)
                    out = re.sub(r"\s{2,}", " ", out).strip()
                dt_ms = int((time.perf_counter() - t0) * 1000)
                is_noise = "[nhiễu" in out.lower() or "[noise" in out.lower()
                res = TranslationResult(
                    translated_text=out,
                    source_lang=lang,
                    provider=route.name,
                    model=route.model,
                    latency_ms=dt_ms,
                    target_lang=target_lang,
                    is_noise=is_noise,
                )
                with self._lock:
                    route.fail_count = 0
                    route.cooldown_until = 0.0
                    self.active_route_label = route.label
                    if len(self._cache) > 500:
                        self._cache.clear()
                    self._cache[cache_key] = res
                    if not is_noise:
                        self._history.append((speaker or "Speaker", clean, out))
                return res
            except Exception as exc:
                last_err = f"{route.label}: {exc}"
                with self._lock:
                    route.fail_count += 1
                    if "HTTP 401" in str(exc) or "HTTP 402" in str(exc) or "HTTP 403" in str(exc):
                        route.cooldown_until = time.monotonic() + 600.0
                    elif route.fail_count >= 2:
                        route.cooldown_until = time.monotonic() + 45.0

        return TranslationResult(
            translated_text=clean,
            source_lang=lang,
            provider="fallback_raw",
            model="none",
            latency_ms=0,
            target_lang=target_lang,
            error=last_err[:150],
        )

    def summarize_recent(self, entries: List[Dict[str, str]]) -> str:
        if not entries:
            return "Chưa có đủ nội dung cuộc họp để tóm tắt."
        routes = self._ordered_routes()
        if not routes:
            return "Chưa cấu hình API Key. Hãy bấm nút '⚙ API' để nhập khóa trước khi tóm tắt."
        lines = []
        for e in entries[-45:]:
            vi = (e.get("vi") or "").strip()
            if not vi or vi.startswith("[Nhiễu"):
                continue
            lines.append(f"[{e.get('time', '')}] {e.get('speaker', 'Speaker')}: {vi}")
        if not lines:
            return "Chưa có câu hợp lệ để tóm tắt."

        prompt = (
            "Hãy tóm tắt thật súc tích bằng tiếng Việt (3–6 gạch đầu dòng) nội dung đoạn họp sau:\n"
            "- Chủ đề đang bàn\n- Các ý chính / giải thích của từng người\n- Điểm đã chốt / Câu hỏi còn mở\n"
            "Không bịa đặt, 100% tiếng Việt.\n\n"
            + "\n".join(lines)
        )
        messages = [
            {"role": "system", "content": "Bạn là thư ký cuộc họp trung thực, tóm tắt súc tích và rõ ràng."},
            {"role": "user", "content": prompt},
        ]
        for route in routes:
            try:
                return self._call_route(route, messages, max_tokens=550)
            except Exception:
                continue
        return "Không thể gọi AI tóm tắt lúc này."

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass
