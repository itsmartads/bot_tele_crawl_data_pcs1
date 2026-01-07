import os
import time
import zipfile
import gspread
import pytz
from dotenv import load_dotenv
from datetime import datetime, timedelta
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

# ------------------ CONFIG ------------------
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GROUP_CHAT_ID = os.getenv("GROUP_CHAT_ID", "")
SHEET_ID = os.getenv("SHEET_ID", "")
FOLDER_ID = os.getenv("FOLDER_ID", "")
SCHEDULE_HOUR = int(os.getenv("SCHEDULE_HOUR", "2"))
SCHEDULE_MINUTE = int(os.getenv("SCHEDULE_MINUTE", "0"))
PIC1S_USERNAME = os.getenv("PIC1S_USERNAME", "")
PIC1S_PASSWORD = os.getenv("PIC1S_PASSWORD", "")
TIMEOUT = int(os.getenv("TIMEOUT", "30"))
DOWNLOAD_DIR = os.path.abspath("downloads")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# ------------------ GOOGLE API ------------------
SCOPES = ["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive.file"]
credentials = Credentials.from_service_account_file("credentials.json", scopes=SCOPES)
gs_client = gspread.authorize(credentials)
sheet = gs_client.open_by_key(SHEET_ID).sheet1
drive_service = build("drive", "v3", credentials=credentials)


# ------------------ CHROME OPTIONS ------------------
def get_chrome_options(download_dir: str):
    """Chrome options tối ưu hơn cho download"""
    options = webdriver.ChromeOptions()

    # Options bắt buộc
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")

    # 🔧 TỐI ƯU CHO DOWNLOAD ỔN ĐỊNH
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--disable-notifications")

    # 🔧 TĂNG BĂNG THÔNG VÀ ỔN ĐỊNH
    options.add_argument("--disable-features=IsolateOrigins,site-per-process")
    options.add_argument("--disable-site-isolation-trials")
    options.add_argument("--disable-web-security")  # Thử nếu có CORS issues
    options.add_argument("--allow-running-insecure-content")

    prefs = {
        "download.default_directory": download_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "safebrowsing.enabled": True,  # Bật lại để ổn định hơn
        "profile.default_content_settings.popups": 0,
        "plugins.always_open_pdf_externally": True,
        # 🔧 THÊM CÁC CÀI ĐẶT QUAN TRỌNG
        "download.open_pdf_in_system_reader": False,
        "pdfjs.disabled": True,
        "profile.content_settings.exceptions.automatic_downloads.*.setting": 1,
        "profile.default_content_setting_values.automatic_downloads": 1,
        # Giới hạn concurrent downloads (giảm nếu mạng yếu)
        "download.max_parallel_downloads": 3,
    }
    options.add_experimental_option("prefs", prefs)

    return options


# ------------------ LOCAL FOLDER ------------------
def cleanup_incomplete_downloads(folder: str):
    """Xóa file tải dở (.crdownload) và file lỗi"""
    if not os.path.exists(folder):
        return

    cleaned = 0
    for file in os.listdir(folder):
        if file.endswith('.crdownload') or file.endswith('.tmp'):
            file_path = os.path.join(folder, file)
            try:
                os.remove(file_path)
                print(f"🗑️ Xóa file tải dở: {file}")
                cleaned += 1
            except Exception as e:
                print(f"⚠️ Không thể xóa {file}: {e}")

    if cleaned > 0:
        print(f"✅ Đã dọn dẹp {cleaned} file tải dở")


def ensure_local_folder(folder_name: str, clean_if_exists=False) -> str:
    """
    Tạo folder local để lưu file download

    Args:
        folder_name: Tên folder
        clean_if_exists: Nếu True, xóa folder cũ và tạo mới
    """
    path = os.path.join(DOWNLOAD_DIR, folder_name)

    if clean_if_exists and os.path.exists(path):
        import shutil
        print(f"🗑️ Xóa folder cũ để crawl lại: {path}")
        try:
            shutil.rmtree(path)
            print(f"✅ Đã xóa folder cũ")
        except Exception as e:
            print(f"⚠️ Không thể xóa folder cũ: {e}")

    os.makedirs(path, exist_ok=True)

    # Dọn dẹp file tải dở nếu có
    cleanup_incomplete_downloads(path)

    return path


