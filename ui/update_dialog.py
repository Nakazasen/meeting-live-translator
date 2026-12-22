"""In-app Delta Update dialog with live progress bar, SHA-256 verification, and deterministic restart."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Callable, Optional

import customtkinter as ctk

from core.updater import (
    DeltaUpdateEngine,
    UpdateCheckResult,
    check_for_updates,
    read_local_release_version,
    resolve_update_sources,
    spawn_relaunch_and_exit,
)

BG_MAIN = "#0D1117"
BG_SURFACE = "#161B22"
BORDER_SUBTLE = "#21262D"
FG_BODY = "#E6EDF3"
FG_MUTED = "#8B949E"
ACCENT_GREEN = "#2EA043"
ACCENT_GREEN_HOVER = "#238636"


def _fmt_bytes(size: int) -> str:
    if size <= 0:
        return "?"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


class UpdateDialog(ctk.CTkToplevel):
    """Modal dialog to check, download, verify, and apply Delta (.mpdelta) / Full (.mpupdate) updates."""

    def __init__(
        self,
        parent,
        install_root: Path,
        custom_source: str = "",
        initial_check: Optional[UpdateCheckResult] = None,
        on_before_relaunch: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.install_root = Path(install_root).resolve()
        self.custom_source = custom_source
        self.on_before_relaunch = on_before_relaunch
        self.check_result: Optional[UpdateCheckResult] = initial_check
        self._busy = False

        self.title("Cập nhật phần mềm (Delta Update)")
        self.geometry("500x360")
        self.minsize(460, 320)
        self.configure(fg_color=BG_MAIN)
        self.attributes("-topmost", True)
        self.transient(parent)
        self.grab_set()

        self._build_ui()
        if initial_check is not None:
            self._render_check_result(initial_check)
        else:
            self._start_check()

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        cur_ver = read_local_release_version(self.install_root)
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        ctk.CTkLabel(
            hdr, text=f"🔄 Cập nhật Delta · Phiên bản hiện tại: v{cur_ver}", font=("Segoe UI", 13.5, "bold"), text_color=FG_BODY
        ).pack(anchor="w")

        card = ctk.CTkFrame(self, fg_color=BG_SURFACE, corner_radius=10, border_width=1, border_color=BORDER_SUBTLE)
        card.grid(row=1, column=0, sticky="nsew", padx=18, pady=6)
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)

        self.info_label = ctk.CTkLabel(
            card, text="Đang kiểm tra bản cập nhật...", font=("Segoe UI", 12, "bold"), text_color="#58A6FF", anchor="w"
        )
        self.info_label.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))

        self.notes_box = ctk.CTkTextbox(
            card, fg_color=BG_MAIN, text_color=FG_BODY, font=("Segoe UI", 11), wrap="word", height=110
        )
        self.notes_box.grid(row=1, column=0, sticky="nsew", padx=14, pady=(4, 10))
        self.notes_box.configure(state="disabled")

        self.progress_bar = ctk.CTkProgressBar(card, progress_color=ACCENT_GREEN)
        self.progress_bar.set(0.0)
        self.progress_bar.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 4))

        self.progress_label = ctk.CTkLabel(
            card, text="", font=("Segoe UI", 10), text_color=FG_MUTED, anchor="w"
        )
        self.progress_label.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 10))

        foot = ctk.CTkFrame(self, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", padx=18, pady=(4, 14))

        self.recheck_btn = ctk.CTkButton(
            foot,
            text="Kiểm tra lại",
            width=100,
            height=34,
            font=("Segoe UI", 11),
            fg_color="#21262D",
            hover_color="#30363D",
            command=self._start_check,
        )
        self.recheck_btn.pack(side="left")

        self.apply_btn = ctk.CTkButton(
            foot,
            text="⬇ Cập nhật & Khởi động lại",
            width=190,
            height=34,
            font=("Segoe UI", 11.5, "bold"),
            fg_color=ACCENT_GREEN,
            hover_color=ACCENT_GREEN_HOVER,
            state="disabled",
            command=self._start_apply,
        )
        self.apply_btn.pack(side="right")

        ctk.CTkButton(
            foot,
            text="Đóng",
            width=68,
            height=34,
            font=("Segoe UI", 11),
            fg_color="transparent",
            hover_color="#21262D",
            text_color=FG_MUTED,
            command=self.destroy,
        ).pack(side="right", padx=(0, 6))

    def _set_notes(self, text: str) -> None:
        self.notes_box.configure(state="normal")
        self.notes_box.delete("1.0", "end")
        self.notes_box.insert("1.0", text)
        self.notes_box.configure(state="disabled")

    def _start_check(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.recheck_btn.configure(state="disabled")
        self.apply_btn.configure(state="disabled")
        self.info_label.configure(text="Đang kiểm tra nguồn cập nhật...", text_color="#58A6FF")
        self.progress_bar.set(0.0)
        self.progress_label.configure(text="")

        def _work() -> None:
            cur = read_local_release_version(self.install_root)
            sources = resolve_update_sources(self.install_root, custom_source=self.custom_source)
            res = check_for_updates(cur, sources)
            self.after(0, lambda: self._on_check_done(res))

        threading.Thread(target=_work, daemon=True).start()

    def _on_check_done(self, res: UpdateCheckResult) -> None:
        self._busy = False
        if not self.winfo_exists():
            return
        self.recheck_btn.configure(state="normal")
        self.check_result = res
        self._render_check_result(res)

    def _render_check_result(self, res: UpdateCheckResult) -> None:
        if res.error:
            self.info_label.configure(text="Không thể kết nối nguồn cập nhật", text_color="#D29922")
            self._set_notes(
                f"Chi tiết: {res.error}\n\n"
                "Mẹo: Bạn có thể cấu hình đường dẫn LAN/SMB hoặc URL phát hành riêng trong mục '⚙ API'."
            )
            self.apply_btn.configure(state="disabled")
            return

        if not res.available:
            self.info_label.configure(text=f"✅ Bạn đang dùng phiên bản mới nhất (v{res.current_version})", text_color="#3FB950")
            self._set_notes(res.notes or "Không có bản phát hành mới hơn.")
            self.apply_btn.configure(state="disabled")
            return

        pkg = res.preferred_package
        if res.delta_package is not None:
            pkg_desc = (
                f"Gói Delta (.mpdelta): {_fmt_bytes(res.delta_package.size)} "
                f"({res.delta_package.changed_files} tệp thay đổi, tự fallback Full nếu cần)"
            )
        elif res.full_package is not None:
            pkg_desc = f"Gói đầy đủ (.mpupdate): {_fmt_bytes(res.full_package.size)}"
        else:
            pkg_desc = "Không có tệp cài đặt trong latest.json"

        self.info_label.configure(
            text=f"🚀 Có bản mới: v{res.current_version} → v{res.latest_version}", text_color="#3FB950"
        )
        src_name = res.source.name if res.source else ""
        self._set_notes(f"Nguồn: {src_name}\n{pkg_desc}\n\nGhi chú phát hành:\n{res.notes or '(không có)'}")
        self.apply_btn.configure(state="normal" if pkg is not None else "disabled")

    def _start_apply(self) -> None:
        if self._busy or not self.check_result or not self.check_result.available:
            return
        self._busy = True
        self.recheck_btn.configure(state="disabled")
        self.apply_btn.configure(state="disabled", text="⏳ Đang cập nhật...")

        def _on_prog(msg: str, frac: float) -> None:
            if self.winfo_exists():
                self.after(0, lambda m=msg, f=frac: self._update_progress(m, f))

        def _work() -> None:
            engine = DeltaUpdateEngine(self.install_root)
            result = engine.apply_update(self.check_result, on_progress=_on_prog)
            self.after(0, lambda: self._on_apply_done(result))

        threading.Thread(target=_work, daemon=True).start()

    def _update_progress(self, msg: str, frac: float) -> None:
        if not self.winfo_exists():
            return
        self.progress_bar.set(max(0.0, min(1.0, frac)))
        self.progress_label.configure(text=msg)

    def _on_apply_done(self, result) -> None:
        self._busy = False
        if not self.winfo_exists():
            return
        if result.success:
            self.progress_bar.set(1.0)
            self.progress_label.configure(text=result.message, text_color="#3FB950")
            self.info_label.configure(text="✅ Cập nhật xong! Đang khởi động lại...", text_color="#3FB950")
            self.after(700, lambda: spawn_relaunch_and_exit(self.install_root, cleanup_callback=self.on_before_relaunch))
        else:
            self.recheck_btn.configure(state="normal")
            self.apply_btn.configure(state="normal", text="⬇ Thử lại")
            self.progress_label.configure(text=result.message, text_color="#F85149")
