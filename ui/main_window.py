"""Ergonomic floating live meeting subtitle window (Side Panel + Bottom Cinema Ribbon + Zen Mode)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from typing import Optional

import customtkinter as ctk

from core.copilot_bridge import CopilotBatchDispatcher, PendingCaptionLine, discover_copilot_targets
from core.settings_store import AppSettings, load_settings, save_settings
from core.teams_caption_reader import CaptionCommitEvent, TeamsCaptionReader
from core.transcript_logger import TranscriptLogger
from core.translator import LiveTranslatorEngine
from core.updater import (
    UpdateCheckResult,
    check_for_updates,
    read_local_release_version,
    resolve_update_sources,
    schedule_deferred_cleanup,
)
from core.wasapi_whisper_reader import WasapiWhisperReader
from ui.app_state import AppState, UtteranceRecord, format_speaker_short
from ui.settings_dialog import ApiSettingsDialog
from ui.update_dialog import UpdateDialog


ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("green")

# Low-fatigue warm dark palette (calibrated for 1-2h continuous reading)
BG_MAIN = "#0D1117"
BG_SURFACE = "#161B22"
BG_DRAFT = "#131922"
BORDER_SUBTLE = "#21262D"
FG_BODY = "#E6EDF3"       # Soft off-white (reduces halation/eye strain vs pure #FFFFFF)
FG_MUTED = "#8B949E"
FG_DIM = "#6E7681"
ACCENT_GREEN = "#2EA043"
ACCENT_GREEN_HOVER = "#238636"
ACCENT_BLUE = "#58A6FF"
ACCENT_AMBER = "#D29922"
ACCENT_RED = "#F85149"
COPILOT_MODE_LABEL = "Copilot Auto-Paste (0 API)"


class LiveTranslatorWindow(ctk.CTk):
    """Ergonomic always-on-top live subtitle companion with speaker grouping and dual layouts."""

    def __init__(self, transcripts_dir: Path, initial_mode: str = "teams", install_root: Optional[Path] = None) -> None:
        super().__init__()
        self.app_state = AppState()
        self.app_state.source_mode = initial_mode
        self.settings: AppSettings = load_settings()
        self.transcripts_dir = Path(transcripts_dir)
        self.install_root = Path(install_root).resolve() if install_root else self.transcripts_dir.parent.resolve()
        self._latest_update_check: Optional[UpdateCheckResult] = None
        self.logger: Optional[TranscriptLogger] = None
        self.translator: Optional[LiveTranslatorEngine] = None
        self.reader = None
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="TranslateWorker")
        self._reader_lock = threading.Lock()
        self._reader_gen: int = 0
        self._closing = False
        self._last_rendered_speaker: str = ""
        self._audio_level: float = 0.0
        self._copilot_mode: bool = False
        self.copilot_dispatcher = CopilotBatchDispatcher(on_status=self._handle_copilot_status, interval_seconds=15)
        self.copilot_dispatcher.start()

        self._configure_window()
        self._build_ui()
        self._bind_shortcuts()
        self._init_services()
        self._schedule_ui_pump()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_window(self) -> None:
        self.title("AI Live Interpreter · Phụ đề & Giao tiếp sống")
        self.configure(fg_color=BG_MAIN)
        self._apply_layout_geometry("side")
        self.minsize(560, 200)
        self.attributes("-topmost", self.app_state.always_on_top)
        self.attributes("-alpha", self.app_state.opacity)

    def _apply_layout_geometry(self, mode: str) -> None:
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        if mode == "ribbon":
            win_w = min(1040, max(760, int(sw * 0.68)))
            win_h = 250
            pos_x = max(20, (sw - win_w) // 2)
            pos_y = max(40, sh - win_h - 52)
        else:
            win_w = min(610, max(580, int(sw * 0.36)))
            win_h = min(760, max(540, int(sh * 0.80)))
            pos_x = max(20, sw - win_w - 18)
            pos_y = max(28, int((sh - win_h) * 0.32))
        self.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # ---- Top Slim Header Container ----
        self.top_bar = ctk.CTkFrame(
            self, fg_color=BG_SURFACE, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        self.top_bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        self.top_bar.grid_columnconfigure(0, weight=1)

        # Row 0 (Always visible — clean balanced bar, zero text clipping)
        row0 = ctk.CTkFrame(self.top_bar, fg_color="transparent")
        row0.grid(row=0, column=0, sticky="ew", padx=10, pady=(6, 4))
        row0.grid_columnconfigure(2, weight=1)

        self.status_dot = ctk.CTkLabel(row0, text="●", font=("Segoe UI", 13, "bold"), text_color=ACCENT_AMBER, width=14)
        self.status_dot.grid(row=0, column=0, padx=(0, 6))

        self.source_seg = ctk.CTkSegmentedButton(
            row0,
            values=["Teams", "Loa", "Mic sống", "Offline"],
            command=self._on_source_changed,
            height=26,
            font=("Segoe UI", 11, "bold"),
            selected_color="#1F6FEB",
            selected_hover_color="#1A5DC8",
            unselected_color="#21262D",
            unselected_hover_color="#30363D",
        )
        initial_label = {
            "teams": "Teams",
            "groq_audio": "Loa",
            "live_mic": "Mic sống",
            "offline_audio": "Offline",
        }.get(self.app_state.source_mode, "Teams")
        self.source_seg.set(initial_label)
        self.source_seg.grid(row=0, column=1, padx=(0, 8))

        self.status_label = ctk.CTkLabel(
            row0,
            text="Đang kết nối...",
            font=("Segoe UI", 10.5),
            text_color=FG_MUTED,
            anchor="w",
        )
        self.status_label.grid(row=0, column=2, sticky="ew", padx=(0, 6))

        self.copilot_btn = ctk.CTkButton(
            row0,
            text="Copilot",
            width=58,
            height=26,
            font=("Segoe UI", 10.5, "bold"),
            fg_color="#21262D",
            hover_color="#30363D",
            text_color="#A5D6FF",
            command=self._toggle_copilot_button,
        )
        self.copilot_btn.grid(row=0, column=3, padx=(0, 3))

        self.layout_btn = ctk.CTkButton(
            row0,
            text="Ngang",
            width=50,
            height=26,
            font=("Segoe UI", 10.5),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._toggle_layout_mode,
        )
        self.layout_btn.grid(row=0, column=4, padx=(0, 3))

        self.update_btn = ctk.CTkButton(
            row0,
            text="🔄",
            width=26,
            height=26,
            font=("Segoe UI", 11),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._open_update_dialog,
        )
        self.update_btn.grid(row=0, column=5, padx=(0, 3))

        self.pin_btn = ctk.CTkButton(
            row0,
            text="📌",
            width=26,
            height=26,
            font=("Segoe UI", 11),
            fg_color="#0F766E",
            hover_color="#115E59",
            command=self._toggle_pin,
        )
        self.pin_btn.grid(row=0, column=6, padx=(0, 2))

        self.zen_btn = ctk.CTkButton(
            row0,
            text="▾",
            width=22,
            height=26,
            font=("Segoe UI", 12, "bold"),
            fg_color="transparent",
            hover_color="#21262D",
            text_color=FG_MUTED,
            command=self._toggle_compact_toolbar,
        )
        self.zen_btn.grid(row=0, column=7)

        # Row 1 (Collapsible controls — spacious, guaranteed fit inside 560px+)
        self.row1 = ctk.CTkFrame(self.top_bar, fg_color="transparent")
        self.row1.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 6))

        self.pause_btn = ctk.CTkButton(
            self.row1,
            text="⏸ Dừng",
            width=66,
            height=26,
            font=("Segoe UI", 10.5),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._toggle_pause,
        )
        self.pause_btn.pack(side="left", padx=(0, 5))

        self.summary_btn = ctk.CTkButton(
            self.row1,
            text="✨ Tóm tắt",
            width=80,
            height=26,
            font=("Segoe UI", 10.5, "bold"),
            fg_color=ACCENT_GREEN,
            hover_color=ACCENT_GREEN_HOVER,
            command=self._on_summarize_click,
        )
        self.summary_btn.pack(side="left", padx=(0, 5))

        self.log_btn = ctk.CTkButton(
            self.row1,
            text="📂 Log",
            width=54,
            height=26,
            font=("Segoe UI", 10.5),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._open_log_file,
        )
        self.log_btn.pack(side="left", padx=(0, 4))

        self.clear_btn = ctk.CTkButton(
            self.row1,
            text="🧹",
            width=26,
            height=26,
            font=("Segoe UI", 11),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._clear_conversation,
        )
        self.clear_btn.pack(side="left", padx=(0, 4))

        self.api_btn = ctk.CTkButton(
            self.row1,
            text="⚙ API",
            width=52,
            height=26,
            font=("Segoe UI", 10.5, "bold"),
            fg_color="#1F6FEB",
            hover_color="#1A5DC8",
            command=self._open_api_settings,
        )
        self.api_btn.pack(side="left", padx=(0, 6))

        self.orig_switch = ctk.CTkSwitch(
            self.row1,
            text="Gốc",
            width=52,
            switch_width=30,
            switch_height=16,
            font=("Segoe UI", 10),
            progress_color="#1F6FEB",
            command=self._toggle_original,
        )
        if self.app_state.show_original:
            self.orig_switch.select()
        self.orig_switch.pack(side="left", padx=(0, 4))

        self.bidir_switch = ctk.CTkSwitch(
            self.row1,
            text="JP↔VI",
            width=64,
            switch_width=30,
            switch_height=16,
            font=("Segoe UI", 10),
            progress_color=ACCENT_GREEN,
            command=self._toggle_bidirectional,
        )
        if self.app_state.bidirectional_ja:
            self.bidir_switch.select()
        self.bidir_switch.pack(side="left", padx=(0, 4))

        ctk.CTkButton(
            self.row1, text="A-", width=24, height=24, font=("Segoe UI", 9.5, "bold"),
            fg_color="#21262D", hover_color="#30363D", command=lambda: self._change_font(-1)
        ).pack(side="left", padx=(0, 2))
        ctk.CTkButton(
            self.row1, text="A+", width=24, height=24, font=("Segoe UI", 9.5, "bold"),
            fg_color="#21262D", hover_color="#30363D", command=lambda: self._change_font(1)
        ).pack(side="left", padx=(0, 4))

        self.opacity_slider = ctk.CTkSlider(
            self.row1, from_=0.65, to=1.0, width=56, number_of_steps=14, command=self._on_opacity_change
        )
        self.opacity_slider.set(self.app_state.opacity)
        self.opacity_slider.pack(side="right", padx=(2, 0))
        ctk.CTkLabel(self.row1, text="Mờ", font=("Segoe UI", 9.5), text_color=FG_MUTED).pack(side="right", padx=(0, 2))

        # ---- Main Reading Canvas ----
        body = ctk.CTkFrame(
            self, fg_color=BG_MAIN, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE
        )
        body.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)

        self.text_view = tk.Text(
            body,
            bg=BG_MAIN,
            fg=FG_BODY,
            insertbackground=FG_BODY,
            selectbackground="#1F6FEB",
            relief="flat",
            wrap="word",
            padx=18,
            pady=14,
            spacing1=3,
            spacing2=5,
            spacing3=6,
            borderwidth=0,
            highlightthickness=0,
            font=("Segoe UI", self.app_state.font_size),
            state="disabled",
        )
        self.text_view.grid(row=0, column=0, sticky="nsew")

        scrollbar = ctk.CTkScrollbar(body, width=10, command=self.text_view.yview)
        scrollbar.grid(row=0, column=1, sticky="ns", padx=(0, 4), pady=6)
        self.text_view.configure(yscrollcommand=scrollbar.set)
        self._configure_text_tags()

        self.jump_btn = ctk.CTkButton(
            body,
            text="⬇ Dòng mới nhất",
            height=26,
            width=130,
            font=("Segoe UI", 11, "bold"),
            fg_color="#1F6FEB",
            hover_color="#1A5DC8",
            command=self._scroll_to_bottom,
        )

        # Quick-action overlay when waiting for a meeting (lets user start Live Mic in 1 click)
        self.empty_cta = ctk.CTkFrame(body, fg_color=BG_SURFACE, corner_radius=12, border_width=1, border_color=BORDER_SUBTLE)
        ctk.CTkLabel(
            self.empty_cta,
            text="Chưa thấy khung phụ đề cuộc họp Teams",
            font=("Segoe UI", 13, "bold"),
            text_color=FG_BODY,
        ).pack(padx=20, pady=(16, 4))
        ctk.CTkLabel(
            self.empty_cta,
            text="Bạn có thể bật thu Micro trực tiếp để dịch giao tiếp sống 2 chiều (Nhật ↔ Việt)\nhoặc nghe trực tiếp âm thanh loa máy tính mà không cần mở Teams.",
            font=("Segoe UI", 11),
            text_color=FG_MUTED,
            justify="center",
        ).pack(padx=20, pady=(0, 14))
        cta_row = ctk.CTkFrame(self.empty_cta, fg_color="transparent")
        cta_row.pack(pady=(0, 16), padx=16)
        ctk.CTkButton(
            cta_row,
            text="🎙️ Bật Giao tiếp sống (Mic · JP↔VI)",
            height=38,
            width=240,
            font=("Segoe UI", 12, "bold"),
            fg_color=ACCENT_GREEN,
            hover_color=ACCENT_GREEN_HOVER,
            command=lambda: self._switch_source_programmatic("Mic sống"),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            cta_row,
            text="🔊 Nghe Loa",
            height=38,
            width=110,
            font=("Segoe UI", 11.5),
            fg_color="#21262D",
            hover_color="#30363D",
            command=lambda: self._switch_source_programmatic("Loa"),
        ).pack(side="left")

        # ---- Collapsible Copilot Auto-Paste Control Bar (shown only in Copilot Auto-Paste mode) ----
        self.copilot_bar = ctk.CTkFrame(
            self, fg_color=BG_SURFACE, corner_radius=8, border_width=1, border_color="#1F6FEB"
        )
        self.copilot_bar.grid(row=2, column=0, sticky="ew", padx=10, pady=(2, 2))
        self.copilot_bar.grid_remove()

        ctk.CTkLabel(
            self.copilot_bar, text="Đích:", font=("Segoe UI", 10.5, "bold"), text_color="#58A6FF"
        ).pack(side="left", padx=(8, 3), pady=5)

        self.copilot_target_menu = ctk.CTkOptionMenu(
            self.copilot_bar,
            values=["Tự động", "Copilot App"],
            command=self._on_copilot_target_changed,
            width=114,
            height=24,
            font=("Segoe UI", 10),
            fg_color="#21262D",
            button_color="#30363D",
            dropdown_fg_color=BG_SURFACE,
        )
        self.copilot_target_menu.set("Tự động")
        self.copilot_target_menu.pack(side="left", padx=(0, 3), pady=5)

        ctk.CTkButton(
            self.copilot_bar,
            text="↻",
            width=22,
            height=24,
            font=("Segoe UI", 11, "bold"),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._refresh_copilot_targets,
        ).pack(side="left", padx=(0, 4), pady=5)

        self.copilot_interval_menu = ctk.CTkOptionMenu(
            self.copilot_bar,
            values=["Tự gửi 15s", "Tự gửi 25s", "Tự gửi 45s", "Thủ công"],
            command=self._on_copilot_interval_changed,
            width=88,
            height=24,
            font=("Segoe UI", 10),
            fg_color="#21262D",
            button_color="#30363D",
            dropdown_fg_color=BG_SURFACE,
        )
        self.copilot_interval_menu.set("Tự gửi 15s")
        self.copilot_interval_menu.pack(side="left", padx=(0, 4), pady=5)

        ctk.CTkButton(
            self.copilot_bar,
            text="🚀 Gửi",
            width=64,
            height=24,
            font=("Segoe UI", 10.5, "bold"),
            fg_color=ACCENT_GREEN,
            hover_color=ACCENT_GREEN_HOVER,
            command=self._copilot_send_now,
        ).pack(side="right", padx=(3, 6), pady=5)

        ctk.CTkButton(
            self.copilot_bar,
            text="📋 Copy",
            width=54,
            height=24,
            font=("Segoe UI", 10),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._copilot_copy_now,
        ).pack(side="right", padx=(3, 0), pady=5)

        ctk.CTkButton(
            self.copilot_bar,
            text="🆕 Mới",
            width=56,
            height=24,
            font=("Segoe UI", 10),
            fg_color="#21262D",
            hover_color="#30363D",
            text_color="#A5D6FF",
            command=self._copilot_new_chat,
        ).pack(side="right", padx=(3, 0), pady=5)

        # ---- Fixed-height Live Draft Footer + Model Switcher (zero layout shift!) ----
        footer = ctk.CTkFrame(
            self, fg_color=BG_DRAFT, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE, height=64
        )
        footer.grid(row=3, column=0, sticky="ew", padx=10, pady=(4, 8))
        footer.grid_propagate(False)
        footer.grid_columnconfigure(0, weight=1)

        self.draft_label = ctk.CTkLabel(
            footer,
            text="🎙️ Đang lắng nghe cuộc họp...",
            font=("Segoe UI", 11.5),
            text_color="#B1BAC4",
            anchor="w",
            justify="left",
        )
        self.draft_label.grid(row=0, column=0, sticky="ew", padx=(12, 6), pady=(6, 0))

        self.vu_label = ctk.CTkLabel(
            footer,
            text="",
            font=("Consolas", 11, "bold"),
            text_color=ACCENT_GREEN,
            width=56,
            anchor="e",
        )
        self.vu_label.grid(row=0, column=1, sticky="e", padx=(0, 12), pady=(6, 0))

        self.meta_label = ctk.CTkLabel(
            footer,
            text="Ctrl+M Mic sống · Ctrl+B ngang · Ctrl+J gốc · Ctrl+H ẩn nút",
            font=("Segoe UI", 9.5),
            text_color=FG_DIM,
            anchor="w",
        )
        self.meta_label.grid(row=1, column=0, sticky="ew", padx=(12, 6), pady=(2, 5))

        self.model_menu = ctk.CTkOptionMenu(
            footer,
            values=["Chưa có API Key"],
            command=self._on_model_changed,
            width=186,
            height=22,
            font=("Segoe UI", 10, "bold"),
            fg_color="#21262D",
            button_color="#30363D",
            button_hover_color="#3D444D",
            dropdown_fg_color="#161B22",
            dropdown_hover_color="#1F6FEB",
            text_color="#A5D6FF",
        )
        self.model_menu.set("Chưa có API Key")
        self.model_menu.grid(row=1, column=1, sticky="e", padx=(0, 10), pady=(1, 5))

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-m>", lambda _e: self._shortcut_live_mic())
        self.bind("<Control-M>", lambda _e: self._shortcut_live_mic())
        self.bind("<Control-b>", lambda _e: self._toggle_layout_mode())
        self.bind("<Control-B>", lambda _e: self._toggle_layout_mode())
        self.bind("<Control-h>", lambda _e: self._toggle_compact_toolbar())
        self.bind("<Control-H>", lambda _e: self._toggle_compact_toolbar())
        self.bind("<Control-j>", lambda _e: self._shortcut_toggle_original())
        self.bind("<Control-J>", lambda _e: self._shortcut_toggle_original())
        self.bind("<Control-plus>", lambda _e: self._change_font(1))
        self.bind("<Control-equal>", lambda _e: self._change_font(1))
        self.bind("<Control-minus>", lambda _e: self._change_font(-1))
        self.bind("<Control-space>", lambda _e: self._toggle_pause())

    def _configure_text_tags(self) -> None:
        fs = self.app_state.font_size
        self.text_view.tag_configure("time", foreground=FG_DIM, font=("Consolas", max(9, fs - 4)))
        self.text_view.tag_configure(
            "vi",
            foreground=FG_BODY,
            font=("Segoe UI", fs),
            lmargin1=10,
            lmargin2=10,
            rmargin=8,
        )
        self.text_view.tag_configure(
            "ja_out",
            foreground="#A5D6FF",
            font=("Meiryo UI", fs),
            lmargin1=10,
            lmargin2=10,
            rmargin=8,
        )
        self.text_view.tag_configure(
            "vi_pending",
            foreground=FG_DIM,
            font=("Segoe UI", max(11, fs - 1), "italic"),
            lmargin1=10,
            lmargin2=10,
        )
        self.text_view.tag_configure(
            "orig_vi",
            foreground=FG_MUTED,
            font=("Segoe UI", max(10, fs - 3)),
            lmargin1=14,
            lmargin2=14,
            rmargin=8,
        )
        self.text_view.tag_configure(
            "orig_ja",
            foreground=FG_MUTED,
            font=("Meiryo UI", max(9, fs - 3)),
            lmargin1=14,
            lmargin2=14,
            rmargin=8,
        )
        self.text_view.tag_configure("err", foreground=ACCENT_RED, font=("Segoe UI", max(9, fs - 4)), lmargin1=14)
        self.text_view.tag_configure("turn_gap", font=("Segoe UI", 6))
        self.text_view.tag_configure("same_gap", font=("Segoe UI", 2))

    def _init_services(self) -> None:
        def _boot() -> None:
            try:
                domain = "meeting" if self.app_state.source_mode in ("teams", "groq_audio") else "general"
                self.translator = LiveTranslatorEngine(settings=self.settings, meeting_title="", domain_mode=domain)
                self.logger = TranscriptLogger(self.transcripts_dir, meeting_title="Live_Session")
                labels = self.translator.get_model_labels()
                all_choices = [COPILOT_MODE_LABEL] + labels
                if self.settings.preferred_model == COPILOT_MODE_LABEL or not self.translator.has_routes():
                    selected = COPILOT_MODE_LABEL
                else:
                    selected = self.translator.get_preferred_label()
                self._push_ui(("models_ready", all_choices, selected))
                if selected == COPILOT_MODE_LABEL:
                    self._push_ui(("status", "connected", "Chế độ Copilot Auto-Paste (0 API ngoài)"))
                else:
                    self._push_ui(("status", "connected", f"Sẵn sàng ({self.translator.active_route_label})"))
                self._start_reader(self.app_state.source_mode)
            except Exception as exc:
                self._push_ui(("status", "error", f"Lỗi khởi tạo bộ dịch: {exc}"))

        threading.Thread(target=_boot, name="BootInit", daemon=True).start()
        schedule_deferred_cleanup(self.install_root, delay_seconds=5.0)
        self.after(4500, self._background_check_updates)

    def _background_check_updates(self) -> None:
        def _work() -> None:
            cur = read_local_release_version(self.install_root)
            sources = resolve_update_sources(self.install_root, custom_source=self.settings.update_source_url)
            res = check_for_updates(cur, sources)
            self._push_ui(("update_check_done", res))

        threading.Thread(target=_work, name="BgUpdateCheck", daemon=True).start()

    def _start_reader(self, mode: str, expected_gen: Optional[int] = None) -> None:
        with self._reader_lock:
            if expected_gen is not None and expected_gen != self._reader_gen:
                return
            my_gen = self._reader_gen
            if self.reader is not None:
                try:
                    self.reader.stop()
                except Exception:
                    pass
                self.reader = None

            if self._closing or my_gen != self._reader_gen:
                return

            self.app_state.source_mode = mode
            if self.translator is not None:
                domain = "meeting" if mode in ("teams", "groq_audio") else "general"
                self.translator.set_context_mode(domain_mode=domain, meeting_title="", clear_history=True)

            def _guarded_commit(evt: CaptionCommitEvent, g: int = my_gen) -> None:
                if g == self._reader_gen:
                    self._handle_caption_commit(evt)

            def _guarded_draft(sp: str, tx: str, g: int = my_gen) -> None:
                if g == self._reader_gen:
                    self._handle_draft(sp, tx)

            def _guarded_status(lv: str, msg: str, g: int = my_gen) -> None:
                if g == self._reader_gen:
                    self._handle_status(lv, msg)

            def _guarded_level(lvl: float, g: int = my_gen) -> None:
                if g == self._reader_gen:
                    self._handle_level(lvl)

            if mode == "teams":
                self._push_ui(("level", 0.0))
                self.reader = TeamsCaptionReader(
                    on_commit=_guarded_commit,
                    on_draft=_guarded_draft,
                    on_status=_guarded_status,
                )
            elif mode == "groq_audio":
                self.reader = WasapiWhisperReader(
                    on_commit=_guarded_commit,
                    on_draft=_guarded_draft,
                    on_status=_guarded_status,
                    groq_api_key=self.settings.groq_api_key,
                    on_level=_guarded_level,
                    audio_source="loopback",
                    stt_backend="groq",
                    source_language="auto",
                )
            elif mode == "live_mic":
                self.reader = WasapiWhisperReader(
                    on_commit=_guarded_commit,
                    on_draft=_guarded_draft,
                    on_status=_guarded_status,
                    groq_api_key=self.settings.groq_api_key,
                    on_level=_guarded_level,
                    audio_source="microphone",
                    stt_backend="groq",
                    source_language="auto",
                )
            else:
                self.reader = WasapiWhisperReader(
                    on_commit=_guarded_commit,
                    on_draft=_guarded_draft,
                    on_status=_guarded_status,
                    groq_api_key=self.settings.groq_api_key,
                    on_level=_guarded_level,
                    audio_source="microphone",
                    stt_backend="offline",
                    whisper_model_name="base",
                    source_language="auto",
                )
            self.reader.set_paused(self.app_state.is_paused)
            self.reader.start()

    def _handle_level(self, level: float) -> None:
        self._push_ui(("level", level))

    def _push_ui(self, event: tuple) -> None:
        if not self._closing:
            self.app_state.ui_queue.put(event)

    def _handle_status(self, level: str, message: str) -> None:
        if self.reader and getattr(self.reader, "meeting_title", "") and self.translator:
            self.translator.update_meeting_title(self.reader.meeting_title)
        self._push_ui(("status", level, message))

    def _handle_draft(self, speaker: str, text: str) -> None:
        self._push_ui(("draft", speaker, text))

    def _handle_copilot_status(self, message: str) -> None:
        self._push_ui(("copilot_status", message))

    def _handle_caption_commit(self, evt: CaptionCommitEvent) -> None:
        if self._closing:
            return
        # Zero-API Copilot Auto-Paste mode: display raw caption immediately and batch-dispatch to Copilot
        if self._copilot_mode:
            rec = UtteranceRecord(
                uid=evt.uid,
                time=evt.timestamp,
                speaker=evt.speaker,
                source=evt.text,
                vi=evt.text,
                source_lang="raw",
                target_lang="raw",
                provider="copilot_bridge",
                model="auto-paste",
                latency_ms=0,
            )
            if self.logger:
                self.logger.log_entry(
                    {
                        "id": rec.uid,
                        "time": rec.time,
                        "speaker": rec.speaker,
                        "source_lang": "raw",
                        "target_lang": "vi",
                        "source": rec.source,
                        "vi": rec.vi,
                        "model": "copilot-auto-paste",
                        "latency_ms": 0,
                    },
                    is_update=evt.is_update,
                )
            self._push_ui(("record", rec, True))
            if not evt.is_update:
                self.copilot_dispatcher.enqueue(evt.timestamp, format_speaker_short(evt.speaker), evt.text)
            return

        if self.translator is None:
            return
        placeholder = UtteranceRecord(
            uid=evt.uid,
            time=evt.timestamp,
            speaker=evt.speaker,
            source=evt.text,
            vi="⏳ Đang dịch...",
            source_lang="...",
        )
        if evt.uid not in self.app_state.records_by_uid:
            self._push_ui(("record", placeholder, False))

        def _translate_job() -> None:
            if self._closing or self.translator is None:
                return
            use_bidir = self.app_state.bidirectional_ja and self.app_state.source_mode in ("live_mic", "offline_audio")
            res = self.translator.translate(evt.speaker, evt.text, bidirectional_ja=use_bidir)
            speaker_label = evt.speaker
            if self.app_state.source_mode in ("live_mic", "offline_audio"):
                if res.target_lang == "ja":
                    speaker_label = "Bạn (VI → JP)"
                else:
                    speaker_label = f"Đối phương ({res.source_lang.upper()} → VI)"
            rec = UtteranceRecord(
                uid=evt.uid,
                time=evt.timestamp,
                speaker=speaker_label,
                source=evt.text,
                vi=res.translated_text,
                source_lang=res.source_lang,
                target_lang=res.target_lang,
                provider=res.provider,
                model=res.model,
                latency_ms=res.latency_ms,
                is_noise=res.is_noise,
                error=res.error,
            )
            if self.logger and not res.is_noise:
                self.logger.log_entry(
                    {
                        "id": rec.uid,
                        "time": rec.time,
                        "speaker": rec.speaker,
                        "source_lang": rec.source_lang,
                        "target_lang": rec.target_lang,
                        "source": rec.source,
                        "vi": rec.vi,
                        "model": f"{rec.provider}/{rec.model}",
                        "latency_ms": rec.latency_ms,
                    },
                    is_update=evt.is_update,
                )
            self._push_ui(("record", rec, True))

        self._executor.submit(_translate_job)

    def _schedule_ui_pump(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(30):
                ev = self.app_state.ui_queue.get_nowait()
                self._apply_ui_event(ev)
        except queue.Empty:
            pass

        try:
            _, bottom = self.text_view.yview()
            if bottom < 0.94 and len(self.app_state.records) > 3:
                self.jump_btn.place(relx=0.5, rely=0.95, anchor="s")
            else:
                self.jump_btn.place_forget()
        except Exception:
            pass

        self.after(85, self._schedule_ui_pump)

    def _apply_ui_event(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "status":
            _, level, msg = ev
            color = {
                "connected": ACCENT_GREEN,
                "searching": ACCENT_AMBER,
                "waiting": ACCENT_AMBER,
                "loading": ACCENT_BLUE,
                "reconnecting": ACCENT_AMBER,
                "error": ACCENT_RED,
            }.get(level, ACCENT_BLUE)
            self.status_dot.configure(text_color=color)
            self.status_label.configure(text=msg[:32])
            if level == "waiting" and self.app_state.source_mode == "teams" and not self.app_state.records:
                self.empty_cta.place(relx=0.5, rely=0.45, anchor="center")
            elif level == "connected" or self.app_state.source_mode != "teams" or self.app_state.records:
                self.empty_cta.place_forget()
        elif kind == "draft":
            _, sp, tx = ev
            short_sp = format_speaker_short(sp)
            max_chars = 105 if self.app_state.layout_mode == "ribbon" else 68
            clean = " ".join((tx or "").split())
            preview = clean if len(clean) <= max_chars else "…" + clean[-(max_chars - 1) :]
            self.draft_label.configure(text=f"🎙️ {short_sp}: {preview}")
        elif kind == "record":
            _, rec, is_final = ev
            self.empty_cta.place_forget()
            self.app_state.upsert_record(rec)
            self._rerender_all()
            if is_final:
                valid_count = sum(1 for r in self.app_state.records if not r.is_noise and r.vi != "⏳ Đang dịch...")
                model_short = (rec.model or "local").split("/")[-1]
                prov = rec.provider or "local"
                log_name = self.logger.md_path.name if self.logger else ""
                self.meta_label.configure(
                    text=f"{prov}:{model_short} · {rec.latency_ms}ms · {valid_count} câu · {log_name}"
                )
        elif kind == "level":
            _, lvl = ev
            if self.app_state.source_mode == "teams":
                self.vu_label.configure(text="")
            else:
                bars = int(round(max(0.0, min(1.0, lvl)) * 6))
                meter = "█" * bars + "▁" * (6 - bars)
                self.vu_label.configure(
                    text=meter,
                    text_color="#3FB950" if bars >= 1 else "#484F58",
                )
        elif kind == "models_ready":
            _, labels, selected = ev
            if labels:
                self.model_menu.configure(values=labels)
                self.model_menu.set(selected)
                self._apply_copilot_mode_ui(selected == COPILOT_MODE_LABEL)
        elif kind == "copilot_status":
            _, msg = ev
            if self._copilot_mode:
                self.meta_label.configure(text=msg[:72])
        elif kind == "copilot_targets":
            _, names = ev
            values = ["Tự động"] + [n for n in names if n != "Tự động"]
            self.copilot_target_menu.configure(values=values)
            if self.copilot_dispatcher.target_label not in values:
                self.copilot_target_menu.set("Tự động")
                self.copilot_dispatcher.target_label = "Tự động"
        elif kind == "update_check_done":
            _, res = ev
            self._latest_update_check = res
            if res.available:
                self.update_btn.configure(text="⬇", fg_color=ACCENT_AMBER, hover_color="#B08800")
                self.meta_label.configure(text=f"Có bản mới v{res.latest_version} — bấm nút ⬇ để cập nhật Delta")
        elif kind == "summary_ready":
            _, summary_text = ev
            self.summary_btn.configure(state="normal", text="✨ Tóm tắt")
            self._show_summary_popup(summary_text)

    def _is_near_bottom(self) -> bool:
        try:
            _, bottom = self.text_view.yview()
            return bottom >= 0.90
        except Exception:
            return True

    def _scroll_to_bottom(self) -> None:
        self.text_view.see("end")
        self.jump_btn.place_forget()

    def _rerender_all(self) -> None:
        """Clean ergonomic speaker-grouped rendering with zero scroll jump."""
        stick_bottom = self._is_near_bottom()
        top_frac, _ = self.text_view.yview()

        self.text_view.configure(state="normal")
        self.text_view.delete("1.0", "end")
        self._configure_text_tags()

        fs = self.app_state.font_size
        prev_speaker_key = ""

        # Show last 120 records in view (full history always safely in .md/.jsonl log)
        visible = [r for r in self.app_state.records[-120:] if not (r.is_noise and self.app_state.hide_noise)]

        for idx, rec in enumerate(visible):
            short_sp = format_speaker_short(rec.speaker)
            same_speaker = short_sp == prev_speaker_key

            if not same_speaker:
                if idx > 0:
                    self.text_view.insert("end", "\n", ("turn_gap",))
                sp_tag = f"sp_{abs(hash(short_sp)) % 997}"
                sp_color = self.app_state.color_for_speaker(short_sp)
                self.text_view.tag_configure(sp_tag, foreground=sp_color, font=("Segoe UI", max(10, fs - 2), "bold"))
                self.text_view.insert("end", f"▎ {short_sp}  ", (sp_tag,))
                self.text_view.insert("end", f"{rec.time}\n", ("time",))
                prev_speaker_key = short_sp
            else:
                self.text_view.insert("end", "", ("same_gap",))

            if rec.vi == "⏳ Đang dịch...":
                vi_tag = "vi_pending"
            elif rec.target_lang == "ja":
                vi_tag = "ja_out"
            else:
                vi_tag = "vi"
            self.text_view.insert("end", f"{rec.vi}\n", (vi_tag,))
            if self.app_state.show_original and rec.source and rec.source.strip() != rec.vi.strip():
                orig_tag = "orig_ja" if rec.source_lang == "ja" else "orig_vi"
                self.text_view.insert("end", f"{rec.source}\n", (orig_tag,))
            if rec.error:
                self.text_view.insert("end", f"⚠ {rec.error}\n", ("err",))

        self.text_view.configure(state="disabled")
        if stick_bottom:
            self.text_view.see("end")
        else:
            self.text_view.yview_moveto(top_frac)

    # ---- Toolbar Actions ----
    def _switch_source_programmatic(self, label: str) -> None:
        self.empty_cta.place_forget()
        self.source_seg.set(label)
        self._on_source_changed(label)

    def _toggle_copilot_button(self) -> None:
        if self._copilot_mode:
            # Switch back to last active AI API model if available
            fallback_label = (
                self.translator.get_preferred_label()
                if (self.translator is not None and self.translator.has_routes())
                else COPILOT_MODE_LABEL
            )
            if fallback_label != COPILOT_MODE_LABEL:
                self.model_menu.set(fallback_label)
                self._on_model_changed(fallback_label)
            else:
                self._apply_copilot_mode_ui(False)
        else:
            self.model_menu.set(COPILOT_MODE_LABEL)
            self._on_model_changed(COPILOT_MODE_LABEL)

    def _apply_copilot_mode_ui(self, active: bool) -> None:
        self._copilot_mode = active
        self.copilot_dispatcher.enabled = active
        if active:
            self.copilot_btn.configure(text="Copilot ●", fg_color="#7C3AED", hover_color="#6D28D9", text_color="#FFFFFF")
            self.copilot_bar.grid()
            self._refresh_copilot_targets()
            self.meta_label.configure(text="🤖 Copilot Auto-Paste (0 API) · Tự gom sub & dán vào Copilot")
        else:
            self.copilot_btn.configure(text="Copilot", fg_color="#21262D", hover_color="#30363D", text_color="#A5D6FF")
            self.copilot_bar.grid_remove()

    def _refresh_copilot_targets(self, *, quiet: bool = False) -> None:
        def _scan() -> None:
            targets = discover_copilot_targets()
            names = [t.label for t in targets]
            self._push_ui(("copilot_targets", names))
            if not quiet:
                if names:
                    self._push_ui(("copilot_status", f"🤖 Đã thấy {len(names)} cửa sổ Copilot: {', '.join(names[:2])}"))
                else:
                    self._push_ui(("copilot_status", "⚠ Chưa thấy cửa sổ Copilot (sẽ tự mở Copilot App khi gửi)"))

        threading.Thread(target=_scan, daemon=True).start()

    def _on_copilot_target_changed(self, value: str) -> None:
        self.copilot_dispatcher.target_label = value
        self.meta_label.configure(text=f"🤖 Đích Copilot: {value}")

    def _on_copilot_interval_changed(self, value: str) -> None:
        if value == "Thủ công":
            self.copilot_dispatcher.auto_send = False
            self.meta_label.configure(text="🤖 Copilot: chế độ Thủ công (bấm 🚀 Gửi ngay hoặc 📋 Copy)")
        else:
            self.copilot_dispatcher.auto_send = True
            sec = {"Tự gửi 15s": 15, "Tự gửi 25s": 25, "Tự gửi 45s": 45}.get(value, 18)
            self.copilot_dispatcher.interval_seconds = sec
            self.meta_label.configure(text=f"🤖 Copilot: tự gom & gửi mỗi {sec}s (khi Copilot rảnh)")

    def _recent_visible_caption_lines(self, limit: int = 10) -> list[PendingCaptionLine]:
        lines: list[PendingCaptionLine] = []
        for r in self.app_state.records[-limit:]:
            if r.is_noise:
                continue
            txt = (r.source or r.vi or "").strip()
            if txt and txt != "⏳ Đang dịch...":
                lines.append(PendingCaptionLine(time=r.time, speaker=format_speaker_short(r.speaker), text=txt))
        return lines

    def _copilot_send_now(self) -> None:
        fallback = self._recent_visible_caption_lines(limit=10)
        self.meta_label.configure(text="🚀 Đang gửi sang Copilot...")

        def _work() -> None:
            ok, _ = self.copilot_dispatcher.flush_now(ignore_idle_guard=True, fallback_lines=fallback)
            if ok:
                self._refresh_copilot_targets(quiet=True)

        threading.Thread(target=_work, daemon=True).start()

    def _copilot_copy_now(self) -> None:
        fallback = self._recent_visible_caption_lines(limit=10)
        self.copilot_dispatcher.copy_pending_to_clipboard(fallback_lines=fallback)

    def _copilot_new_chat(self) -> None:
        self.copilot_dispatcher.reset_session_chat()

    def _on_model_changed(self, selected_label: str) -> None:
        if selected_label == COPILOT_MODE_LABEL:
            self._apply_copilot_mode_ui(True)
            self.settings.preferred_model = COPILOT_MODE_LABEL
            save_settings(self.settings)
            return
        self._apply_copilot_mode_ui(False)
        if self.translator is not None:
            applied = self.translator.set_preferred_by_label(selected_label)
            self.settings.preferred_model = applied
            save_settings(self.settings)
            self.meta_label.configure(text=f"Đã chuyển model → {applied} (tự dự phòng nếu lỗi)")

    def _open_api_settings(self) -> None:
        ApiSettingsDialog(self, self.settings, on_saved=self._on_settings_saved)

    def _open_update_dialog(self) -> None:
        UpdateDialog(
            self,
            install_root=self.install_root,
            custom_source=self.settings.update_source_url,
            initial_check=self._latest_update_check if (self._latest_update_check and self._latest_update_check.available) else None,
            on_before_relaunch=self._cleanup_resources_only,
        )

    def _cleanup_resources_only(self) -> None:
        self._closing = True
        self.copilot_dispatcher.stop()
        if self.reader:
            try:
                self.reader.stop()
            except Exception:
                pass
        if self.translator:
            self.translator.close()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _on_settings_saved(self, new_settings: AppSettings) -> None:
        self.settings = new_settings
        if self.translator is not None:
            self.translator.reload_settings(new_settings)
            labels = [COPILOT_MODE_LABEL] + self.translator.get_model_labels()
            selected = COPILOT_MODE_LABEL if self._copilot_mode else self.translator.get_preferred_label()
            self._push_ui(("models_ready", labels, selected))
            self.meta_label.configure(text=f"Đã lưu API Key · Model: {selected}")
        if self.app_state.source_mode in ("groq_audio", "live_mic"):
            self._reader_gen += 1
            gen = self._reader_gen
            threading.Thread(target=self._start_reader, args=(self.app_state.source_mode, gen), daemon=True).start()

    def _on_source_changed(self, value: str) -> None:
        mode = {
            "Teams": "teams",
            "Loa": "groq_audio",
            "Mic sống": "live_mic",
            "Offline": "offline_audio",
        }.get(value, "teams")
        # Update generation & source_mode synchronously on UI thread so fast tab clicks never drop or race
        self._reader_gen += 1
        gen = self._reader_gen
        self.app_state.source_mode = mode
        self.empty_cta.place_forget()
        self._push_ui(("status", "loading", f"Đang chuyển → {value}..."))
        threading.Thread(target=self._start_reader, args=(mode, gen), daemon=True).start()

    def _shortcut_live_mic(self) -> None:
        if self.app_state.source_mode == "live_mic":
            self._switch_source_programmatic("Teams")
        else:
            self._switch_source_programmatic("Mic sống")

    def _toggle_bidirectional(self) -> None:
        self.app_state.bidirectional_ja = bool(self.bidir_switch.get())

    def _toggle_layout_mode(self) -> None:
        if self.app_state.layout_mode == "side":
            self.app_state.layout_mode = "ribbon"
            self.layout_btn.configure(text="Cột")
            self._apply_layout_geometry("ribbon")
            if not self.app_state.compact_toolbar:
                self._toggle_compact_toolbar()
        else:
            self.app_state.layout_mode = "side"
            self.layout_btn.configure(text="Ngang")
            self._apply_layout_geometry("side")
            if self.app_state.compact_toolbar:
                self._toggle_compact_toolbar()

    def _toggle_compact_toolbar(self) -> None:
        self.app_state.compact_toolbar = not self.app_state.compact_toolbar
        if self.app_state.compact_toolbar:
            self.row1.grid_remove()
            self.zen_btn.configure(text="▸")
        else:
            self.row1.grid()
            self.zen_btn.configure(text="▾")

    def _toggle_pin(self) -> None:
        self.app_state.always_on_top = not self.app_state.always_on_top
        self.attributes("-topmost", self.app_state.always_on_top)
        self.pin_btn.configure(fg_color="#0F766E" if self.app_state.always_on_top else "#21262D")

    def _toggle_pause(self) -> None:
        self.app_state.is_paused = not self.app_state.is_paused
        if self.reader:
            self.reader.set_paused(self.app_state.is_paused)
        if self.app_state.is_paused:
            self.pause_btn.configure(text="▶ Tiếp", fg_color="#9A6700")
            self.status_dot.configure(text_color=ACCENT_AMBER)
        else:
            self.pause_btn.configure(text="⏸ Dừng", fg_color="#21262D")
            self.status_dot.configure(text_color=ACCENT_GREEN)

    def _shortcut_toggle_original(self) -> None:
        if self.app_state.show_original:
            self.orig_switch.deselect()
        else:
            self.orig_switch.select()
        self._toggle_original()

    def _toggle_original(self) -> None:
        self.app_state.show_original = bool(self.orig_switch.get())
        self._rerender_all()

    def _change_font(self, delta: int) -> None:
        self.app_state.font_size = max(11, min(22, self.app_state.font_size + delta))
        self._rerender_all()

    def _on_opacity_change(self, val: float) -> None:
        self.app_state.opacity = float(val)
        self.attributes("-alpha", self.app_state.opacity)

    def _open_log_file(self) -> None:
        if self.logger and self.logger.md_path.exists():
            os.startfile(str(self.logger.md_path))

    def _clear_conversation(self) -> None:
        self.app_state.records.clear()
        self.app_state.records_by_uid.clear()
        self.copilot_dispatcher.clear_pending()
        self.copilot_dispatcher.reset_session_chat()
        if self.translator:
            self.translator.clear_context()
        self._rerender_all()
        self.meta_label.configure(text="Đã xóa lịch sử hiển thị và đặt lại ngữ cảnh (lần gửi Copilot tới sẽ mở chat mới).")

    def _on_summarize_click(self) -> None:
        if not self.translator:
            return
        self.summary_btn.configure(state="disabled", text="⏳ Tóm tắt...")
        snapshot = [
            {"time": r.time, "speaker": format_speaker_short(r.speaker), "vi": r.vi}
            for r in self.app_state.records
            if not r.is_noise and r.vi != "⏳ Đang dịch..."
        ]

        def _work() -> None:
            summary = self.translator.summarize_recent(snapshot)
            self._push_ui(("summary_ready", summary))

        threading.Thread(target=_work, daemon=True).start()

    def _show_summary_popup(self, text: str) -> None:
        win = ctk.CTkToplevel(self)
        win.title("Tóm tắt nhanh cuộc họp (AI)")
        win.geometry("560x420")
        win.attributes("-topmost", True)
        win.configure(fg_color=BG_MAIN)
        box = ctk.CTkTextbox(win, font=("Segoe UI", 13), fg_color=BG_SURFACE, text_color=FG_BODY, wrap="word")
        box.pack(fill="both", expand=True, padx=14, pady=14)
        box.insert("1.0", text)
        box.configure(state="disabled")

    def _on_close(self) -> None:
        self._closing = True
        self.copilot_dispatcher.stop()
        if self.reader:
            try:
                self.reader.stop()
            except Exception:
                pass
        if self.translator:
            self.translator.close()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.destroy()
