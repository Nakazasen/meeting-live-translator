"""Entry point for Meeting Live Translator (GUI + headless smoke-test mode)."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))


def run_smoke_test(max_items: int = 3) -> int:
    """Headless verification: read real live Teams captions, translate via NVIDIA NIM, write log."""
    import uiautomation as auto

    from core.teams_caption_reader import _extract_caption_pairs, find_teams_captions_control
    from core.transcript_logger import TranscriptLogger
    from core.translator import LiveTranslatorEngine

    print("[SMOKE] Locating Teams Live Captions window...", flush=True)
    win, lc, title = find_teams_captions_control(auto)
    if lc is None:
        print("[SMOKE] FAIL: Live Captions control not found in Microsoft Teams.", flush=True)
        return 2
    print(f"[SMOKE] Connected: {title}", flush=True)
    pairs = _extract_caption_pairs(lc)
    print(f"[SMOKE] Extracted {len(pairs)} live caption rows.", flush=True)
    if not pairs:
        print("[SMOKE] WARN: No caption rows present right now.", flush=True)
        return 0

    translator = LiveTranslatorEngine(meeting_title=title.split("|")[0].strip())
    logger = TranscriptLogger(PROJECT_DIR / "transcripts", meeting_title="smoke_test")
    sample = pairs[-max_items:]
    for idx, (sp, tx) in enumerate(sample, 1):
        res = translator.translate(sp, tx)
        print(f"--- Row {idx} [{sp}] ({res.model}, {res.latency_ms}ms, noise={res.is_noise}) ---", flush=True)
        print(f"  SRC: {tx}", flush=True)
        print(f"  VI : {res.translated_text}", flush=True)
        logger.log_entry(
            {
                "id": f"smoke_{idx}",
                "time": time.strftime("%H:%M:%S"),
                "speaker": sp,
                "source_lang": res.source_lang,
                "source": tx,
                "vi": res.translated_text,
                "model": res.model,
                "latency_ms": res.latency_ms,
            }
        )
    translator.close()
    print(f"[SMOKE] PASS · Log written to: {logger.md_path}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Meeting Live Translator")
    parser.add_argument("--smoke-test", action="store_true", help="Run headless verification against active Teams meeting")
    parser.add_argument("--mic", action="store_true", help="Start directly in standalone Live Microphone (JP <-> VI) mode")
    args = parser.parse_args()

    if args.smoke_test:
        return run_smoke_test()

    from ui.main_window import LiveTranslatorWindow

    app = LiveTranslatorWindow(
        transcripts_dir=PROJECT_DIR / "transcripts",
        initial_mode="live_mic" if args.mic else "teams",
    )
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
