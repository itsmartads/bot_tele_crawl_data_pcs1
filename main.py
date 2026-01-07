import os
import time
import json
import zipfile
import gspread
import traceback
from dotenv import load_dotenv
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from typing import List, Tuple, Optional, Set

# ------------------ CONFIG ------------------
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
SHEET_ID = os.getenv("SHEET_ID")
FOLDER_ID = os.getenv("FOLDER_ID")
DOWNLOAD_DIR = os.path.abspath("downloads")

# Error tracking
MAX_UPLOAD_RETRIES = 3
MAX_SHEET_RETRIES = 2
DOWNLOAD_TIMEOUT = 120

# ------------------ GOOGLE API ------------------
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file"
]

try:
    credentials = Credentials.from_service_account_file("credentials.json", scopes=SCOPES)
    gs_client = gspread.authorize(credentials)
    sheet = gs_client.open_by_key(SHEET_ID).sheet1
    drive_service = build("drive", "v3", credentials=credentials)
    print("✅ Google API khởi tạo thành công")
except Exception as e:
    print(f"❌ Lỗi khởi tạo Google API: {e}")
    raise


# ------------------ LOCAL FOLDER ------------------
def ensure_local_folder(folder_name: str) -> str:
    """Tạo folder local, trả về đường dẫn"""
    path = os.path.join(DOWNLOAD_DIR, folder_name)
    try:
        os.makedirs(path, exist_ok=True)
        return path
    except Exception as e:
        print(f"❌ Lỗi tạo folder {path}: {e}")
        raise


# ------------------ GOOGLE DRIVE ------------------
def drive_folder_exists(folder_name: str, parent_id: str) -> Optional[str]:
    """Kiểm tra folder có tồn tại trên Drive không"""
    try:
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
    except Exception as e:
        print(f"❌ Lỗi kiểm tra folder trên Drive: {e}")
        return None


def upload_folder_to_drive(local_folder: str, parent_drive_id: str, retry_count: int = 0) -> Optional[str]:
    """Upload folder lên Drive (bỏ qua .zip và _extracted) với retry"""
    folder_name = os.path.basename(local_folder)
    
    try:
        # Kiểm tra folder đã tồn tại
        folder_id = drive_folder_exists(folder_name, parent_drive_id)
        if folder_id:
            print(f"Folder '{folder_name}' đã tồn tại → bỏ qua upload")
            return folder_id

        # Tạo folder mới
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

        # Upload từng item
        for item in os.listdir(local_folder):
            item_path = os.path.join(local_folder, item)

            # Bỏ qua zip và _extracted
            if item.lower().endswith(".zip") or item == "_extracted":
                continue

            try:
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
            except Exception as e:
                print(f"⚠️ Lỗi upload item '{item}': {e}")
                # Tiếp tục upload các file khác
                continue

        return folder_id

    except Exception as e:
        if retry_count < MAX_UPLOAD_RETRIES:
            print(f"⚠️ Lỗi upload folder (lần {retry_count + 1}): {e}. Thử lại sau 5s...")
            time.sleep(5)
            return upload_folder_to_drive(local_folder, parent_drive_id, retry_count + 1)
        else:
            print(f"❌ Upload folder thất bại sau {MAX_UPLOAD_RETRIES} lần: {e}")
            return None


def upload_extracted_contents(local_folder: str, parent_drive_id: str) -> Tuple[int, int]:
    """
    Upload nội dung _extracted lên Drive
    Returns: (success_count, fail_count)
    """
    extracted_dir = os.path.join(local_folder, "_extracted")
    if not os.path.exists(extracted_dir):
        print("⚠️ Không tìm thấy thư mục _extracted")
        return (0, 0)

    success_count = 0
    fail_count = 0

    for item in os.listdir(extracted_dir):
        item_path = os.path.join(extracted_dir, item)
        
        try:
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
                success_count += 1
            elif os.path.isdir(item_path):
                result = upload_folder_to_drive(item_path, parent_drive_id)
                if result:
                    success_count += 1
                else:
                    fail_count += 1
        except Exception as e:
            print(f"❌ Lỗi upload '{item}': {e}")
            fail_count += 1

    return (success_count, fail_count)