# ------------------ GOOGLE DRIVE ------------------
def drive_folder_exists(folder_name: str, parent_id: str) -> str:
    query = (
        f"mimeType='application/vnd.google-apps.folder' "
        f"and name='{folder_name}' "
        f"and '{parent_id}' in parents "
        f"and trashed=false"
    )
    results = drive_service.files().list(
        q=query,
        includeItemsFromAllDrives=True,
        supportsAllDrives=True,
        fields="files(id, name)"
    ).execute()
    files = results.get("files", [])
    return files[0]["id"] if files else None


def upload_folder_to_drive(local_folder: str, parent_drive_id: str):
    """Upload folder đệ quy (bỏ qua .zip và _extracted khi upload)"""
    folder_name = os.path.basename(local_folder)
    folder_id = drive_folder_exists(folder_name, parent_drive_id)
    if folder_id:
        print(f"Folder '{folder_name}' trên Drive đã tồn tại → bỏ qua upload")
        return folder_id

    folder_metadata = {
        "name": folder_name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_drive_id],
    }
    drive_folder = drive_service.files().create(
        body=folder_metadata,
        fields="id",
        supportsAllDrives=True
    ).execute()
    folder_id = drive_folder["id"]
    print(f"✅ Tạo folder '{folder_name}' trên Drive thành công")

    for item in os.listdir(local_folder):
        item_path = os.path.join(local_folder, item)

        if item.lower().endswith(".zip") or item == "_extracted":
            print(f"⏭️ Bỏ qua upload '{item}' (giữ lại ở local)")
            continue

        if os.path.isdir(item_path):
            upload_folder_to_drive(item_path, folder_id)
        else:
            file_metadata = {"name": item, "parents": [folder_id]}
            media = MediaFileUpload(item_path, resumable=True)
            drive_service.files().create(
                body=file_metadata,
                media_body=media,
                fields="id",
                supportsAllDrives=True
            ).execute()
            print(f"✅ Upload file '{item}' thành công")
    return folder_id


def upload_extracted_contents(local_folder: str, parent_drive_id: str):
    """Upload tất cả file/folder bên trong _extracted lên Drive"""
    extracted_dir = os.path.join(local_folder, "_extracted")
    if not os.path.exists(extracted_dir):
        print("⚠️ Không tìm thấy thư mục _extracted để upload")
        return

    for item in os.listdir(extracted_dir):
        item_path = os.path.join(extracted_dir, item)
        if os.path.isfile(item_path):
            file_metadata = {"name": item, "parents": [parent_drive_id]}
            media = MediaFileUpload(item_path, resumable=True)
            drive_service.files().create(
                body=file_metadata,
                media_body=media,
                fields="id",
                supportsAllDrives=True
            ).execute()
            print(f"✅ Upload file '{item}' thành công")
        elif os.path.isdir(item_path):
            upload_folder_to_drive(item_path, parent_drive_id)


# ------------------ UTILS ------------------
def wait_for_downloads(folder, timeout=TIMEOUT):
    """
    🔧 FIX: Tăng timeout lên 5 phút và log chi tiết
    Chờ cho tới khi tất cả file trong folder tải xong
    """
    start = time.time()
    print(f"⏳ Bắt đầu chờ download (timeout: {timeout}s)...")

    while time.time() - start < timeout:
        try:
            files = os.listdir(folder)
            downloading = [f for f in files if f.endswith(".crdownload")]

            if downloading:
                elapsed = int(time.time() - start)
                print(f"⏳ Đang tải {len(downloading)} file... ({elapsed}s)")
                time.sleep(5)  # Check mỗi 5s thay vì 1s
            else:
                # Kiểm tra có file zip không
                zip_files = [f for f in files if f.lower().endswith('.zip')]
                print(f"✅ Download hoàn tất! Tìm thấy {len(zip_files)} file .zip")
                return True

        except Exception as e:
            print(f"⚠️ Lỗi khi check download: {e}")
            time.sleep(1)

    print(f"❌ Timeout sau {timeout}s - Vẫn còn file đang tải")
    return False


