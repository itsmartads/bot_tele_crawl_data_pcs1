# Sử dụng Python 3.11-slim làm base image
FROM python:3.11-slim

WORKDIR /app

# 1. Cập nhật hệ thống và cài Chrome (stable) cùng các dependencies cần thiết
RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    ca-certificates \
    && wget -q -O /etc/apt/keyrings/google-chrome.gpg https://dl-ssl.google.com/linux/linux_signing_key.pub \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" >> /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update \
    && apt-get install -y \
    google-chrome-stable \
    # Các thư viện hệ thống cần thiết cho Chrome chạy headless
    fonts-liberation \
    libasound2 \
    libatk-bridge2.0-0 \
    libatk1.0-0 \
    libcups2 \
    libdbus-1-3 \
    libdrm2 \
    libgbm1 \
    libnspr4 \
    libnss3 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxkbcommon0 \
    libxrandr2 \
    xdg-utils \
    && rm -rf /var/lib/apt/lists/*

# 2. Sao chép và cài đặt Python dependencies (đảm bảo Selenium >= 4.10.0)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 3. Sao chép toàn bộ mã nguồn
COPY . .

# 4. Tạo thư mục downloads và cấp quyền
RUN mkdir -p /app/downloads && chmod 777 /app/downloads

# 5. Tạo non-root user (tùy chọn, tốt cho bảo mật)
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

# 6. Thiết lập biến môi trường
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1
ENV DISPLAY=:99
# Selenium Manager sẽ tự động tìm Chrome, không cần chỉ định đường dẫn
ENV SE_SESSION_REQUEST_TIMEOUT=120

# 7. Lệnh chạy ứng dụng
CMD ["python", "main_v1_fine.py"]