# ------------------ UTILS ------------------
def wait_for_downloads(folder: str, timeout: int = DOWNLOAD_TIMEOUT) -> bool:
    """Chờ download hoàn tất"""
    start = time.time()
    while time.time() - start < timeout:
        try:
            downloading = [f for f in os.listdir(folder) if f.endswith(".crdownload")]
            if not downloading:
                return True
            time.sleep(1)
        except Exception as e:
            print(f"⚠️ Lỗi khi check download: {e}")
            time.sleep(1)
    return False


def extract_zip_file(local_folder: str) -> Tuple[int, int]:
    """
    Giải nén tất cả file .zip vào _extracted và XÓA FILE ZIP
    Returns: (success_count, fail_count)
    """
    extracted_dir = os.path.join(local_folder, "_extracted")
    os.makedirs(extracted_dir, exist_ok=True)

    success_count = 0
    fail_count = 0

    # Lấy danh sách file zip trước (tránh modify list khi iterate)
    zip_files = [f for f in os.listdir(local_folder) 
                 if os.path.isfile(os.path.join(local_folder, f)) and f.lower().endswith(".zip")]

    for item in zip_files:
        item_path = os.path.join(local_folder, item)
        try:
            with zipfile.ZipFile(item_path, "r") as zip_ref:
                zip_ref.extractall(extracted_dir)
            
            # XÓA FILE ZIP SAU KHI GIẢI NÉN THÀNH CÔNG
            os.remove(item_path)
            print(f"✅ Giải nén + xóa '{item}' thành công")
            success_count += 1
        except Exception as e:
            print(f"❌ Lỗi giải nén '{item}': {e}")
            fail_count += 1

    return (success_count, fail_count)


def parse_date_range(args) -> Optional[Tuple[datetime, datetime]]:
    """Parse date range từ arguments"""
    try:
        from_date = datetime.strptime(args[0], "%d/%m/%Y")
        to_date = datetime.strptime(args[1], "%d/%m/%Y")
        return (from_date, to_date)
    except Exception as e:
        print(f"❌ Lỗi parse date: {e}")
        return None


def save_backup_data(data: List, folder: str, filename: str = "backup_data.json"):
    """Lưu data backup ra file JSON"""
    try:
        backup_path = os.path.join(folder, filename)
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"💾 Đã backup data vào {backup_path}")
        return backup_path
    except Exception as e:
        print(f"❌ Lỗi backup data: {e}")
        return None


def get_file_id_from_url(url: str) -> Optional[str]:
    """
    Trích xuất file ID từ download URL
    Ví dụ: https://pic1s.com/download.php?id=12345 → 12345
    """
    try:
        if "id=" in url:
            return url.split("id=")[-1].split("&")[0]
        return None
    except:
        return None


def check_file_exists(local_folder: str, file_id: str) -> bool:
    """
    Kiểm tra file đã tồn tại trong folder (bao gồm cả variants)
    Tìm kiếm: file_id.*, file_id (1).*, etc.
    """
    try:
        for item in os.listdir(local_folder):
            # Bỏ qua thư mục _extracted
            if item == "_extracted":
                continue
                
            item_lower = item.lower()
            # Check exact match hoặc variants: fp_123.zip, fp_123 (1).zip, etc.
            if file_id.lower() in item_lower:
                return True
        return False
    except Exception as e:
        print(f"⚠️ Lỗi kiểm tra file tồn tại: {e}")
        return False


# ------------------ AUTO LOGIN ------------------
def auto_login(driver, username: str = "it@targetmedia.vn", password: str = "Target@28042009") -> bool:
    """Đăng nhập tự động vào pic1s.com"""
    try:
        driver.get("https://pic1s.com/login.php")

        # Nhập username
        username_input = WebDriverWait(driver, 20).until(
            EC.presence_of_element_located((By.NAME, "username"))
        )
        username_input.clear()
        username_input.send_keys(username)

        # Nhập password
        password_input = driver.find_element(By.NAME, "password")
        password_input.clear()
        password_input.send_keys(password)

        # Click submit
        login_button = driver.find_element(By.CSS_SELECTOR, "button[type='submit']")
        login_button.click()

        # Chờ login thành công
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.XPATH, "//a[contains(@href,'/user.php?do=logout')]"))
        )
        print("✅ Đăng nhập tự động thành công")
        return True

    except Exception as e:
        print(f"❌ Lỗi đăng nhập: {e}")
        print(traceback.format_exc())
        return False


