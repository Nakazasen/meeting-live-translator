"""API Key configuration dialog (stored securely via Windows DPAPI outside the Git repo)."""

from __future__ import annotations

import threading
from typing import Callable

import customtkinter as ctk

from core.settings_store import AppSettings, get_user_config_path, save_settings
from core.translator import LiveTranslatorEngine, build_routes_from_settings

BG_MAIN = "#0D1117"
BG_SURFACE = "#161B22"
BORDER_SUBTLE = "#21262D"
FG_BODY = "#E6EDF3"
FG_MUTED = "#8B949E"
ACCENT_GREEN = "#2EA043"
ACCENT_GREEN_HOVER = "#238636"


class ApiSettingsDialog(ctk.CTkToplevel):
    """Modal dialog for configuring Groq, NVIDIA NIM, and Custom OpenAI-Compatible API keys."""

    def __init__(
        self,
        parent,
        current_settings: AppSettings,
        on_saved: Callable[[AppSettings], None],
    ) -> None:
        super().__init__(parent)
        self.current_settings = current_settings
        self.on_saved = on_saved
        self._show_secrets = False

        self.title("Cài đặt API Key · AI Live Interpreter")
        self.geometry("560x560")
        self.minsize(520, 520)
        self.configure(fg_color=BG_MAIN)
        self.attributes("-topmost", True)
        self.transient(parent)
        self.grab_set()

        self._build_ui()

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        ctk.CTkLabel(
            header, text="⚙️ Cấu hình API Key (lưu mã hóa cục bộ ngoài Git)", font=("Segoe UI", 14, "bold"), text_color=FG_BODY
        ).pack(anchor="w")
        ctk.CTkLabel(
            header,
            text=f"Vị trí lưu: {get_user_config_path()}",
            font=("Consolas", 9.5),
            text_color=FG_MUTED,
        ).pack(anchor="w", pady=(2, 0))

        body = ctk.CTkScrollableFrame(self, fg_color=BG_MAIN, corner_radius=8)
        body.grid(row=1, column=0, sticky="nsew", padx=14, pady=4)
        body.grid_columnconfigure(0, weight=1)

        # ---- Section 1: Groq (STT Whisper-V3-Turbo + fast LLM) ----
        sec_groq = self._card(body, "1. Groq API Key (cho Mic sống / Loa Whisper Turbo & LLM siêu tốc)")
        self.groq_entry = self._secret_entry(sec_groq, "gsk_...", self.current_settings.groq_api_key)

        # ---- Section 2: NVIDIA NIM ----
        sec_nim = self._card(body, "2. NVIDIA NIM API Key (Ultra-550B, Super-120B, Qwen4-35B, Omni-30B, Laguna)")
        nim_placeholder = (
            "Đã có sẵn NVIDIA Demo Key (nhập key riêng nếu muốn thay thế)"
            if self.current_settings.nvidia_key_is_demo
            else "nvapi-..."
        )
        nim_initial = "" if self.current_settings.nvidia_key_is_demo else self.current_settings.nvidia_api_key
        self.nim_entry = self._secret_entry(sec_nim, nim_placeholder, nim_initial)

        # ---- Section 3: Custom OpenAI-Compatible ----
        sec_custom = self._card(body, "3. Custom OpenAI-Compatible (DeepSeek, Command Code, OpenRouter, OpenAI, Ollama)")
        row_a = ctk.CTkFrame(sec_custom, fg_color="transparent")
        row_a.pack(fill="x", padx=12, pady=(2, 6))
        row_a.grid_columnconfigure(0, weight=1)
        row_a.grid_columnconfigure(1, weight=2)

        self.custom_label_entry = ctk.CTkEntry(
            row_a, placeholder_text="Tên hiển thị (VD: DeepSeek 4.1 Flash)", height=32, font=("Segoe UI", 11)
        )
        self.custom_label_entry.insert(0, self.current_settings.custom_label)
        self.custom_label_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.custom_model_entry = ctk.CTkEntry(
            row_a, placeholder_text="Model ID (VD: deepseek/deepseek-v4.1-flash)", height=32, font=("Segoe UI", 11)
        )
        self.custom_model_entry.insert(0, self.current_settings.custom_model)
        self.custom_model_entry.grid(row=0, column=1, sticky="ew")

        self.custom_url_entry = ctk.CTkEntry(
            sec_custom,
            placeholder_text="Base URL (VD: https://api.commandcode.ai/provider/v1 hoặc https://api.openai.com/v1)",
            height=32,
            font=("Segoe UI", 11),
        )
        self.custom_url_entry.insert(0, self.current_settings.custom_base_url)
        self.custom_url_entry.pack(fill="x", padx=12, pady=(0, 6))

        self.custom_key_entry = self._secret_entry(sec_custom, "API Key (sk-... / cc-...)", self.current_settings.custom_api_key)

        self.reasoning_off_var = ctk.BooleanVar(value=self.current_settings.custom_reasoning_off)
        ctk.CTkCheckBox(
            sec_custom,
            text="Gửi reasoning_effort='off' (giảm độ trễ cho model có chế độ suy luận như DeepSeek 4.1 Flash)",
            variable=self.reasoning_off_var,
            font=("Segoe UI", 10.5),
            text_color=FG_MUTED,
        ).pack(anchor="w", padx=12, pady=(2, 10))

        # ---- Section 4: Delta Update Source (Optional LAN SMB / HTTP override) ----
        sec_upd = self._card(body, "4. Nguồn Delta Update (tùy chọn — mặc định dùng GitHub Releases)")
        self.update_src_entry = ctk.CTkEntry(
            sec_upd,
            placeholder_text="URL (https://.../latest.json) hoặc thư mục LAN (\\\\server\\share\\releases)",
            height=32,
            font=("Segoe UI", 11),
        )
        if self.current_settings.update_source_url:
            self.update_src_entry.insert(0, self.current_settings.update_source_url)
        self.update_src_entry.pack(fill="x", padx=12, pady=(0, 10))

        # ---- Test status output ----
        self.status_box = ctk.CTkLabel(
            self,
            text="Nhập ít nhất 1 API key (Groq, NVIDIA NIM hoặc Custom) rồi bấm Lưu & Áp dụng.",
            font=("Segoe UI", 10.5),
            text_color=FG_MUTED,
            anchor="w",
            justify="left",
            wraplength=520,
        )
        self.status_box.grid(row=2, column=0, sticky="ew", padx=18, pady=(6, 4))

        # ---- Footer buttons ----
        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=18, pady=(4, 14))

        self.toggle_btn = ctk.CTkButton(
            foot,
            text="👁 Hiện key",
            width=88,
            height=34,
            font=("Segoe UI", 11),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._toggle_show,
        )
        self.toggle_btn.pack(side="left", padx=(0, 6))

        self.test_btn = ctk.CTkButton(
            foot,
            text="🧪 Kiểm tra kết nối",
            width=128,
            height=34,
            font=("Segoe UI", 11),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._on_test,
        )
        self.test_btn.pack(side="left")

        ctk.CTkButton(
            foot,
            text="💾 Lưu & Áp dụng",
            width=142,
            height=34,
            font=("Segoe UI", 11.5, "bold"),
            fg_color=ACCENT_GREEN,
            hover_color=ACCENT_GREEN_HOVER,
            command=self._on_save,
        ).pack(side="right")

        ctk.CTkButton(
            foot,
            text="Đóng",
            width=72,
            height=34,
            font=("Segoe UI", 11),
            fg_color="transparent",
            hover_color="#21262D",
            text_color=FG_MUTED,
            command=self.destroy,
        ).pack(side="right", padx=(0, 6))

    def _card(self, parent, title: str) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(parent, fg_color=BG_SURFACE, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE)
        frame.pack(fill="x", pady=6)
        ctk.CTkLabel(frame, text=title, font=("Segoe UI", 11.5, "bold"), text_color=FG_BODY, anchor="w").pack(
            fill="x", padx=12, pady=(10, 6)
        )
        return frame

    def _secret_entry(self, parent, placeholder: str, initial: str) -> ctk.CTkEntry:
        entry = ctk.CTkEntry(parent, placeholder_text=placeholder, show="•", height=32, font=("Consolas", 11))
        if initial:
            entry.insert(0, initial)
        entry.pack(fill="x", padx=12, pady=(0, 10))
        return entry

    def _collect_settings(self) -> AppSettings:
        entered_nim = self.nim_entry.get().strip()
        use_demo_nim = (not entered_nim) and self.current_settings.nvidia_key_is_demo and bool(self.current_settings.nvidia_api_key)
        return AppSettings(
            groq_api_key=self.groq_entry.get().strip(),
            nvidia_api_key=self.current_settings.nvidia_api_key if use_demo_nim else entered_nim,
            nvidia_base_url=self.current_settings.nvidia_base_url,
            custom_label=self.custom_label_entry.get().strip() or "Custom LLM",
            custom_base_url=self.custom_url_entry.get().strip(),
            custom_api_key=self.custom_key_entry.get().strip(),
            custom_model=self.custom_model_entry.get().strip(),
            custom_reasoning_off=bool(self.reasoning_off_var.get()),
            preferred_model=self.current_settings.preferred_model,
            glossary_file=self.current_settings.glossary_file,
            update_source_url=self.update_src_entry.get().strip(),
            nvidia_key_is_demo=use_demo_nim,
        )

    def _toggle_show(self) -> None:
        self._show_secrets = not self._show_secrets
        ch = "" if self._show_secrets else "•"
        for e in (self.groq_entry, self.nim_entry, self.custom_key_entry):
            e.configure(show=ch)
        self.toggle_btn.configure(text="🙈 Ẩn key" if self._show_secrets else "👁 Hiện key")

    def _on_test(self) -> None:
        cand = self._collect_settings()
        routes = build_routes_from_settings(cand)
        if not routes:
            self.status_box.configure(text="⚠ Chưa nhập API key hợp lệ nào để kiểm tra.", text_color="#F85149")
            return
        self.test_btn.configure(state="disabled", text="⏳ Đang kiểm tra...")
        self.status_box.configure(text="Đang gọi thử các provider đã nhập...", text_color="#58A6FF")

        def _work() -> None:
            eng = LiveTranslatorEngine(settings=cand)
            lines = []
            # Test one route per unique provider name to keep it snappy
            seen_prov = set()
            for r in routes:
                if r.name in seen_prov:
                    continue
                seen_prov.add(r.name)
                ok, msg = eng.test_single_route(r)
                icon = "✅" if ok else "❌"
                lines.append(f"{icon} {r.label}: {msg}")
            eng.close()
            summary = "  |  ".join(lines)
            self.after(0, lambda: self._finish_test(summary))

        threading.Thread(target=_work, daemon=True).start()

    def _finish_test(self, summary: str) -> None:
        if not self.winfo_exists():
            return
        self.test_btn.configure(state="normal", text="🧪 Kiểm tra kết nối")
        color = "#3FB950" if "✅" in summary else "#F85149"
        self.status_box.configure(text=summary, text_color=color)

    def _on_save(self) -> None:
        new_cfg = self._collect_settings()
        save_settings(new_cfg)
        self.on_saved(new_cfg)
        self.destroy()
