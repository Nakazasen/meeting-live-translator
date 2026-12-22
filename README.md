# AI Live Interpreter — Meeting & Voice Live Translator (Windows)

Ứng dụng phụ đề dịch sống nổi trên màn hình (**Always-on-Top**) dành cho Windows 10/11, hỗ trợ cả **họp trực tuyến Microsoft Teams** lẫn **giao tiếp sống 2 chiều (Nhật ↔ Việt / Anh ↔ Việt)** không cần mở bất kỳ khung họp nào.

## Tính năng chính

- **4 chế độ nguồn âm thanh / phụ đề linh hoạt:**
  1. **`Teams`**: Tự động đọc trực tiếp phụ đề sống (`Live Captions`) + **tên người nói** từ cửa sổ Microsoft Teams qua Windows UI Automation (0% CPU xử lý âm thanh, chỉ cần bật *Live Captions* trong Teams).
  2. **`Loa`**: Thu trực tiếp âm thanh loa hệ thống qua Windows WASAPI Loopback thuần `ctypes`/`ole32.dll` (không cần cài driver ảo hay `pyaudiowpatch`), gửi Cloud STT **Groq `whisper-large-v3-turbo`** (dùng cho Zoom, Google Meet, video đào tạo...).
  3. **`Mic sống`**: Thu trực tiếp từ Micro máy tính để dịch **giao tiếp mặt đối mặt 2 chiều (`JP ↔ VI`)** — tự hiệu chuẩn độ ồn nền theo phân vị `P25` (không bị khóa ngưỡng nếu nói ngay lúc mở), ngưỡng VAD nhạy cho micro laptop (`0.0075`), tự khuếch đại mềm giọng nhỏ (`_normalize_speech_pcm`, tối đa `8x`), thanh sóng âm VU trực quan và bộ lọc ảo giác đa ngôn ngữ.
  4. **`Offline`**: Dùng `faster-whisper` chạy cục bộ trên CPU làm nguồn STT dự phòng.
- **Chế độ `Copilot Auto-Paste (0 API)` — bảo mật 100% nội bộ Microsoft 365:**
  - Bấm nút **`Copilot`** ngay trên thanh công cụ trên cùng (hoặc chọn **`Copilot Auto-Paste (0 API)`** ở góc dưới phải) để không gọi bất kỳ API ngoài nào.
  - **Tách riêng cuộc trò chuyện mới & ghim ngữ cảnh:** Ở lượt gửi đầu tiên, chương trình tự bấm **`New`** trong nền để mở một cuộc trò chuyện Copilot mới hoàn toàn rồi ghim **UUID** của cuộc trò chuyện đó cho các lượt nối tiếp (có nút **`🆕 Mới`** để tách sang cuộc họp mới bất cứ lúc nào).
  - **Tự mở Copilot khi đã tắt & tìm nhanh bằng C++ UIA `FindFirst`:** Nếu bạn đóng cửa sổ Copilot, chương trình tự dò AppID cài sẵn trên Windows và khởi chạy lại `Microsoft Copilot App`, xác minh văn bản đã dán thật vào ô nhập trước khi bấm `Send`.
  - **Chống cướp giao diện & bảo vệ bản nháp:** Tự hoãn gửi khi bạn đang mở trực tiếp cửa sổ Copilot (`USER_USING_COPILOT`), đang gõ/di chuột trong 3 giây gần nhất, hoặc khi chat khác trong Copilot đang có bản nháp chưa gửi (`DRAFT_PROTECTED`), rồi khôi phục cửa sổ trước đó và Clipboard.
- **Đổi nóng đa model AI & tự dự phòng (failover):**
  - Hỗ trợ nhập API key ngay trên giao diện (**`⚙ API`**) cho **Groq**, **NVIDIA NIM**, và bất kỳ endpoint **OpenAI-Compatible** nào (DeepSeek, OpenRouter, OpenAI, Ollama, Command Code...).
  - Hỗ trợ tệp `demo_defaults.json` tùy chọn (bị loại khỏi Git bởi `.gitignore`) trong bản đóng gói nội bộ để cấp sẵn duy nhất khóa **NVIDIA NIM** dùng thử cho người dùng mới; khóa cá nhân trong `%LOCALAPPDATA%\LiveMeetingInterpreter\config.json` (mã hóa **Windows DPAPI**) luôn được ưu tiên cao nhất.
  - Chuyển đổi tức thì giữa các model ngay ở góc dưới phải thanh trạng thái.
- **Giao diện công thái học chống mỏi mắt:**
  - Gom nhóm các câu liên tiếp của cùng 1 người nói, tách font riêng `Segoe UI` (tiếng Việt) và `Meiryo UI` (tiếng Nhật).
  - 2 bố cục chuyển nhanh (**Cột đọc bên phải** ↔ **Thanh phụ đề ngang** — `Ctrl + B`) + chế độ Zen (`Ctrl + H`).
  - Tự động lưu biên bản song ngữ ra `.md` và `.jsonl` theo thời gian thực + nút **✨ Tóm tắt AI** bất cứ lúc nào.
