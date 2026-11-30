import base64
import io
import os
import requests
from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import sync_playwright

BOOKING_URL = "https://webook.com/blustore/ar/events/afc-elite-al-hilal-vs-al-ain-17635907/book"
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
STORAGE_STATE_B64 = os.environ.get("WEBOOK_STORAGE_STATE", "").strip()
BASE_IMAGE_PATH = "last_map.png"
STATE_FILE = "auth_state.json"


def send_telegram_photo(image_bytes: bytes, caption: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("تنبيه: لم يتم ضبط TELEGRAM_BOT_TOKEN أو TELEGRAM_CHAT_ID في Secrets.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    files = {"photo": ("map_update.png", image_bytes, "image/png")}
    data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption}
    resp = requests.post(url, data=data, files=files, timeout=20)
    resp.raise_for_status()


def crop_center_map(img: Image.Image) -> Image.Image:
    w, h = img.size
    return img.crop((int(w * 0.15), int(h * 0.22), int(w * 0.85), int(h * 0.88)))


def images_significantly_different(img1: Image.Image, img2: Image.Image, threshold: float = 1.8) -> bool:
    diff = ImageChops.difference(img1.convert("RGB"), img2.convert("RGB"))
    stat = ImageStat.Stat(diff)
    return (sum(stat.mean) / len(stat.mean)) > threshold


def main():
    if STORAGE_STATE_B64:
        with open(STATE_FILE, "wb") as f:
            f.write(base64.b64decode(STORAGE_STATE_B64))

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        context_args = {
            "viewport": {"width": 1366, "height": 900},
            "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        }
        if os.path.exists(STATE_FILE):
            context_args["storage_state"] = STATE_FILE

        context = browser.new_context(**context_args)
        page = context.new_page()
        page.goto(BOOKING_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(6000)

        full_screenshot = page.screenshot(full_page=False)
        current_cropped = crop_center_map(Image.open(io.BytesIO(full_screenshot)))

        if not os.path.exists(BASE_IMAGE_PATH):
            current_cropped.save(BASE_IMAGE_PATH)
            print("تم حفظ الصورة المرجعية الأولى (last_map.png).")
        else:
            base_cropped = Image.open(BASE_IMAGE_PATH)
            if images_significantly_different(base_cropped, current_cropped):
                print("تم رصد تغيير في الخريطة!")
                current_cropped.save(BASE_IMAGE_PATH)
                send_telegram_photo(
                    full_screenshot,
                    "🚨 تحديث في خريطة مباراة الهلال والعين! تغيرت حالة المقاعد الآن."
                )
            else:
                print("لا يوجد تغيير في الخريطة.")

        browser.close()
        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)


if __name__ == "__main__":
    main()
