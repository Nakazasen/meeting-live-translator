# SPEC — AI Live Interpreter (`meeting-live-translator`)

> **Repository:** https://github.com/Nakazasen/meeting-live-translator  
> **Release Baseline:** `v1.1.0` (Windows 10/11 Desktop · Python 3.13 · CustomTkinter)

---

## 1. Bối cảnh & Mục tiêu

Xây dựng ứng dụng desktop nhẹ, nổi trên màn hình (**Always-on-Top**) cho Windows 10/11 để:
- Đọc phụ đề trực tiếp từ cuộc họp **Microsoft Teams** (`Live Captions` kèm tên người nói) hoặc thu trực tiếp **Loa hệ thống** / **Micro** mà không cần cài virtual audio driver.
- Dịch sống 2 chiều (**Nhật ↔ Việt**, **Anh ↔ Việt**) theo thời gian thực với độ trễ thấp, giao diện công thái học chống mỏi mắt, và tự động ghi biên bản song ngữ (`.md` + `.jsonl`).
- Cung cấp chế độ **Zero-API (`Copilot Auto-Paste`)** gửi gom phụ đề trực tiếp sang **Microsoft Copilot App** hoặc **Teams Copilot panel** cho môi trường doanh nghiệp không cho phép gọi LLM API bên ngoài.
- Hỗ trợ cơ chế cập nhật vi phân **CAS Delta Auto-Update (`.mpdelta` / `.mpupdate`)** tương thích cả GitHub Releases lẫn LAN SMB/HTTP.

---

## 2. Kiến trúc & Phân rã Mô-đun

| Thành phần | Đường dẫn | Vai trò |
|---|---|---|
| Entrypoints | `main.py`, `run_live_translator.pyw`, `run_live_mic.pyw` | Khởi chạy app (`.pyw` không hiện console; `run_live_mic.pyw` vào thẳng Mic sống) |
| Trình khởi chạy Delta | `launcher.py`, `LiveInterpreter_Launcher.spec`, `LiveInterpreter.spec` | Zero-Tkinter launcher (Win32 splash thuần), Win32 Named Mutex, tự đồng bộ nguyên tử và chuyển giao phiên bản |
| Lưu trữ cấu hình | `core/settings_store.py` | Lưu cấu hình & API key ngoài Git tại `%LOCALAPPDATA%\LiveMeetingInterpreter\config.json`, mã hóa bằng **Windows DPAPI** (`CryptProtectData` / `CryptUnprotectData`) |
| Thu phụ đề Teams | `core/teams_caption_reader.py` | Đọc `GroupControl(Name="Live Captions")` qua Windows UI Automation (không giới hạn độ sâu WebView2), tách draft/commit và nhận diện người nói |
| Thu âm WASAPI thuần | `core/wasapi_capture.py` | Capture Windows COM WASAPI (`ole32.dll` qua `ctypes`) cho cả `system_loopback` và `microphone`, không phụ thuộc thư viện nhị phân ngoài |
| Nhận dạng giọng nói (STT) | `core/wasapi_whisper_reader.py` | Groq `whisper-large-v3-turbo` (`verbose_json`) hoặc `faster-whisper` cục bộ; tự hiệu chuẩn độ ồn nền phòng 1 giây & lọc ảo giác khi im lặng |
| Bộ định tuyến dịch thuật | `core/translator.py`, `core/glossary.py` | Đổi nóng đa nhà cung cấp (Custom OpenAI-Compatible, 6 model NVIDIA NIM nhanh, Groq), tự failover khi lỗi/rate-limit, tách prompt `general` vs `meeting` & hỗ trợ `glossary.json` cục bộ |
| Cầu nối Copilot 0-API | `core/copilot_bridge.py` | Tự tìm khung nhập `m365-chat-editor-target-element` (Copilot App / Teams Copilot), kiểm tra bận & người dùng đang gõ, dán Unicode qua Clipboard + `Ctrl+V` + `InvokePattern` nút Send rồi khôi phục cửa sổ & Clipboard |
| Biên bản song ngữ | `core/transcript_logger.py` | Ghi thời gian thực `.md` và `.jsonl` (tách đúng nhãn ngôn ngữ đích `VI` / `JP`) |
| Cập nhật Delta CAS | `core/updater.py`, `scripts/build_delta_release.py`, `release.json`, `update_sources.default.json` | Đóng gói & cài đặt `.mpdelta` / `.mpupdate`, NTFS hardlink staging, `unlink` trước khi ghi đè, xác minh SHA-256 1 lần, fail-closed full fallback, chống Zip-Slip |
| Giao diện Desktop | `ui/app_state.py`, `ui/main_window.py`, `ui/settings_dialog.py`, `ui/update_dialog.py` | Dark theme công thái học, gom câu theo người nói, tách font `Segoe UI` (VI) / `Meiryo UI` (JP), Side Panel ↔ Bottom Ribbon (`Ctrl+B`), Zen Mode (`Ctrl+H`), nút **`Copilot`** chuyên dụng trên thanh công cụ, **`⚙ API`**, **`🔄`** Update |
| Kiểm thử | `tests/test_delta_updater.py`, `tests/test_copilot_bridge.py` | Kiểm thử đơn vị & tích hợp cho CAS Delta Updater, rollback/failover và Copilot Bridge |