# ------------------ CRAWL DATA ------------------
def crawl_data_with_tracking(
    driver, 
    from_date: datetime, 
    to_date: datetime,
    local_folder: str
) -> Tuple[List[List[str]], List[str], Set[str]]:
    """
    Crawl data với tracking lỗi và duplicate detection
    Returns: (all_data, failed_downloads, downloaded_ids)
    """
    driver.get("https://pic1s.com/purchased.php")
    all_data = []
    failed_downloads = []
    downloaded_ids = set()  # Track đã download
    skipped_duplicates = 0
    skipped_existing = 0
    current_page = 1
    stop_crawl = False

    while True:
        print(f"🔎 Đang crawl trang {current_page}...")
        
        try:
            rows = driver.find_elements(By.CSS_SELECTOR, "table.table-bordered tbody tr")
            if not rows:
                print("⚠️ Không tìm thấy dữ liệu trên trang")
                break

            for row in rows:
                try:
                    cols = row.find_elements(By.TAG_NAME, "td")
                    if len(cols) <= 1:
                        continue

                    # Parse ngày
                    try:
                        ngay_tai_text = cols[4].text.strip()
                        ngay_tai_str = ngay_tai_text.split(" ")[-1].strip()
                        ngay_tai = datetime.strptime(ngay_tai_str, "%d/%m/%Y")
                    except Exception as e:
                        print(f"⚠️ Lỗi parse ngày: {cols[4].text} ({e})")
                        continue

                    # Kiểm tra điều kiện ngày
                    if ngay_tai < from_date:
                        stop_crawl = True
                        break

                    if from_date <= ngay_tai <= to_date:
                        file_id = cols[1].text.strip()
                        row_data = [
                            cols[0].text.strip(),
                            file_id,
                            cols[3].text.strip(),
                            cols[4].text.strip(),
                            cols[5].text.strip()
                        ]
                        all_data.append(row_data)

                        # SKIP NẾU ĐÃ DOWNLOAD TRONG SESSION NÀY
                        if file_id in downloaded_ids:
                            print(f"⏭️ Skip duplicate trong session: {file_id}")
                            skipped_duplicates += 1
                            continue

                        # SKIP NẾU FILE ĐÃ TỒN TẠI TRONG FOLDER
                        if check_file_exists(local_folder, file_id):
                            print(f"⏭️ Skip file đã tồn tại: {file_id}")
                            skipped_existing += 1
                            downloaded_ids.add(file_id)
                            continue

                        # Download file
                        try:
                            download_btn = cols[-1].find_element(By.TAG_NAME, "a")

                            # Ẩn chat widget
                            driver.execute_script("""
                                const iframe = document.getElementById('chat-widget-minimized');
                                if (iframe) iframe.style.display = 'none';
                            """)

                            # Scroll và click
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", download_btn)
                            time.sleep(0.5)

                            try:
                                download_btn.click()
                            except:
                                driver.execute_script("arguments[0].click();", download_btn)

                            # ĐÁNH DẤU ĐÃ DOWNLOAD
                            downloaded_ids.add(file_id)
                            print(f"✅ Download: {file_id}")
                            time.sleep(1)

                        except Exception as e:
                            error_msg = f"ID {file_id} - {str(e)[:50]}"
                            failed_downloads.append(error_msg)
                            print(f"❌ Lỗi download: {error_msg}")

                except Exception as e:
                    print(f"⚠️ Lỗi xử lý row: {e}")
                    continue

            if stop_crawl:
                print("✅ Dữ liệu hết trong khoảng cần tìm")
                break

            # Chuyển trang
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
                print("✅ Hết trang")
                break

        except Exception as e:
            print(f"❌ Lỗi crawl trang {current_page}: {e}")
            break

    # Thống kê
    if skipped_duplicates > 0:
        print(f"⏭️ Đã bỏ qua {skipped_duplicates} file trùng lặp trong session")
    if skipped_existing > 0:
        print(f"⏭️ Đã bỏ qua {skipped_existing} file đã tồn tại")

    return (all_data, failed_downloads, downloaded_ids)


def prepare_sheet_data(data: List[List[str]], existing_rows: int) -> List[List]:
    """Chuẩn bị data để ghi vào Sheet"""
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
    return data_with_stt


