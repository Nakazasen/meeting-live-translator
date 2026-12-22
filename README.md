# AI Live Interpreter — Meeting & Voice Live Translator (Windows)

Ứng dụng phụ đề dịch sống nổi trên màn hình (**Always-on-Top**) dành cho Windows 10/11, hỗ trợ cả **họp trực tuyến Microsoft Teams** lẫn **giao tiếp sống 2 chiều (Nhật ↔ Việt / Anh ↔ Việt)** không cần mở bất kỳ khung họp nào.

## Tính năng chính

- **4 chế độ nguồn âm thanh / phụ đề linh hoạt:**
  1. **`Teams`**: Tự động đọc trực tiếp phụ đề sống (`Live Captions`) + **tên người nói** từ cửa sổ Microsoft Teams qua Windows UI Automation (0% CPU xử lý âm thanh, chỉ cần bật *Live Captions* trong Teams).
  2. **`Loa`**: Thu trực tiếp âm thanh loa hệ thống qua Windows WASAPI Loopback thuần `ctypes`/`ole32.dll` (không cần cài driver ảo hay `pyaudiowpatch`), gửi Cloud STT **Groq `whisper-large-v3-turbo`** (dùng cho Zoom, Google Meet, video đào tạo...).
  3. **`Mic sống`**: Thu trực tiếp từ Micro máy tính để dịch **giao tiếp mặt đối mặt 2 chiều (`JP ↔ VI`)** — tự đo độ ồn nền phòng và lọc ảo giác khi im lặng.
  4. **`Offline`**: Dùng `faster-whisper` chạy cục bộ trên CPU làm nguồn STT dự phòng.
- **Chế độ `Copilot Auto-Paste (0 API)` — bảo mật 100% nội bộ Microsoft 365:**
  - Chọn **`Copilot Auto-Paste (0 API)`** ngay ở menu model góc dưới phải để không gọi bất kỳ API ngoài nào.
  - Tự gom các câu phụ đề mới theo chu kỳ (`15s / 25s / 45s` hoặc `Thủ công`), tự chờ nếu Copilot đang trả lời (`Stop responding`) hoặc bạn đang gõ phím, tự dán + bấm Send vào **Microsoft Copilot App** hoặc **panel Copilot trong Teams**, rồi khôi phục lại cửa sổ trước đó và Clipboard.
- **Đổi nóng đa model AI & tự dự phòng (failover):**
  - Hỗ trợ nhập API key ngay trên giao diện (**`⚙ API`**) cho **Groq**, **NVIDIA NIM**, và bất kỳ endpoint **OpenAI-Compatible** nào (DeepSeek, OpenRouter, OpenAI, Ollama, Command Code...).
  - Chuyển đổi tức thì giữa các model ngay ở góc dưới phải thanh trạng thái.
  - Khóa API được lưu **ngoài thư mục mã nguồn** tại `%LOCALAPPDATA%\LiveMeetingInterpreter\config.json` và mã hóa bằng **Windows DPAPI** theo tài khoản Windows hiện tại.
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
   - **NVIDIA NIM API Key**: Dùng `qwen/qwen4-35b-a3b` (~1s) và `nemotron-3.5-lightning-30b-a3b`.
   - **Custom OpenAI-Compatible**: Nhập `Base URL`, `Model ID`, `API Key` (tùy chọn tắt `reasoning_effort='off'` cho các model suy luận như DeepSeek).
3. Bấm **🧪 Kiểm tra kết nối** → **💾 Lưu & Áp dụng**.

### Tùy biến từ điển chuyên ngành (tùy chọn)
Sao chép `glossary.example.json` thành `glossary.json` (đã có trong `.gitignore`) và thêm thuật ngữ / tên thành viên của nhóm bạn.

### Đóng gói & Phát hành bản cập nhật Delta (`.mpdelta` / `.mpupdate`)
1. Cập nhật số phiên bản và ghi chú trong `release.json`.
2. *(Tùy chọn cho bản đóng gói `.exe`)* Build bằng PyInstaller (đã cấu hình `noarchive=True` cho CAS delta siêu nhỏ và `upx=False` an toàn EDR):
   ```powershell
   pyinstaller --clean -y LiveInterpreter_Launcher.spec
   pyinstaller --clean -y LiveInterpreter.spec
   ```
3. Sinh gói đầy đủ `.mpupdate`, các gói vi phân `.mpdelta` (so với lịch sử `release_history/`), `latest.json` và `SHA256SUMS.txt`:
   ```powershell
   # Đóng gói bản build PyInstaller (kèm nhúng launcher tự đồng bộ)
   python scripts/build_delta_release.py --source-dir dist/LiveInterpreter --launcher-exe dist/LiveInterpreter_Launcher.exe

   # Hoặc đẩy thẳng nguyên tử lên thư mục LAN/SMB
   python scripts/build_delta_release.py --source-dir dist/LiveInterpreter --launcher-exe dist/LiveInterpreter_Launcher.exe --publish-dir \\server\share\LiveInterpreter
   ```
4. Tải các tệp trong `release_update/` (`*.mpupdate`, `*.mpdelta`, `latest.json`, `SHA256SUMS.txt`) lên **GitHub Releases** (hoặc dùng `--publish-dir` cho LAN SMB). Người dùng chỉ cần bấm nút **`🔄`** trên ứng dụng để cập nhật.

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
