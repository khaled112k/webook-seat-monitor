import io
import os
import requests
from PIL import Image, ImageChops, ImageStat
from playwright.sync_api import sync_playwright

BOOKING_URL = "https://webook.com/blustore/ar/events/afc-elite-al-hilal-vs-al-ain-17635907/book"
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
WEBOOK_EMAIL = os.environ.get("WEBOOK_EMAIL", "").strip()
WEBOOK_PASSWORD = os.environ.get("WEBOOK_PASSWORD", "").strip()
BASE_IMAGE_PATH = "last_map.png"


def send_telegram_photo(image_bytes: bytes, caption: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    files = {"photo": ("map_update.png", image_bytes, "image/png")}
    data = {"chat_id": TELEGRAM_CHAT_ID, "caption": caption}
    requests.post(url, data=data, files=files, timeout=20).raise_for_status()


def crop_center_map(img: Image.Image) -> Image.Image:
    w, h = img.size
    return img.crop((int(w * 0.15), int(h * 0.22), int(w * 0.85), int(h * 0.88)))


def images_significantly_different(img1: Image.Image, img2: Image.Image, threshold: float = 1.8) -> bool:
    diff = ImageChops.difference(img1.convert("RGB"), img2.convert("RGB"))
    stat = ImageStat.Stat(diff)
    return (sum(stat.mean) / len(stat.mean)) > threshold


def dismiss_cookie_banner(page):
    """إغلاق نافذة الكوكيز بالضغط على قبول الكل"""
    try:
        accept_btn = page.get_by_role("button", name="قبول الكل")
        if accept_btn.is_visible(timeout=5000):
            accept_btn.click()
            page.wait_for_timeout(1500)
            print("تم تخطي نافذة الكوكيز.")
    except Exception:
        pass


def try_auto_login(page):
    """الانتقال لشاشة البريد وتعبئة بيانات تسجيل الدخول"""
    if not WEBOOK_EMAIL or not WEBOOK_PASSWORD:
        return

    # 1. الضغط على زر "تابع باستخدام البريد الإلكتروني" إن ظهر
    try:
        continue_email_btn = page.get_by_role("button", name="تابع باستخدام البريد الإلكتروني")
        if continue_email_btn.is_visible(timeout=4000):
            continue_email_btn.click()
            page.wait_for_timeout(2000)
    except Exception:
        pass

    # 2. إدخال البريد الإلكتروني
    email_input = page.locator('input[type="email"], input[name="email"]').first
    if email_input.is_visible(timeout=4000):
        email_input.fill(WEBOOK_EMAIL)
        next_btn = page.locator('button[type="submit"]').first
        if next_btn.is_visible():
            next_btn.click()
            page.wait_for_timeout(2500)

    # 3. إدخال كلمة المرور والضغط على تسجيل الدخول
    pass_input = page.locator('input[type="password"]').first
    if pass_input.is_visible(timeout=5000):
        pass_input.fill(WEBOOK_PASSWORD)
        page.wait_for_timeout(1500)
        submit_btn = page.locator('button[type="submit"]').first
        if submit_btn.is_visible():
            submit_btn.click()
            page.wait_for_timeout(6000)


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1366, "height": 900},
            locale="ar-SA",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        page = context.new_page()
        page.goto(BOOKING_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4000)

        # الخطوة 1: تخطي نافذة الكوكيز
        dismiss_cookie_banner(page)

        # الخطوة 2: تعبئة بيانات تسجيل الدخول
        try_auto_login(page)
        page.wait_for_timeout(5000)

        full_screenshot = page.screenshot(full_page=False)

        # التحقق مما إذا كانت الصفحة متوقفة عند تسجيل الدخول أو reCAPTCHA
        if page.locator('input[type="password"]').is_visible():
            print("توقف السكربت عند شاشة تسجيل الدخول بسبب reCAPTCHA أو تحقق أمني.")
            send_telegram_photo(
                full_screenshot,
                "⚠️ تخطى الكوكيز وأدخل البيانات، لكنه توقف عند reCAPTCHA في شاشة الدخول."
            )
            browser.close()
            return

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


if __name__ == "__main__":
    main()