def write_to_sheet_with_retry(data: List[List], retry_count: int = 0) -> bool:
    """Ghi data vào Sheet với retry"""
    try:
        sheet.append_rows(data, value_input_option='RAW')
        print(f"✅ Ghi {len(data)} dòng vào Sheet thành công")
        return True
    except Exception as e:
        if retry_count < MAX_SHEET_RETRIES:
            print(f"⚠️ Lỗi ghi Sheet (lần {retry_count + 1}): {e}. Thử lại...")
            time.sleep(3)
            return write_to_sheet_with_retry(data, retry_count + 1)
        else:
            print(f"❌ Ghi Sheet thất bại sau {MAX_SHEET_RETRIES} lần: {e}")
            return False


async def upload_with_retry(
    update: Update,
    local_folder: str,
    folder_name: str
) -> Tuple[bool, str]:
    """
    Upload file lên Drive với retry
    Returns: (success, message)
    """
    try:
        # Giải nén VÀ XÓA ZIP
        await update.message.reply_text("📦 Đang giải nén file...")
        extract_success, extract_fail = extract_zip_file(local_folder)
        await update.message.reply_text(
            f"✅ Giải nén: {extract_success} thành công, {extract_fail} thất bại\n"
            f"🗑️ Đã xóa {extract_success} file .zip"
        )

        # Upload
        await update.message.reply_text("☁️ Đang upload lên Drive...")
        
        for attempt in range(MAX_UPLOAD_RETRIES):
            try:
                # Tạo/tìm folder
                drive_folder_id = drive_folder_exists(folder_name, FOLDER_ID)
                if not drive_folder_id:
                    drive_folder_id = upload_folder_to_drive(local_folder, FOLDER_ID)
                
                if not drive_folder_id:
                    raise Exception("Không thể tạo folder trên Drive")

                # Upload nội dung
                upload_success, upload_fail = upload_extracted_contents(local_folder, drive_folder_id)
                
                success_msg = f"☁️ Upload Drive: {upload_success} thành công"
                if upload_fail > 0:
                    success_msg += f", {upload_fail} thất bại"
                
                await update.message.reply_text(success_msg)
                return (True, success_msg)

            except Exception as e:
                if attempt < MAX_UPLOAD_RETRIES - 1:
                    await update.message.reply_text(
                        f"⚠️ Lỗi upload (lần {attempt + 1}): {str(e)[:100]}\nThử lại sau 5s..."
                    )
                    time.sleep(5)
                else:
                    error_msg = f"❌ Upload thất bại sau {MAX_UPLOAD_RETRIES} lần"
                    await update.message.reply_text(error_msg)
                    return (False, error_msg)

    except Exception as e:
        error_msg = f"❌ Lỗi upload process: {e}"
        await update.message.reply_text(error_msg)
        return (False, error_msg)