def extract_zip_file(local_folder: str) -> str:
    """Giải nén tất cả file .zip trong local_folder vào thư mục _extracted"""
    extracted_dir = os.path.join(local_folder, "_extracted")
    os.makedirs(extracted_dir, exist_ok=True)

    zip_count = 0
    for item in os.listdir(local_folder):
        item_path = os.path.join(local_folder, item)
        if os.path.isfile(item_path) and item.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(item_path, "r") as zip_ref:
                    zip_ref.extractall(extracted_dir)
                zip_count += 1
                print(f"✅ Giải nén '{item}' thành công")
            except Exception as e:
                print(f"❌ Lỗi khi giải nén {item}: {e}")

    print(f"✅ Đã giải nén {zip_count} file .zip vào '{extracted_dir}'")
    return extracted_dir


def parse_date_range(args) -> tuple[datetime, datetime]:
    """Parse date range từ command arguments"""
    try:
        from_date = datetime.strptime(args[0], "%d/%m/%Y")
        to_date = datetime.strptime(args[1], "%d/%m/%Y")
        return from_date, to_date
    except Exception:
        return None


def get_last_week_saturday_range():
    """
    🔧 FIX: Tính khoảng thời gian từ thứ Bảy tuần trước đến thứ Bảy hiện tại
    Trả về datetime KHÔNG CÓ TIMEZONE để tránh lỗi so sánh với dữ liệu từ website
    """
    vn_tz = pytz.timezone('Asia/Ho_Chi_Minh')
    now = datetime.now(vn_tz)

    # Tìm thứ Bảy hiện tại (weekday: 0=Monday, 5=Saturday)
    days_since_saturday = (now.weekday() - 5) % 7
    current_saturday = now - timedelta(days=days_since_saturday)
    current_saturday = current_saturday.replace(hour=0, minute=0, second=0, microsecond=0)

    # Thứ Bảy tuần trước
    last_saturday = current_saturday - timedelta(days=7)

    # 🔧 FIX: Chuyển về naive datetime (bỏ timezone) để so sánh với dữ liệu từ website
    last_saturday = last_saturday.replace(tzinfo=None)
    current_saturday = current_saturday.replace(tzinfo=None)

    print(f"📅 Khoảng crawl: {last_saturday.strftime('%d/%m/%Y')} → {current_saturday.strftime('%d/%m/%Y')}")
    return last_saturday, current_saturday


def auto_login(driver, username=PIC1S_USERNAME, password=PIC1S_PASSWORD):
    """Đăng nhập tự động vào pic1s.com"""
    driver.get("https://pic1s.com/login.php")

    try:
        username_input = WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.NAME, "username"))
        )
        username_input.clear()
        username_input.send_keys(username)

        password_input = driver.find_element(By.NAME, "password")
        password_input.clear()
        password_input.send_keys(password)

        login_button = driver.find_element(By.CSS_SELECTOR, "button[type='submit']")
        login_button.click()

        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.XPATH, "//a[contains(@href,'/user.php?do=logout')]"))
        )
        print("✅ Đăng nhập tự động thành công")
        return True
    except Exception as e:
        print(f"❌ Lỗi đăng nhập tự động: {e}")
        return False


