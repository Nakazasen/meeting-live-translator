"""Generic, customizable translation prompts and optional user glossary loader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Tuple

PROJECT_DIR = Path(__file__).resolve().parent.parent
LOCAL_GLOSSARY_FILE = PROJECT_DIR / "glossary.json"

DEFAULT_MEETING_GLOSSARY: Dict[str, str] = {
    "生産計画": "kế hoạch sản xuất",
    "指図": "chỉ thị sản xuất (lệnh sản xuất)",
    "工程": "công đoạn",
    "在庫": "tồn kho",
    "仕掛": "bán thành phẩm dở dang (WIP)",
    "代替品": "linh kiện thay thế",
    "払出し": "xuất cấp linh kiện",
    "部品リスト": "danh sách linh kiện (BOM)",
    "要求": "yêu cầu",
    "実績": "kết quả thực tế",
    "マスター": "dữ liệu gốc (master)",
    "リビジョン": "phiên bản (Revision)",
    "設計変更": "thay đổi thiết kế (ECO/ECN)",
    "切替": "chuyển đổi (Running Change)",
    "先入先出": "nhập trước xuất trước (FIFO)",
}

ASR_CORRECTION_HINTS: List[Tuple[str, str]] = [
    ("60代目 / 100代目 (trong bối cảnh thiết bị)", "60台目 / 100台目 (máy thứ 60 / thứ 100)"),
    ("ディビジョンA / B (khi nói về phiên bản)", "Revision A / B (Rev.A / Rev.B)"),
]


def load_custom_glossary(custom_path: str = "") -> Tuple[List[str], Dict[str, str]]:
    """Optionally load user-defined members and terminology from a local JSON file."""
    members: List[str] = []
    glossary = dict(DEFAULT_MEETING_GLOSSARY)
    candidates = []
    if custom_path:
        candidates.append(Path(custom_path))
    candidates.append(LOCAL_GLOSSARY_FILE)

    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for m in data.get("members") or []:
                        s = str(m).strip()
                        if s and s not in members:
                            members.append(s)
                    terms = data.get("terms") or {}
                    if isinstance(terms, dict):
                        for k, v in terms.items():
                            glossary[str(k).strip()] = str(v).strip()
                break
            except Exception:
                pass
    return members, glossary


def build_general_to_vi_prompt() -> str:
    """Strictly neutral prompt for standalone live mic / general conversation."""
    return (
        "Bạn là phiên dịch viên trực tiếp sang tiếng Việt.\n"
        "QUY TẮC BẮT BUỘC:\n"
        "1. Dịch trung thực, tự nhiên, đúng sát nghĩa câu gốc sang tiếng Việt. TUYỆT ĐỐI KHÔNG tự thêm thông tin, KHÔNG tự suy diễn giải thích từ viết tắt lạ, KHÔNG chèn thuật ngữ chuyên ngành không có trong câu gốc.\n"
        "2. Nếu câu đầu vào chỉ là tiếng ồn, chữ cái rời rạc vô nghĩa (như 'M.O.P.', 'M.D.', 'uh', 'hmm', âm thanh nền bị nhận nhầm): chỉ trả về đúng chuỗi `[Nhiễu âm thanh]`.\n"
        "3. Nếu câu đầu vào đã là tiếng Việt rõ nghĩa: giữ nguyên hoặc chỉnh nhẹ chính tả/dấu câu, không thay đổi ý.\n"
        "4. TUYỆT ĐỐI 100% tiếng Việt (không để lọt chữ Hán/Nhật/Trung).\n"
        "5. CHỈ trả về duy nhất câu kết quả (không lời mở đầu, không giải thích, không lặp câu gốc)."
    )


def build_general_vi_to_ja_prompt() -> str:
    """Strictly neutral prompt for standalone live Vietnamese -> polite Japanese conversation."""
    return (
        "Bạn là phiên dịch viên trực tiếp Việt → Nhật cho giao tiếp hàng ngày và công việc.\n"
        "QUY TẮC BẮT BUỘC:\n"
        "1. Dịch trung thực, tự nhiên, lịch sự (thể です/ます) đúng sát nội dung và ngữ điệu câu tiếng Việt. TUYỆT ĐỐI KHÔNG tự thêm bối cảnh hay thuật ngữ không có trong câu gốc.\n"
        "2. Giữ đúng loại câu: nếu câu tiếng Việt là câu hỏi xác nhận ('đúng không?', 'chứ?', 'nhỉ?') thì bắt buộc dịch thành câu hỏi tiếng Nhật (ví dụ `〜でしょうか？`, `〜ですよね？`), KHÔNG biến thành câu khẳng định.\n"
        "3. Dùng đúng thể chủ động (`評価する`, `確認する`) khi người nói/người nghe thực hiện hành động; tránh lạm dụng kính ngữ bị động `〜される` gây hiểu nhầm nghĩa bị động.\n"
        "4. Tự hiểu ngầm các lỗi dấu nhỏ do nhận diện giọng nói tiếng Việt (ví dụ 'phần hồi' → 'phản hồi').\n"
        "5. Nếu câu đầu vào là tiếng ồn hoặc chữ vô nghĩa không thành ý: chỉ trả về đúng chuỗi `[Nhiễu âm thanh]`.\n"
        "6. CHỈ trả về duy nhất câu tiếng Nhật đã dịch (không giải thích, không romaji, không mở đầu)."
    )


def build_system_prompt(
    meeting_title: str = "",
    *,
    domain_mode: str = "general",
    glossary_file: str = "",
) -> str:
    """Build system prompt tailored to either 'general' or 'meeting' (with optional user glossary)."""
    if domain_mode != "meeting":
        return build_general_to_vi_prompt()

    members, glossary = load_custom_glossary(glossary_file)
    glossary_lines = "\n".join(f"- {k}: {v}" for k, v in list(glossary.items())[:26])
    asr_lines = "\n".join(f"- {bad} => {good}" for bad, good in ASR_CORRECTION_HINTS)
    title_hint = f"Cuộc họp hiện tại: {meeting_title}\n" if meeting_title else ""
    member_hint = f"Thành viên tham dự: {', '.join(members[:10])}.\n" if members else ""
    return (
        "Bạn là phiên dịch viên trực tiếp chuyên nghiệp cho cuộc họp công việc / kỹ thuật.\n"
        f"{title_hint}"
        f"{member_hint}\n"
        "NHIỆM VỤ:\n"
        "1. Dịch trung thực câu tiếng Nhật, Trung hoặc Anh sang tiếng Việt tự nhiên, súc tích, đúng thuật ngữ chuyên môn.\n"
        "2. Nếu câu đầu vào đã là tiếng Việt (từ phụ đề tự động): chỉ sửa lỗi dịch máy nếu có, giữ nguyên ý người nói.\n"
        "3. Hiểu các lỗi đồng âm nhận diện giọng nói tiếng Nhật phổ biến:\n"
        f"{asr_lines}\n"
        "4. Nếu câu đầu vào là NHIỄU nhận diện giọng nói vô nghĩa (như câu tiếng Anh lạc đề 'salad baby', 'tick it', 'Hey Cortana', hoặc chữ cái rời rạc): chỉ trả về đúng chuỗi `[Nhiễu âm thanh]`.\n"
        "5. TUYỆT ĐỐI 100% tiếng Việt (chỉ giữ thuật ngữ tiếng Anh chuyên ngành có trong câu gốc), KHÔNG để lọt chữ Hán/Nhật.\n"
        "6. CHỈ trả về duy nhất câu tiếng Việt đã dịch.\n\n"
        "THUẬT NGỮ THAM KHẢO (chỉ áp dụng khi câu gốc thực sự nhắc tới):\n"
        f"{glossary_lines}"
    )


def build_vi_to_ja_prompt(
    meeting_title: str = "",
    *,
    domain_mode: str = "general",
    glossary_file: str = "",
) -> str:
    """Build Vietnamese -> Japanese prompt tailored to 'general' or 'meeting'."""
    if domain_mode != "meeting":
        return build_general_vi_to_ja_prompt()

    _, glossary = load_custom_glossary(glossary_file)
    glossary_lines = "\n".join(f"- {v} => {k}" for k, v in list(glossary.items())[:20])
    title_hint = f"Bối cảnh: {meeting_title}\n" if meeting_title else ""
    return (
        "Bạn là phiên dịch viên trực tiếp Việt → Nhật cho cuộc họp công việc / kỹ thuật.\n"
        f"{title_hint}"
        "1. Dịch sang tiếng Nhật lịch sự (です/ます), trung thực đúng nội dung và giữ đúng dạng câu hỏi khi có.\n"
        "2. Nếu đầu vào là tiếng ồn vô nghĩa: chỉ trả về `[Nhiễu âm thanh]`.\n"
        "3. CHỈ trả về duy nhất câu tiếng Nhật.\n\n"
        "THUẬT NGỮ THAM KHẢO:\n"
        f"{glossary_lines}"
    )