- **Cập nhật vi phân CAS Delta Auto-Update (`.mpdelta` / `.mpupdate`):**
  - Tải chỉ các tệp thay đổi (`.mpdelta`), dùng **NTFS hardlink** cho tệp không đổi (giảm tải quét AV), bắt buộc `unlink` trước khi giải nén, xác minh SHA-256 1 lần rồi lật nguyên tử `current.json` / `previous.json`.
  - Tự động rơi về gói đầy đủ (`.mpupdate`) nếu thiếu base hoặc sai mã băm (**Fail-Closed**), khóa chống chạy trùng **Windows Named Mutex**, tự đồng bộ nguyên tử trình khởi chạy gốc, và dọn bản cũ bất đồng bộ sau khi khởi động lại.
  - Hỗ trợ cả **GitHub Releases** (mặc định) lẫn **HTTP / thư mục LAN SMB** (cấu hình trong `⚙ API` hoặc `update_sources.local.json`).

## Cài đặt & Chạy

```powershell
git clone https://github.com/Nakazasen/meeting-live-translator.git
cd meeting-live-translator
pip install -r requirements.txt

# Khởi chạy chế độ đầy đủ (không hiện cửa sổ console)
pythonw run_live_translator.pyw

# Hoặc mở thẳng vào chế độ Giao tiếp sống (Mic 2 chiều JP <-> VI)
pythonw run_live_mic.pyw
```

### Cấu hình API Key
1. Mở ứng dụng và bấm nút **`⚙ API`** trên thanh công cụ.
2. Nhập ít nhất 1 khóa API (hoặc dùng biến môi trường `GROQ_API_KEY`, `NVIDIA_API_KEY`, `CUSTOM_BASE_URL` / `CUSTOM_API_KEY` / `CUSTOM_MODEL`):
   - **Groq API Key**: Cần có nếu dùng chế độ **`Loa`** hoặc **`Mic sống`** (`whisper-large-v3-turbo`) và các LLM nhanh (`openai/gpt-oss-20b`, `qwen/qwen3.8-27b`).
   - **NVIDIA NIM API Key**: Dùng 6 model nhanh `<1s` (`nemotron-3-ultra-550b-a55b`, `nemotron-3.5-super-vl-120b-a12b`, `qwen4-35b-a3b`, `nemotron-3-nano-omni-30b-a3b-reasoning`, `nemotron-3.5-lightning-30b-a3b`, `poolside/laguna-xs-2.1`).
   - **Custom OpenAI-Compatible**: Nhập `Base URL`, `Model ID`, `API Key` (tùy chọn tắt `reasoning_effort='off'` cho các model suy luận như DeepSeek).
3. Bấm **🧪 Kiểm tra kết nối** → **💾 Lưu & Áp dụng**.

### Tùy biến từ điển chuyên ngành (tùy chọn)
Sao chép `glossary.example.json` thành `glossary.json` (đã có trong `.gitignore`) và thêm thuật ngữ / tên thành viên của nhóm bạn.

### Đóng gói, Cài đặt tự động & Phát hành bản cập nhật Delta (`.mpdelta` / `.mpupdate`)
1. Cập nhật số phiên bản và ghi chú trong `release.json`.
2. Build bản `.exe` bằng PyInstaller (đã cấu hình `noarchive=True` cho CAS delta siêu nhỏ và `upx=False` an toàn EDR):
   ```powershell
   pyinstaller --clean -y LiveInterpreter_Launcher.spec
   pyinstaller --clean -y LiveInterpreter.spec
   ```
3. Sinh gói đầy đủ `.mpupdate`, các gói vi phân `.mpdelta`, `latest.json` và `SHA256SUMS.txt` (tùy chọn `--demo-nvidia-key-from-local-config` để nhúng duy nhất khóa demo NVIDIA NIM vào bản chia sẻ nội bộ — tuyệt đối không nhúng khóa Groq hay Custom trả phí):
   ```powershell
   python scripts/build_delta_release.py --source-dir dist/LiveInterpreter --launcher-exe dist/LiveInterpreter_Launcher.exe
   ```
4. Cài đặt tự động vào `%LOCALAPPDATA%\LiveMeetingInterpreter\App` (không cần quyền Admin, giữ nguyên cấu hình API key DPAPI sẵn có của bạn, tự tạo shortcut Desktop & Start Menu):
   ```powershell
   python scripts/install_local.py
   ```
5. Tải các tệp trong `release_update/` (`*.mpupdate`, `*.mpdelta`, `latest.json`, `SHA256SUMS.txt`) lên **GitHub Releases** (hoặc dùng `--publish-dir` cho LAN SMB). Người dùng chỉ cần bấm nút **`🔄`** trên ứng dụng để cập nhật.

## Phím tắt

| Phím tắt | Chức năng |
|---|---|
| `Ctrl + M` | Bật/tắt nhanh chế độ **Mic sống** |
| `Ctrl + B` | Chuyển đổi **Cột bên** ↔ **Thanh ngang** |
| `Ctrl + J` | Bật/tắt dòng văn bản gốc |
| `Ctrl + H` | Ẩn/hiện hàng nút phụ (Zen Mode) |
| `Ctrl + +` / `Ctrl + -` | Tăng / giảm cỡ chữ |
| `Ctrl + Space` | Tạm dừng / Tiếp tục |

## Giấy phép

MIT License — xem [LICENSE](LICENSE).
