"""Realtime dual-format (Markdown + JSONL) transcript logger."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import threading
from typing import Dict


class TranscriptLogger:
    """Persists bilingual meeting utterances immediately so data is safe if app closes."""

    def __init__(self, base_dir: Path, meeting_title: str = "Live_Meeting") -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", meeting_title or "Live_Meeting")
        safe_title = re.sub(r"\s+", "_", safe_title).strip("_")[:48] or "Live_Meeting"
        self.stem = f"{stamp}_{safe_title}"
        self.md_path = self.base_dir / f"{self.stem}.md"
        self.jsonl_path = self.base_dir / f"{self.stem}.jsonl"
        self._lock = threading.Lock()
        self._written_ids: Dict[str, int] = {}
        self._init_files(meeting_title)

    def _init_files(self, meeting_title: str) -> None:
        header = (
            f"# Phụ đề dịch sống: {meeting_title}\n\n"
            f"- **Bắt đầu:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"- **Định dạng:** Song ngữ (Tiếng Việt + Gốc)\n\n"
            "---\n\n"
        )
        self.md_path.write_text(header, encoding="utf-8")
        self.jsonl_path.write_text("", encoding="utf-8")

    def log_entry(self, entry: Dict[str, str], is_update: bool = False) -> None:
        with self._lock:
            record = {
                "id": entry.get("id", ""),
                "time": entry.get("time", ""),
                "speaker": entry.get("speaker", ""),
                "source_lang": entry.get("source_lang", ""),
                "source": entry.get("source", ""),
                "vi": entry.get("vi", ""),
                "model": entry.get("model", ""),
                "latency_ms": entry.get("latency_ms", 0),
                "updated": is_update,
            }
            with self.jsonl_path.open("a", encoding="utf-8") as jf:
                jf.write(json.dumps(record, ensure_ascii=False) + "\n")

            tag = " *(cập nhật)*" if is_update else ""
            src = (record["source"] or "").strip()
            vi = (record["vi"] or "").strip()
            tgt_label = "JP" if entry.get("target_lang") == "ja" else "VI"
            md_block = (
                f"### [{record['time']}] {record['speaker']}{tag}\n"
                f"- **{tgt_label}:** {vi}\n"
            )
            if src and src != vi:
                md_block += f"- **Gốc ({record['source_lang'].upper()}):** {src}\n"
            md_block += "\n"
            with self.md_path.open("a", encoding="utf-8") as mf:
                mf.write(md_block)
