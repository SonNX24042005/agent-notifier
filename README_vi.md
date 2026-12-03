# AI agent desktop notifier (anoti)

[English](README.md)

Hệ thống thông báo nổi đa màn hình với tính năng 1 chạm chuyển nhanh đến cửa sổ đang chạy dành cho các công cụ lập trình AI (**Claude Code**, **Google Antigravity**, và **OpenAI Codex**) trên cả **Linux** (X11 / Wayland) và **Windows** (10 / 11).

Giúp bạn không bỏ lỡ những lúc AI agent cần hỏi ý kiến, xin quyền thực thi hoặc khi agent đã hoàn thành tác vụ trong khi bạn đang làm việc ở cửa sổ khác.

---

## Tính năng nổi bật

- **Hiển thị trên tất cả màn hình**: Tự động phát hiện toàn bộ màn hình đang kết nối và hiển thị banner thông báo nổi kèm âm thanh cảnh báo, giúp bạn luôn nhìn thấy thông báo ở bất kỳ màn hình nào.
- **Chuyển nhanh đến cửa sổ (`Alt + Q`)**: Bấm nút *"Đến cửa sổ"* trên thông báo hoặc nhấn `Alt + Q` (hoặc chạy lệnh `anoti focus`) để chuyển ngay về cửa sổ terminal, IDE hoặc Claude desktop mà AI agent đang chờ phản hồi. Nếu không xác định hoặc không kích hoạt được cửa sổ nguồn, nút sẽ báo ngắn gọn lý do và thông báo vẫn được giữ trong hàng đợi.
- **Tự động đóng khi vào cửa sổ**: Ngay khi bạn mở hoặc chuyển đến cửa sổ của agent, banner thông báo sẽ tự động đóng lại.
- **Hàng đợi thông báo thông minh**: Tự sắp xếp và lưu trữ thông báo khi có nhiều agent cùng hoạt động. Xử lý xong một thông báo thì thông báo tiếp theo sẽ tự động hiển thị.
- **Chuyển tiếp đến điện thoại và ứng dụng chat**: Hỗ trợ gửi thông báo qua webhook (Slack, Discord, Bark, ntfy, Lark/Feishu, DingTalk) khi bạn rời bàn làm việc.
- **Hỗ trợ đa nền tảng**: Hoạt động mượt mà trên cả Linux (Ubuntu, Debian, Fedora, Arch) và Windows (10, 11).

---

## Các AI agent được hỗ trợ

- **Claude Code**
- **Google Antigravity** (`agy`)
- **OpenAI Codex**

Cấu hình hook tích hợp được tự động cài đặt trong quá trình cài đặt ứng dụng, hoặc bạn có thể làm mới bất kỳ lúc nào bằng lệnh `anoti setup-hooks`.

---

## Hướng dẫn cài đặt nhanh

### Trên Windows