---

## 3. Đã kiểm chứng `[VERIFIED]`

- `[VERIFIED]` **Thu âm WASAPI Loopback & Mic thuần `ctypes`/`ole32.dll`:** Đọc trực tiếp luồng PCM Windows 11 không cần virtual cable hay `pyaudiowpatch` (`72 chunks / 23,040 bytes` trong 1 giây test trực tiếp).
- `[VERIFIED]` **Đọc phụ đề Microsoft Teams bằng UIA:** Tìm ổn định `GroupControl(Name="Live Captions")` xuyên cây WebView2 sâu trên Windows 11 (0% CPU audio).
- `[VERIFIED]` **Khử ảo giác Whisper khi im lặng:** Loại bỏ `prompt` mồi của Whisper, bật `verbose_json` với ngưỡng `no_speech_prob > 0.55`, `avg_logprob < -0.95`, `compression_ratio > 2.2` và ngưỡng ồn nền tự thích nghi 1 giây (`max(0.026, noise_floor * 2.8)`) → **0 câu ảo** trong thử nghiệm im lặng phòng thực tế.
- `[VERIFIED]` **6 model NVIDIA NIM + Groq + OpenAI-Compatible đo tốc độ thực tế:** Các model NVIDIA NIM được tuyển chọn (`nemotron-3-ultra-550b-a55b`, `nemotron-3.5-super-vl-120b-a12b`, `qwen4-35b-a3b`, `nemotron-3-nano-omni-30b-a3b-reasoning`, `nemotron-3.5-lightning-30b-a3b`, `poolside/laguna-xs-2.1`) đều phản hồi `< 1s` warm; hỗ trợ `reasoning_effort="off"` cho endpoint OpenAI-Compatible chạy DeepSeek reasoning models.
- `[VERIFIED]` **Copilot Auto-Paste 0-API:** Phát hiện khung nhập `m365-chat-editor-target-element` trong `~2.0s` (bỏ qua cửa sổ trình duyệt không liên quan), tự chờ khi Copilot đang trả lời hoặc người dùng đang gõ (`GetLastInputInfo`), dán + bấm Send tự động và khôi phục cửa sổ/Clipboard.
- `[VERIFIED]` **Bộ kiểm thử tự động & rà soát bảo mật:** `pytest` đạt **8/8 pass** (`tests/test_delta_updater.py`, `tests/test_copilot_bridge.py`); rà soát toàn repo đạt **0 lộ khóa API / bí mật / thông tin nhạy cảm**.

---

## 4. Quyết định kiến trúc đã chốt `[DECISION]`