# ------------------ CRAWL DATA ------------------
def crawl_data(driver, from_date: datetime, to_date: datetime) -> list[list[str]]:
    """
    Crawl dữ liệu từ pic1s.com
    🔧 FIX: So sánh với naive datetime (không có timezone)
    """
    driver.get("https://pic1s.com/purchased.php")
    all_data = []
    current_page = 1
    stop_crawl = False

    while True:
        print(f"🔎 Đang crawl trang {current_page}...")
        rows = driver.find_elements(By.CSS_SELECTOR, "table.table-bordered tbody tr")
        if not rows:
            break

        for row in rows:
            cols = row.find_elements(By.TAG_NAME, "td")
            if len(cols) <= 1:
                continue

            try:
                ngay_tai_text = cols[4].text.strip()
                ngay_tai_str = ngay_tai_text.split(" ")[-1].strip()
                # 🔧 Parse thành naive datetime (không có timezone)
                ngay_tai = datetime.strptime(ngay_tai_str, "%d/%m/%Y")
            except Exception as e:
                print(f"Lỗi parse ngày: {cols[4].text} ({e})")
                continue

            # So sánh với naive datetime
            if ngay_tai < from_date:
                stop_crawl = True
                break

            if from_date <= ngay_tai <= to_date:
                trang_thai = cols[5].text.strip() if len(cols) > 5 else ""
                row_data = [cols[0].text, cols[1].text, cols[3].text, cols[4].text, trang_thai]
                all_data.append(row_data)

                if trang_thai != "Đã hết hạn lưu trữ":
                    try:
                        download_btn = cols[-1].find_element(By.TAG_NAME, "a")

                        driver.execute_script("""
                            const iframe = document.getElementById('chat-widget-minimized');
                            if (iframe) iframe.style.display = 'none';
                        """)

                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", download_btn)
                        time.sleep(0.5)

                        try:
                            download_btn.click()
                        except Exception:
                            driver.execute_script("arguments[0].click();", download_btn)

                        print(f"✅ Click download thành công: {cols[1].text.strip()}")
                        time.sleep(3)

                    except Exception as e:
                        print(f"❌ Lỗi khi click download (ID: {cols[1].text.strip()}): {e}")
                else:
                    print(f"Bỏ qua download: {cols[1].text.strip()} (Trạng thái: {trang_thai})")

        if stop_crawl:
            print("✅ Dữ liệu đã hết trong khoảng cần tìm → dừng crawl")
            break

        try:
            next_page = driver.find_element(By.LINK_TEXT, str(current_page + 1))
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", next_page)
            time.sleep(0.5)
            next_page.click()
            WebDriverWait(driver, 10).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "table.table-bordered"))
            )
            current_page += 1
        except:
            print("✅ Hết trang, dừng crawl")
            break

    return all_data