# ------------------ HANDLE CRAWL ------------------
async def handle_crawl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handler chính với error handling đầy đủ"""
    driver = None
    
    try:
        # Validate input
        date_range = parse_date_range(context.args)
        if not date_range:
            await update.message.reply_text(
                "❌ Sai cú pháp. Ví dụ: /crawl 01/09/2025 10/09/2025"
            )
            return
        
        from_date, to_date = date_range
        safe_from = context.args[0].replace("/", "-")
        safe_to = context.args[1].replace("/", "-")
        folder_name = f"{safe_from}_{safe_to}"
        
        # Tạo folder
        try:
            local_folder = ensure_local_folder(folder_name)
        except Exception as e:
            await update.message.reply_text(f"❌ Lỗi tạo folder local: {e}")
            return

        await update.message.reply_text(
            f"🔎 Bắt đầu crawl từ {context.args[0]} → {context.args[1]}"
        )

        # Setup driver
        try:
            options = webdriver.ChromeOptions()
            options.add_argument("--start-maximized")
            options.add_argument("--disable-blink-features=AutomationControlled")
            prefs = {"download.default_directory": local_folder}
            options.add_experimental_option("prefs", prefs)
            driver = webdriver.Chrome(options=options)
            print("✅ Chrome driver khởi tạo thành công")
        except Exception as e:
            await update.message.reply_text(f"❌ Lỗi khởi tạo Chrome: {e}")
            return

        # Login
        await update.message.reply_text("🔐 Đang đăng nhập...")
        if not auto_login(driver):
            await update.message.reply_text("❌ Đăng nhập thất bại, dừng crawl")
            return
        await update.message.reply_text("✅ Đăng nhập thành công")

        # Crawl
        await update.message.reply_text("🔍 Đang crawl dữ liệu...")
        data, failed_downloads, downloaded_ids = crawl_data_with_tracking(
            driver, from_date, to_date, local_folder
        )

        if not data:
            await update.message.reply_text("⚠️ Không tìm thấy dữ liệu trong khoảng ngày này")
            return

        await update.message.reply_text(
            f"✅ Crawl xong {len(data)} dòng dữ liệu\n"
            f"📥 Đã download {len(downloaded_ids)} file unique"
        )

        # Ghi Sheet
        await update.message.reply_text("📝 Đang ghi vào Google Sheet...")
        try:
            existing_rows = len(sheet.get_all_values()) - 1
            data_with_stt = prepare_sheet_data(data, existing_rows)
            
            if write_to_sheet_with_retry(data_with_stt):
                await update.message.reply_text(f"✅ Đã ghi {len(data)} dòng vào Sheet")
            else:
                # Backup nếu ghi Sheet thất bại
                backup_path = save_backup_data(data_with_stt, local_folder)
                await update.message.reply_text(
                    f"⚠️ Lỗi ghi Sheet, đã backup vào:\n{backup_path}"
                )
        except Exception as e:
            backup_path = save_backup_data(data, local_folder)
            await update.message.reply_text(
                f"❌ Lỗi ghi Sheet: {str(e)[:100]}\n💾 Đã backup data"
            )

        # Download & Upload
        if wait_for_downloads(local_folder):
            await update.message.reply_text("✅ Tải file hoàn tất")
            success, msg = await upload_with_retry(update, local_folder, folder_name)
        else:
            await update.message.reply_text("⚠️ Timeout chờ download, có thể thiếu file")

        # Báo cáo lỗi download
        if failed_downloads:
            error_count = len(failed_downloads)
            error_preview = "\n".join([f"• {item}" for item in failed_downloads[:5]])
            if error_count > 5:
                error_preview += f"\n... và {error_count - 5} lỗi khác"
            
            await update.message.reply_text(
                f"⚠️ {error_count} file không download được:\n{error_preview}"
            )
            
            # Lưu danh sách lỗi
            error_log_path = os.path.join(local_folder, "failed_downloads.txt")
            with open(error_log_path, "w", encoding="utf-8") as f:
                f.write("\n".join(failed_downloads))
            await update.message.reply_text(f"📄 Chi tiết lỗi: {error_log_path}")

        await update.message.reply_text("🎉 Hoàn thành!")

    except Exception as e:
        error_msg = f"❌ Lỗi nghiêm trọng: {str(e)[:200]}"
        await update.message.reply_text(error_msg)
        print(f"CRITICAL ERROR:\n{traceback.format_exc()}")

    finally:
        # Cleanup driver
        if driver:
            try:
                driver.quit()
                print("✅ Chrome driver đã đóng")
            except Exception as e:
                print(f"⚠️ Lỗi khi đóng driver: {e}")


# ------------------ MAIN ------------------
def main():
    """Khởi động bot"""
    try:
        # Tạo download directory
        if not os.path.exists(DOWNLOAD_DIR):
            os.makedirs(DOWNLOAD_DIR)
            print(f"✅ Tạo folder download: {DOWNLOAD_DIR}")

        # Validate env variables
        if not all([BOT_TOKEN, SHEET_ID, FOLDER_ID]):
            raise ValueError("Thiếu biến môi trường: BOT_TOKEN, SHEET_ID, hoặc FOLDER_ID")

        # Build application
        app = Application.builder().token(BOT_TOKEN).build()
        app.add_handler(CommandHandler("crawl", handle_crawl))

        print("🤖 Bot đang chạy...")
        print(f"📁 Download folder: {DOWNLOAD_DIR}")
        print(f"📊 Google Sheet ID: {SHEET_ID}")
        print(f"☁️ Drive Folder ID: {FOLDER_ID}")
        
        app.run_polling()

    except Exception as e:
        print(f"❌ Lỗi khởi động bot: {e}")
        print(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()