- `[DECISION]` **Lưu khóa API cục bộ bằng Windows DPAPI ngoài Git:** Mọi khóa lưu tại `%LOCALAPPDATA%\LiveMeetingInterpreter\config.json` được mã hóa theo user Windows hiện tại; repo công khai hoàn toàn sạch khóa và hỗ trợ nhập trực tiếp qua hộp thoại **`⚙ API`**.
- `[DECISION]` **Không dùng `.vbs` / `wscript.exe` / thư mục `Startup`:** Dùng thuần `pythonw.exe` + `.pyw`, và cấu hình `upx=False`, `noarchive=True` trong PyInstaller `.spec` để an toàn với EDR doanh nghiệp và đạt tỷ lệ nén delta tối ưu.
- `[DECISION]` **Tách font hiển thị theo ngôn ngữ nguồn:** Tách `orig_vi` (`Segoe UI`) và `orig_ja` (`Meiryo UI`) để tránh vỡ dấu tiếng Việt trên dòng văn bản gốc.
- `[DECISION]` **Chống race condition chuyển tab nguồn:** Dùng `_reader_lock`, bộ đếm thế hệ `_reader_gen` và cập nhật `source_mode` đồng bộ ngay trên UI thread khi người dùng bấm chuyển nhanh giữa `Teams` / `Loa` / `Mic sống` / `Offline`.
- `[DECISION]` **Đưa nút `Copilot` nổi trực tiếp trên thanh công cụ chính:** Cho phép bật/tắt nhanh chế độ không API chỉ với 1 bấm kèm thanh điều khiển thu gọn (chu kỳ gửi, chọn target, nút gửi ngay).

---

## 5. Lối cụt đã loại trừ `[DEAD-END]`

- `[DEAD-END]` **Dùng UIA `ValuePattern.SetValue` trên Microsoft Copilot:** Trình soạn thảo React/Lexical của M365 Copilot âm thầm bỏ qua `SetValue` (không ném lỗi nhưng không nhận text). **Giải pháp bắt buộc:** `SetFocus()` + ghi Unicode vào Clipboard + `Ctrl+V` + `InvokePattern` nút `Send`, sau đó khôi phục cửa sổ trước đó và Clipboard.
- `[DEAD-END]` **Giới hạn `searchDepth=14` khi tìm Teams `Live Captions`:** Cây WebView2 của Microsoft Teams mới lồng sâu hơn 14 tầng nên tìm hụt. Phải bỏ giới hạn `searchDepth` trên đúng cửa sổ Teams.
- `[DEAD-END]` **Quét UIA toàn bộ mọi cửa sổ trình duyệt để tìm Copilot:** Gây treo 20–30 giây khi mở nhiều tab Edge/Chrome. Phải lọc trước theo tiêu đề/tiến trình chứa Copilot hoặc Teams.
- `[DEAD-END]` **Truyền `prompt` chứa thuật ngữ dài vào Whisper STT:** Gây ảo giác phát ra danh từ/tên riêng mỗi khi phòng im lặng. Phải để trống `prompt` STT và chỉ đặt từ điển chuyên ngành ở bước LLM dịch thuật (`core/glossary.py`).
- `[DEAD-END]` **Dùng `reasoning_effort="none"` trên OpenAI-Compatible DeepSeek endpoint:** Bị từ chối HTTP 400; giá trị hợp lệ là `"off"`.
- `[DEAD-END]` **Dùng `Start-Process -WindowStyle Hidden` để khởi chạy cửa sổ Tkinter đầu tiên:** Windows áp cờ ẩn lên chính cửa sổ GUI chính của `pythonw.exe`. Phải chạy bằng `pythonw.exe` bình thường (hoặc `ShellExecuteEx` với `SW_SHOWNOACTIVATE`).

---

## 6. Bước tiếp theo (Next Actions)

1. **Đóng gói & phát hành bản `.exe` đầu tiên (tùy chọn):** Chạy `pyinstaller --clean -y LiveInterpreter_Launcher.spec` và `LiveInterpreter.spec`, đóng gói qua `scripts/build_delta_release.py` và tải tài sản lên GitHub Releases (`v1.1.0`) để kiểm thử end-to-end nút **`🔄`** Delta Update từ máy sạch.
2. **UI quản lý `glossary.json` trong app (tùy chọn):** Thêm tab/hộp thoại chỉnh sửa từ điển chuyên ngành trực tiếp trên giao diện thay vì sửa file JSON thủ công.
3. **Bổ sung unit test cho `teams_caption_reader` & `wasapi_whisper_reader`:** Viết test mock cho bộ lọc ảo giác Whisper (`verbose_json`) và máy trạng thái draft/commit của Teams captions.