# ------------------ CORE LOGIC ------------------
async def perform_crawl(bot_app, chat_id: str, from_date: datetime, to_date: datetime):
    """
    🔧 FIX MỚI: CHỈ GHI VÀO SHEET SAU KHI UPLOAD THÀNH CÔNG
    Logic crawl chính - kiểm tra duplicate trước khi crawl
    """
    safe_from = from_date.strftime("%d-%m-%Y")
    safe_to = to_date.strftime("%d-%m-%Y")
    folder_name = f"{safe_from}_{safe_to}"

    # Kiểm tra folder trên Drive TRƯỚC để tránh lãng phí tài nguyên
    print(f"🔍 Kiểm tra xem folder '{folder_name}' đã tồn tại trên Drive chưa...")
    existing_folder_id = drive_folder_exists(folder_name, FOLDER_ID)

    if existing_folder_id:
        message = (
            f"Folder '{folder_name}' đã tồn tại trên Google Drive!\n"
            f"Folder ID: {existing_folder_id}\n\n"
            f"Hủy crawl để tránh duplicate dữ liệu.\n"
            f"Nếu muốn crawl lại, vui lòng xóa folder trên Drive trước."
        )
        await bot_app.bot.send_message(chat_id=chat_id, text=message)
        print(f"⚠️ Folder đã tồn tại, dừng crawl")
        return

    print(f"✅ Folder chưa tồn tại trên Drive, tiếp tục crawl...")

    # 🔧 Kiểm tra folder local - nếu có dữ liệu cũ thì hỏi user
    local_folder_temp = os.path.join(DOWNLOAD_DIR, folder_name)
    if os.path.exists(local_folder_temp) and os.listdir(local_folder_temp):
        file_count = len(
            [f for f in os.listdir(local_folder_temp) if os.path.isfile(os.path.join(local_folder_temp, f))])

        message = (
            f"Folder local '{folder_name}' đã tồn tại với {file_count} file!\n"
            f"Bot sẽ XÓA folder cũ và crawl lại từ đầu.\n"
            f"Đang chuẩn bị..."
        )
        await bot_app.bot.send_message(chat_id=chat_id, text=message)
        print(f"⚠️ Phát hiện folder local cũ với {file_count} file")

        # Xóa folder cũ và tạo mới
        local_folder = ensure_local_folder(folder_name, clean_if_exists=True)
    else:
        local_folder = ensure_local_folder(folder_name, clean_if_exists=False)

    await bot_app.bot.send_message(
        chat_id=chat_id,
        text=f"Đang crawl từ {from_date.strftime('%d/%m/%Y')} → {to_date.strftime('%d/%m/%Y')}"
    )

    driver = None
    upload_success = False  # 🔧 Flag để kiểm tra upload có thành công không

    try:
        options = get_chrome_options(local_folder)
        driver = webdriver.Chrome(options=options)

        if auto_login(driver):
            await bot_app.bot.send_message(chat_id=chat_id, text="Đăng nhập tự động thành công")
        else:
            await bot_app.bot.send_message(chat_id=chat_id, text="Đăng nhập thất bại, dừng tiến trình")
            return

        # Crawl dữ liệu
        print("🔎 Bắt đầu crawl dữ liệu...")
        data = crawl_data(driver, from_date, to_date)
        print(f"✅ Crawl hoàn tất: {len(data)} dòng dữ liệu")

        if not data:
            await bot_app.bot.send_message(
                chat_id=chat_id,
                text="⚠️ Không tìm thấy dữ liệu trong khoảng ngày đã chọn."
            )
            return

        # 🔧 BƯỚC 1: CHỜ DOWNLOAD HOÀN TẤT
        await bot_app.bot.send_message(
            chat_id=chat_id,
            text=f"Đang chờ tải {len(data)} file (timeout {int(TIMEOUT / 60)} phút)..."
        )

        if not wait_for_downloads(local_folder):
            error_msg = "Hết thời gian chờ tải file!\nDữ liệu không được ghi vào Sheet vì file chưa tải xong."
            await bot_app.bot.send_message(chat_id=chat_id, text=error_msg)
            print(error_msg)
            return

        # 🔧 BƯỚC 2: GIẢI NÉN
        print("📦 Bắt đầu giải nén...")
        await bot_app.bot.send_message(chat_id=chat_id, text="Tải file xong, tiến hành giải nén...")
        extract_zip_file(local_folder)

        # 🔧 BƯỚC 3: UPLOAD LÊN DRIVE
        print("☁️ Bắt đầu upload lên Drive...")
        await bot_app.bot.send_message(
            chat_id=chat_id,
            text="Giải nén thành công\nĐang upload lên Drive..."
        )

        drive_folder_id = upload_folder_to_drive(local_folder, FOLDER_ID)
        upload_extracted_contents(local_folder, drive_folder_id)

        print("✅ Upload hoàn tất")
        upload_success = True  # 🔧 Đánh dấu upload thành công

        await bot_app.bot.send_message(
            chat_id=chat_id,
            text=f"☁️ Đã upload {folder_name} lên Google Drive!\n💾 File local: {local_folder}"
        )

        # 🔧 BƯỚC 4: CHỈ GHI VÀO SHEET SAU KHI UPLOAD THÀNH CÔNG
        if upload_success:
            print("📝 Bắt đầu ghi vào Google Sheet...")
            existing_rows = len(sheet.get_all_values()) - 1

            data_with_stt = []
            for i, row in enumerate(data, start=existing_rows + 1):
                id_combined = f"{row[0]}\n{row[1]}" if len(row) > 1 else row[0]
                record = [
                    i,
                    id_combined,
                    row[2] if len(row) > 2 else '',
                    row[3] if len(row) > 3 else '',
                    row[4] if len(row) > 4 else ''
                ]
                data_with_stt.append(record)

            sheet.append_rows(data_with_stt, value_input_option='RAW')
            print(f"✅ Đã ghi {len(data)} dòng vào Google Sheet")

            await bot_app.bot.send_message(
                chat_id=chat_id,
                text=f"Đã thêm {len(data)} dòng mới vào Google Sheet.\n\nHoàn tất toàn bộ quy trình!"
            )

    except Exception as e:
        import traceback
        error_detail = traceback.format_exc()
        print(f"❌ LỖI CHI TIẾT:\n{error_detail}")
        await bot_app.bot.send_message(
            chat_id=chat_id,
            text=f"❌ Lỗi khi crawl: {e}\n⚠️ Dữ liệu KHÔNG được ghi vào Sheet."
        )
    finally:
        if driver:
            print("🔒 Đóng Chrome driver...")
            driver.quit()
            print("✅ Chrome driver đã đóng")


