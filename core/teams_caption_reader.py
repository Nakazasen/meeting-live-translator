"""Windows UI Automation reader for Microsoft Teams Live Captions (0% audio CPU, speaker-aware)."""

from __future__ import annotations

from dataclasses import dataclass
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple


@dataclass
class CaptionCommitEvent:
    uid: str
    speaker: str
    text: str
    timestamp: str
    is_update: bool = False


@dataclass
class _TrackedUtterance:
    uid: str
    speaker: str
    text: str
    last_changed: float
    committed_text: str = ""
    committed_once: bool = False


_SENTENCE_END_RE = re.compile(r"[。．.!?！？]$")
_UI_NOISE_TEXTS = {
    "live captions",
    "give live captions feedback thumb up",
    "give live captions feedback thumb down",
    "live caption, caption settings",
    "live caption, open captions in new window",
    "hide live captions",
    "caption settings",
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _is_prefix_continuation(old_text: str, new_text: str) -> bool:
    """Return True if new_text looks like an ongoing ASR update/extension of old_text."""
    a = _norm(old_text)
    b = _norm(new_text)
    if not a or not b:
        return False
    if a == b:
        return True
    if b.startswith(a) or a.startswith(b):
        return True
    # Teams ASR sometimes revises the last few chars while keeping the opening prefix
    prefix_len = min(len(a), len(b), 18)
    if prefix_len >= 6:
        common = 0
        for ca, cb in zip(a[:prefix_len], b[:prefix_len]):
            if ca == cb:
                common += 1
            else:
                break
        if common >= max(6, int(prefix_len * 0.72)):
            return True
    return False


def _extract_caption_pairs(lc_control) -> List[Tuple[str, str]]:
    """Extract ordered (speaker, text) pairs from Teams Live Captions UIA subtree."""
    pairs: List[Tuple[str, str]] = []
    flat_texts: List[str] = []

    def walk(ctrl, depth: int = 0) -> None:
        if depth > 12:
            return
        ctype = ctrl.ControlTypeName
        if ctype == "ButtonControl":
            return
        children = ctrl.GetChildren()
        # Pattern 1: Group container holding exactly [Speaker TextControl, Utterance TextControl]
        if ctype in ("GroupControl", "ListItemControl") and children:
            direct_texts = [
                _norm(ch.Name)
                for ch in children
                if ch.ControlTypeName == "TextControl" and _norm(ch.Name)
            ]
            if len(direct_texts) == 2 and direct_texts[0].lower() not in _UI_NOISE_TEXTS:
                pairs.append((direct_texts[0], direct_texts[1]))
                return
        if ctype == "TextControl":
            t = _norm(ctrl.Name)
            if t and t.lower() not in _UI_NOISE_TEXTS:
                flat_texts.append(t)
            return
        for ch in children:
            walk(ch, depth + 1)

    walk(lc_control, 0)

    # Fallback / supplement if Teams rendered flat alternating [speaker, text] nodes
    if not pairs and len(flat_texts) >= 2:
        for i in range(0, len(flat_texts) - 1, 2):
            pairs.append((flat_texts[i], flat_texts[i + 1]))
    elif flat_texts and len(flat_texts) >= 2:
        # Sometimes only some rows are wrapped in GroupControl and others are flat siblings
        for i in range(0, len(flat_texts) - 1, 2):
            cand = (flat_texts[i], flat_texts[i + 1])
            if cand not in pairs:
                pairs.append(cand)

    return pairs


def find_teams_captions_control(auto):
    """Locate the active Microsoft Teams window (or popped-out captions window) containing Live Captions."""
    root = auto.GetRootControl()
    candidates = []
    for win in root.GetChildren():
        try:
            title = (win.Name or "").strip()
            if not title:
                continue
            low = title.lower()
            if "microsoft teams" in low or "live captions" in low or "phụ đề trực tiếp" in low:
                candidates.append((win, title))
        except Exception:
            continue

    # Prefer meeting windows (non-Chat, or popped-out Captions window)
    candidates.sort(key=lambda x: (0 if ("captions" in x[1].lower() or not x[1].startswith("Chat |")) else 1))

    for win, title in candidates:
        try:
            lc = win.GroupControl(Name="Live Captions")
            if lc.Exists(1.5, 0):
                return win, lc, title
        except Exception:
            continue
    return None, None, ""


class TeamsCaptionReader:
    """Background poller that converts live Teams UIA captions into clean draft + committed events."""

    def __init__(
        self,
        on_commit: Callable[[CaptionCommitEvent], None],
        on_draft: Callable[[str, str], None],
        on_status: Callable[[str, str], None],
        *,
        poll_interval: float = 0.45,
        settle_seconds: float = 1.25,
        initial_backfill: int = 5,
    ) -> None:
        self.on_commit = on_commit
        self.on_draft = on_draft
        self.on_status = on_status
        self.poll_interval = poll_interval
        self.settle_seconds = settle_seconds
        self.initial_backfill = initial_backfill

        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tracked: List[_TrackedUtterance] = []
        self._seen_old_fingerprints: set[str] = set()
        self._bootstrapped = False
        self._uid_counter = 0
        self._last_draft_emitted: Tuple[str, str] = ("", "")
        self.meeting_title: str = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="TeamsCaptionReader", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause_event.set()
        else:
            self._pause_event.clear()

    def _next_uid(self) -> str:
        self._uid_counter += 1
        return f"tc_{self._uid_counter:05d}"

    @staticmethod
    def _fp(speaker: str, text: str) -> str:
        return f"{_norm(speaker)}||{_norm(text)}"

    def _process_snapshot(self, pairs: List[Tuple[str, str]], now_ts: float) -> None:
        if not pairs:
            return

        # First snapshot: skip ancient history above initial_backfill, ingest last N utterances cleanly
        if not self._bootstrapped:
            self._bootstrapped = True
            cutoff = max(0, len(pairs) - self.initial_backfill)
            for sp, tx in pairs[:cutoff]:
                self._seen_old_fingerprints.add(self._fp(sp, tx))
            recent = pairs[cutoff:]
            for idx, (sp, tx) in enumerate(recent):
                item = _TrackedUtterance(
                    uid=self._next_uid(),
                    speaker=sp,
                    text=tx,
                    last_changed=now_ts - (self.settle_seconds + 0.5 if idx < len(recent) - 1 else 0.0),
                )
                self._tracked.append(item)
                if idx < len(recent) - 1:
                    self._emit_commit(item, is_update=False)
                else:
                    self._emit_draft(sp, tx)
            return

        # Filter out ancient skipped rows still lingering at top of Teams buffer
        active_pairs = [
            (sp, tx)
            for sp, tx in pairs
            if self._fp(sp, tx) not in self._seen_old_fingerprints
        ]
        if not active_pairs:
            return

        # Align active_pairs against tail of self._tracked
        matched_indices: List[int] = []
        search_start = max(0, len(self._tracked) - len(active_pairs) - 6)

        for p_idx, (sp, tx) in enumerate(active_pairs):
            found_idx: Optional[int] = None
            is_last_pair = p_idx == len(active_pairs) - 1
            for t_idx in range(search_start, len(self._tracked)):
                tr = self._tracked[t_idx]
                if tr.speaker != sp:
                    continue
                if _norm(tr.text) == _norm(tx):
                    found_idx = t_idx
                    break
                if _is_prefix_continuation(tr.text, tx):
                    # Avoid merging a brand-new identical short reply with an already older closed utterance
                    if is_last_pair or t_idx >= len(self._tracked) - 3:
                        found_idx = t_idx
                        break

            if found_idx is not None:
                tr = self._tracked[found_idx]
                if _norm(tr.text) != _norm(tx):
                    tr.text = tx
                    tr.last_changed = now_ts
                search_start = found_idx + 1
                matched_indices.append(found_idx)
            else:
                new_item = _TrackedUtterance(
                    uid=self._next_uid(),
                    speaker=sp,
                    text=tx,
                    last_changed=now_ts,
                )
                self._tracked.append(new_item)
                new_idx = len(self._tracked) - 1
                search_start = new_idx + 1
                matched_indices.append(new_idx)

        # Keep bounded memory
        if len(self._tracked) > 120:
            dropped = self._tracked[:-80]
            for d in dropped:
                self._seen_old_fingerprints.add(self._fp(d.speaker, d.text))
            self._tracked = self._tracked[-80:]

        # Commit any utterance that is no longer the trailing active line, or has settled
        last_idx = len(self._tracked) - 1
        for idx, item in enumerate(self._tracked):
            age = now_ts - item.last_changed
            is_trailing = idx == last_idx
            ended_sentence = bool(_SENTENCE_END_RE.search(_norm(item.text)))

            if is_trailing:
                self._emit_draft(item.speaker, item.text)

            should_commit = False
            if not is_trailing:
                # A newer utterance already started below this one -> finalize immediately
                should_commit = True
            else:
                if age >= self.settle_seconds:
                    should_commit = True
                elif ended_sentence and len(_norm(item.text)) >= 14 and age >= 0.65:
                    should_commit = True

            if should_commit:
                if not item.committed_once:
                    self._emit_commit(item, is_update=False)
                else:
                    # Update in-place only if Teams meaningfully extended or revised the committed line
                    cur = _norm(item.text)
                    prev = _norm(item.committed_text)
                    if cur != prev and (len(cur) - len(prev) >= 8 or not cur.startswith(prev)):
                        self._emit_commit(item, is_update=True)

    def _emit_draft(self, speaker: str, text: str) -> None:
        key = (speaker, _norm(text))
        if key != self._last_draft_emitted:
            self._last_draft_emitted = key
            self.on_draft(speaker, text)

    def _emit_commit(self, item: _TrackedUtterance, is_update: bool) -> None:
        item.committed_once = True
        item.committed_text = item.text
        evt = CaptionCommitEvent(
            uid=item.uid,
            speaker=item.speaker,
            text=item.text,
            timestamp=time.strftime("%H:%M:%S"),
            is_update=is_update,
        )
        self.on_commit(evt)

    def _run_loop(self) -> None:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            self.on_status("searching", "Đang tìm phụ đề trực tiếp (Live Captions) trên Microsoft Teams...")
            cached_lc = None
            last_status = ""

            while not self._stop_event.is_set():
                if self._pause_event.is_set():
                    time.sleep(0.25)
                    continue

                try:
                    pairs: List[Tuple[str, str]] = []
                    if cached_lc is not None:
                        try:
                            if cached_lc.Exists(0.15, 0):
                                pairs = _extract_caption_pairs(cached_lc)
                            else:
                                cached_lc = None
                        except Exception:
                            cached_lc = None

                    if cached_lc is None:
                        win, lc, title = find_teams_captions_control(auto)
                        if lc is not None:
                            cached_lc = lc
                            self.meeting_title = title.split("|")[0].strip() if "|" in title else title
                            msg = f"Đang kết nối Teams: {self.meeting_title}"
                            if msg != last_status:
                                last_status = msg
                                self.on_status("connected", msg)
                            pairs = _extract_caption_pairs(cached_lc)
                        else:
                            msg = "Chưa thấy khung Live Captions trong Teams (hãy bật Captions trong Teams)"
                            if msg != last_status:
                                last_status = msg
                                self.on_status("waiting", msg)
                            time.sleep(1.2)
                            continue

                    if pairs:
                        self._process_snapshot(pairs, time.monotonic())
                except Exception as exc:
                    cached_lc = None
                    msg = f"Đang kết nối lại Teams UIA ({type(exc).__name__})..."
                    if msg != last_status:
                        last_status = msg
                        self.on_status("reconnecting", msg)
                    time.sleep(1.0)
                    continue

                time.sleep(self.poll_interval)