- **Cách 1: Dùng bộ cài đặt giao diện `.exe` (khuyến nghị)**:
  Tải và chạy tệp `anoti-setup.exe` từ trang [GitHub Releases](https://github.com/SonNX24042005/agent-notifier/releases). Bộ cài đặt sẽ tự động thiết lập chương trình và tích hợp các hook cho agent.

- **Cách 2: Cài đặt bằng PowerShell**:
  Mở PowerShell và chạy lệnh sau:
  ```powershell
  irm https://raw.githubusercontent.com/SonNX24042005/agent-notifier/master/scripts/install.ps1 | iex
  ```

### Trên Linux (Ubuntu / Debian / Fedora / Arch)

- **Cách 1: Dùng gói cài đặt `.deb` cho Ubuntu / Debian (khuyến nghị)**:
  Tải gói `.deb` mới nhất từ trang [GitHub Releases](https://github.com/SonNX24042005/agent-notifier/releases) và cài đặt:
  ```bash
  sudo apt install ./ai-agent-desktop-notifier_1.3.1_all.deb
  anoti setup-hooks
  ```

- **Cách 2: Cài đặt bằng một dòng lệnh terminal**:
  Mở terminal và chạy lệnh:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/SonNX24042005/agent-notifier/master/scripts/install.sh | bash
  ```

Trên Ubuntu/Debian, trình cài đặt và cập nhật tự cài các phần còn thiếu qua APT: Python 3.11+, GTK3, Tkinter, AT-SPI, công cụ X11, thông báo và âm thanh. Ubuntu có thể yêu cầu xác thực quyền quản trị. Trình cài kiểm tra lại sau khi cài và dừng nếu vẫn thiếu thành phần bắt buộc. Các bản Linux khác cần cài gói tương đương bằng trình quản lý gói của hệ điều hành. Bản cài từ mã nguồn trên Windows tự cài Python có Tkinter qua WinGet khi cần; bộ cài `.exe` đóng gói sẵn runtime.

Trong thư mục mã nguồn, `bash scripts/ensure-dependencies.sh --check` chỉ kiểm tra; `bash scripts/install.sh --deps-only` chỉ cài các phụ thuộc còn thiếu. Đặt `AUTO_INSTALL_DEPS=0` để tắt cài gói tự động.

Sau khi cài đặt xong, hãy tải lại cửa sổ trình soạn thảo (ví dụ trong VS Code: nhấn `Ctrl + Shift + P` và chọn `Developer: Reload Window`). Khởi động lại agent trong terminal để phiên mới ghi nhận cửa sổ nguồn.

---

## Lệnh tiện ích `anoti`

Sau khi cài đặt, bạn có thể gọi lệnh `anoti` từ bất kỳ cửa sổ dòng lệnh nào:

```bash
# Chuyển ngay đến cửa sổ agent đang chờ phản hồi
anoti focus

# Cài đặt hoặc làm mới hook cho các agent
anoti setup-hooks

# Bắn thông báo thử nghiệm trên các màn hình
anoti test

# Kiểm tra trạng thái tích hợp của các agent
anoti status

# Chẩn đoán sức khỏe hệ thống và kiểm tra phụ thuộc
anoti doctor

# Xem cấu hình thông báo và webhook
anoti config

# Cập nhật phiên bản mới nhất
anoti update

# Gỡ cài đặt hoàn toàn khỏi hệ thống
anoti uninstall
```

### Bật hoặc tắt toàn bộ thông báo

```bash
anoti --disable               # Tắt popup, âm thanh và webhook
anoti --enable                # Bật lại thông báo
anoti --toggle                # Đảo trạng thái bật/tắt
anoti --notifications=status  # Xem trạng thái đã lưu
```

Bạn cũng có thể dùng `anoti disable`, `anoti enable` và `anoti toggle`. Tùy chọn áp dụng cho mọi agent trên Linux (X11 hoặc Wayland) và Windows, được lưu tại `~/.config/ai-agent-notifier/config.json` trong trường `notifications.enabled`. Mặc định thông báo được bật, kể cả khi dùng cấu hình cũ.

Khi tắt, popup đang mở đóng ở lần kiểm tra giao diện kế tiếp (mỗi 250 ms). Sự kiện mới được bỏ qua, không phát âm thanh, gửi webhook hoặc thêm vào queue nên không xuất hiện dồn lại khi bật. Các mục đang chờ vẫn dùng được với `anoti focus` nhưng không tự hiện lại. `anoti status` cũng hiển thị trạng thái; `anoti test` tuân theo tùy chọn này. Cài đặt hoặc cập nhật vẫn giữ trạng thái đã lưu.

### Thao tác nhanh trên banner thông báo

- `Enter` / `Space` / `F`: Chuyển ngay đến cửa sổ ứng dụng.
- `Esc` / `Q`: Đóng thông báo hiện tại.
- Phím tắt toàn cục: Nhấn `Alt + Q` (trên Linux) để chuyển về cửa sổ agent từ bất cứ đâu.

Phím tắt trong banner hoạt động khi popup có keyboard focus. Popup cho phép nhận focus sau thao tác của người dùng và yêu cầu không giành focus khi vừa xuất hiện.

### Backend giao diện Linux

X11 và XWayland hiển thị một banner trên mỗi màn hình. Trong phiên Wayland có XWayland, renderer thử X11 trước rồi chuyển sang native Wayland trong bước khởi tạo nếu không mở được X11. Native Wayland hiển thị một banner do compositor quản lý vị trí. Thao tác đóng banner hoạt động độc lập với tích hợp focus cửa sổ. Focus và tự đóng chính xác trên GNOME Wayland dùng extension GNOME Shell đi kèm; desktop Wayland khác phụ thuộc API compositor/accessibility có sẵn.

Để chọn backend phục vụ chẩn đoán:

```bash
NOTIFY_BACKEND=x11 anoti test
NOTIFY_BACKEND=wayland anoti test
DEBUG_NOTIFY=1 anoti test
```

Bấm **Đóng** hoặc phần card ngoài các nút để đóng banner Linux. Mọi bản sao trên các màn hình được đóng trước khi cập nhật queue, kể cả khi không ghi được queue. Dùng `anoti doctor` để kiểm tra module backend bị thiếu hoặc chưa đồng bộ. Khi triển khai mã nguồn, cần cài `bin/notifier_backends/` cạnh engine; các script cài đặt, cập nhật và đóng gói tự sao chép package này.

Khi X11 thiếu `xdotool` hoặc `wmctrl`, engine dùng `xprop` để liệt kê và đọc tên cửa sổ, cùng helper libX11 trong tiến trình riêng để yêu cầu focus. Engine chỉ xóa thông báo sau yêu cầu focus khi đã xác nhận đúng cửa sổ trở thành active.

Bước capture trên X11 cũng dùng `xprop` khi hook chưa lấy được cửa sổ active. Engine xác minh quan hệ tiến trình rồi lưu token riêng của cửa sổ, giúp phân biệt các cửa sổ chung PID hoặc cùng tiêu đề, kể cả khi tiêu đề thay đổi. Phiên đã được xác minh giữ cửa sổ nguồn khi cửa sổ khác đang foreground. Với phiên đã capture bằng bản cũ, gửi lượt mới hoặc khởi động lại agent để ghi nhận lại; thông báo chưa xác định được cửa sổ vẫn được giữ trong queue.

---

## Cấu hình webhook (tùy chọn)

Để nhận thông báo trên điện thoại hoặc các kênh chat nhóm khi không ngồi tại máy tính, hãy chạy lệnh `anoti config` hoặc chỉnh sửa tệp `~/.config/ai-agent-notifier/config.json`:

```json
{
  "notifications": {"enabled": true},
  "webhooks": {
    "slack": "https://hooks.slack.com/services/YOUR/WEBHOOK/URL",
    "discord": "https://discord.com/api/webhooks/YOUR/WEBHOOK/URL",
    "bark": "https://api.day.app/YOUR_KEY",
    "ntfy": "https://ntfy.sh/your_topic"
  }
}
```

---

## Giấy phép

Phát hành dưới giấy phép [MIT License](LICENSE).