# ------------------ BOT HANDLERS ------------------
async def handle_crawl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler cho lệnh /pic1s_crawl thủ công"""
    chat_id = update.effective_chat.id

    date_range = parse_date_range(context.args)
    if not date_range:
        await context.bot.send_message(
            chat_id=chat_id,
            text="❌ Sai cú pháp. Ví dụ: /pic1s_crawl 01/09/2025 10/09/2025"
        )
        return

    from_date, to_date = date_range
    await perform_crawl(context.application, str(chat_id), from_date, to_date)


# ------------------ AUTO SCHEDULER ------------------
async def scheduled_weekly_crawl(bot_app):
    """
    🔧 FIX: Auto crawl hàng tuần - ĐÃ SỬA LỖI TIMEZONE
    Chạy vào thứ Bảy lúc 02:00 sáng (giờ VN)
    Crawl từ thứ Bảy tuần trước → thứ Bảy hiện tại
    """
    print("⏰ Bắt đầu auto crawl hàng tuần...")

    from_date, to_date = get_last_week_saturday_range()

    if not GROUP_CHAT_ID:
        print("❌ CẢNH BÁO: Không có GROUP_CHAT_ID trong .env file!")
        return

    try:
        await bot_app.bot.send_message(
            chat_id=GROUP_CHAT_ID,
            text=f"Auto Crawl Hàng Tuần\n"
                 f"Từ {from_date.strftime('%d/%m/%Y')} đến {to_date.strftime('%d/%m/%Y')}"
        )
        print(f"✅ Đã gửi thông báo tới group: {GROUP_CHAT_ID}")

        await perform_crawl(bot_app, GROUP_CHAT_ID, from_date, to_date)

    except Exception as e:
        import traceback
        error_detail = traceback.format_exc()
        print(f"❌ LỖI TRONG AUTO CRAWL:\n{error_detail}")

        try:
            await bot_app.bot.send_message(
                chat_id=GROUP_CHAT_ID,
                text=f"❌ Lỗi trong auto crawl hàng tuần: {e}"
            )
        except:
            print("❌ Không thể gửi thông báo lỗi vào group")


async def post_init(application: Application) -> None:
    """Callback sau khi bot khởi động - start scheduler"""
    scheduler = AsyncIOScheduler(timezone=pytz.timezone('Asia/Ho_Chi_Minh'))

    # Job chạy mỗi thứ Bảy lúc 02:00 sáng (giờ VN)
    scheduler.add_job(
        scheduled_weekly_crawl,
        trigger=CronTrigger(day_of_week='sat', hour=SCHEDULE_HOUR, minute=SCHEDULE_MINUTE),
        args=[application],
        id='weekly_crawl',
        name=f'Weekly Saturday {SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d} Crawl',
        replace_existing=True
    )

    scheduler.start()
    print(
        f"⏰ Đã khởi động scheduler - Auto crawl: Mỗi thứ Bảy lúc {SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d} (giờ VN)")


# ------------------ MAIN ------------------
def main():
    if not os.path.exists(DOWNLOAD_DIR):
        os.makedirs(DOWNLOAD_DIR)

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("pic1s_crawl", handle_crawl))

    app.post_init = post_init

    print("Bot đang chạy...")
    print(f"Local storage: {DOWNLOAD_DIR}")
    print(f"File .zip và _extracted sẽ được giữ lại ở local")
    print(f"Auto crawl: Mỗi thứ Bảy lúc {SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d} (giờ VN)")

    app.run_polling()


if __name__ == "__main__":
    main()
