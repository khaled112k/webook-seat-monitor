"""مراقب خريطة ويبوك (مباراة الهلال × العين).

يفتح صفحة الحجز، ويصوّر الخريطة كل 5 ثواني، وإذا تغيّر شكل قسم من الأقسام المراقبة
يرسل لك تنبيه تيليجرام بصورة مكبّرة وإطار أحمر على القسم. يحدّث الصفحة كل 10 دقائق
لأن مدة الحجز 10 دقائق.

الملفات:
  webook_monitor.py  هذا السكربت
  sections.txt       الأقسام المراقبة مفصولة بفاصلة (مثال: S40,S43,S9)
  sections.json      مواقع مراكز الأقسام بالبكسل (للشاشة 1400x1400)
  .github/workflows/monitor.yml  التشغيل على GitHub

الأسرار (Settings > Secrets and variables > Actions):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  بوت تيليجرام ومحادثتك الخاصة
  WEBOOK_STATE                          كوكيز حسابك بصيغة JSON (من Cookie-Editor)
"""
import io
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

# ======================================================================
# 1) الإعدادات: هنا تعدّل
# ======================================================================
HERE = Path(__file__).resolve().parent
EVENT_URL = os.environ.get("EVENT_URL") or "https://webook.com/ar/events/afc-elite-al-hilal-vs-al-ain-17635907/book"
EVENT_NAME = os.environ.get("EVENT_NAME") or "الهلال والعين"   # الاسم الظاهر في التنبيه
VIEWPORT = {"width": 1400, "height": 1400}  # لا تغيّره بدون تحديث sections.json
SECTIONS_FILE = HERE / (os.environ.get("SECTIONS_FILE") or "sections.txt")      # الأقسام المراقبة
POSITIONS_FILE = HERE / (os.environ.get("POSITIONS_FILE") or "sections.json")   # مواقع الأقسام على الخريطة
PROXY = {"server": os.environ["PROXY_SERVER"],                                  # بروكسي اختياري (من أسرار GitHub)
         "username": os.environ.get("PROXY_USERNAME", ""),
         "password": os.environ.get("PROXY_PASSWORD", "")} if os.environ.get("PROXY_SERVER") else None

SHOT_EVERY = float(os.environ.get("SHOT_EVERY") or 5)                 # ثواني بين اللقطات
REFRESH_EVERY = float(os.environ.get("REFRESH_MINUTES") or 10) * 60   # تحديث الصفحة (مدة الحجز 10 دقائق)


def next_refresh_gap():
    """مدة عشوائية قريبة من 10 دقائق (من 90% إلى 100% منها) حتى لا يتجاوز الحجز مهلته."""
    return REFRESH_EVERY * random.uniform(0.9, 1.0)
RUN_MINUTES = float(os.environ.get("RUN_MINUTES") or 345)             # مدة تشغيل واحدة قبل الخروج

RIYADH = timezone(timedelta(hours=3))
HOURS = (int(os.environ.get("START_HOUR") or 12), int(os.environ.get("END_HOUR") or 23))  # ساعات المراقبة بتوقيت الرياض
TEST_MINUTES = 10         # مدة التشغيل لو وُجد selftest.txt (وضع التجربة: يعمل بأي وقت)

BOX_W, BOX_H = 24, 20     # نصف عرض/ارتفاع المنطقة المقارنة حول مركز القسم
PIXEL_DELTA = 40          # أقل فرق لون (0-255) لاعتبار البكسل "تغيّر"
CHANGE_FRAC = 0.04        # نسبة البكسلات المتغيّرة داخل القسم لاعتباره تغيّر
CONFIRM_FRAMES = 2        # لازم يثبت التغيّر على هذا العدد من اللقطات المتتالية (يتجاهل الوميض)
SAT_MIN, VAL_MIN, COLOR_FRAC = 0.35, 0.25, 0.12   # تعريف "قسم ملوّن" = تذاكر متاحة
CROP = {"left": 130, "right": 70, "top": 130, "bottom": 130, "zoom": 2}  # قص وتكبير صورة التنبيه
MAX_FAILS = 5             # عدد محاولات فتح الخريطة الفاشلة المتتالية قبل التوقف


# ======================================================================
# 2) الأقسام والمواقع
# ======================================================================
def window_end(now=None):
    """نهاية فترة المراقبة اليوم (وقت UNIX) لو الوقت الحالي داخل الساعات، وإلا None."""
    now = now or datetime.now(RIYADH)
    start = now.replace(hour=HOURS[0], minute=0, second=0, microsecond=0)
    end = now.replace(hour=HOURS[1], minute=0, second=0, microsecond=0)
    return end.timestamp() if start <= now < end else None


def normalize(name):
    """S9 و s09 و S09 كلها تصير S09. الأقسام الرقمية (101) تبقى كما هي."""
    name = name.strip().upper()
    m = re.fullmatch(r"S(\d+)", name)
    return f"S{int(m.group(1)):02d}" if m else name


RELATIVE = False   # True لو المواقع محسوبة من زاوية إطار الخريطة (sections_ittihad.json)
REL_POSITIONS = {}


def load_positions():
    """يقرأ المواقع. لو الملف فيه "_relative_to_map_frame" فالمواقع نسبية لإطار الخريطة،
    وتتحوّل لمواقع على الشاشة بعد فتح الخريطة (apply_frame_offset)."""
    global RELATIVE, REL_POSITIONS
    data = json.loads(POSITIONS_FILE.read_text(encoding="utf-8"))
    RELATIVE = bool(data.pop("_relative_to_map_frame", False))
    pos = {normalize(k): tuple(v) for k, v in data.items() if not k.startswith("_")}
    REL_POSITIONS = dict(pos)
    return pos


def apply_frame_offset(positions, offset):
    """يحوّل المواقع النسبية إلى مواقع على الشاشة حسب مكان إطار الخريطة (يعدّل القاموس نفسه)."""
    if not RELATIVE or offset is None:
        return
    ox, oy = offset[0], offset[1]
    k = offset[2] if len(offset) > 2 else 1.0
    for n, (x, y) in REL_POSITIONS.items():
        positions[n] = (int(ox + x * k), int(oy + y * k))


def watched_sections(positions):
    """الأقسام المراقبة من متغير WATCH أو sections.txt. غير المعروف يوقف التشغيل برسالة واضحة."""
    raw = os.environ.get("WATCH") or (SECTIONS_FILE.read_text(encoding="utf-8") if SECTIONS_FILE.exists() else "")
    names = [normalize(x) for x in raw.replace("\n", ",").split(",") if x.strip()]
    unknown = [n for n in names if n not in positions]
    if unknown:
        raise SystemExit("أقسام غير موجودة في sections.json: " + ", ".join(unknown))
    if not names:
        raise SystemExit("sections.txt فاضي")
    return list(dict.fromkeys(names))


# ======================================================================
# 3) كشف التغيّر
# ======================================================================
def box_of(pos, w=BOX_W, h=BOX_H):
    x, y = pos
    return (x - w, y - h, x + w, y + h)


def change_fraction(a, b, pos):
    """نسبة البكسلات اللي تغيّر لونها بوضوح بين الصورتين داخل مربع القسم."""
    box = box_of(pos)
    d = ImageChops.difference(a.crop(box), b.crop(box))
    r, g, bl = d.split()
    strongest = ImageChops.lighter(ImageChops.lighter(r, g), bl)
    hist = strongest.point(lambda v: 255 if v > PIXEL_DELTA else 0).histogram()
    return hist[255] / max(sum(hist), 1)


def is_colored(img, pos):
    """هل القسم ملوّن (تشبّع وسطوع كافيين)؟ الملوّن = فيه تذاكر."""
    _, sat, val = img.crop(box_of(pos, 16, 12)).convert("HSV").split()
    mask = ImageChops.multiply(sat.point(lambda x: 255 if x >= SAT_MIN * 255 else 0),
                               val.point(lambda x: 255 if x >= VAL_MIN * 255 else 0))
    hist = mask.histogram()
    return hist[255] / max(sum(hist), 1) >= COLOR_FRAC


def is_blank(img, positions, names):
    """لقطة سوداء/فاضية (الخريطة ما انرسمت بعد)؟ نقيس تباين البكسلات داخل مربعات الأقسام المراقبة."""
    best = max(ImageStat.Stat(img.crop(box_of(positions[n])).convert("L")).stddev[0] for n in names)
    return best < 6


class Detector:
    """يقارن كل لقطة بالمرجع. التغيّر يثبت بعد CONFIRM_FRAMES لقطات متتالية ثم يتحدّث المرجع."""

    def __init__(self, names, positions):
        self.names, self.positions = names, positions
        self.base = None
        self.streak = {n: 0 for n in names}

    def update(self, img):
        """يرجّع قائمة (القسم، النوع) للأقسام اللي ثبت تغيّرها في هذه اللقطة."""
        if self.base is None:
            self.base = img.copy()
            return []
        changed = []
        for n in self.names:
            pos = self.positions[n]
            if change_fraction(self.base, img, pos) >= CHANGE_FRAC:
                self.streak[n] += 1
            else:
                self.streak[n] = 0
            if self.streak[n] >= CONFIRM_FRAMES:
                was, now = is_colored(self.base, pos), is_colored(img, pos)
                kind = "نزلت تذاكر" if now and not was else "رجع غير متاح" if was and not now else "تغيّر"
                changed.append((n, kind))
                self.base.paste(img.crop(box_of(pos)), box_of(pos))  # المرجع الجديد
                self.streak[n] = 0
        return changed


# ======================================================================
# 4) تيليجرام وصورة التنبيه
# ======================================================================
def tg(method, fields, files=None):
    """يرسل طلبًا لتيليجرام لمحادثتك الخاصة فقط (التوكن لا يُطبع)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TG_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("TG_CHAT_ID")
    if not (token and chat):
        print("(تيليجرام غير مضبوط: TELEGRAM_BOT_TOKEN و TELEGRAM_CHAT_ID)")
        return False
    fields = dict(fields, chat_id=chat)
    try:
        if files:
            boundary = uuid.uuid4().hex
            body = b""
            for k, v in fields.items():
                body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, (name, data) in files.items():
                body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\n'
                         f'Content-Type: image/png\r\n\r\n').encode() + data + b"\r\n"
            body += f"--{boundary}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", body,
                                         {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                         urllib.parse.urlencode(fields).encode())
        urllib.request.urlopen(req, timeout=30)
        return True
    except Exception as e:
        print("فشل إرسال تيليجرام:", type(e).__name__)
        return False


def make_alert_image(img, positions, names):
    """إطار أحمر حول كل قسم تغيّر، ثم قص المنطقة حولها وتكبيرها."""
    img = img.copy()
    draw = ImageDraw.Draw(img)
    for n in names:
        draw.rectangle(box_of(positions[n]), outline=(255, 40, 40), width=3)
    xs = [positions[n][0] for n in names]
    ys = [positions[n][1] for n in names]
    box = (max(0, min(xs) - CROP["left"]), max(0, min(ys) - CROP["top"]),
           min(img.width, max(xs) + CROP["right"]), min(img.height, max(ys) + CROP["bottom"]))
    crop = img.crop(box)
    crop = crop.resize((crop.width * CROP["zoom"], crop.height * CROP["zoom"]), Image.LANCZOS)
    out = io.BytesIO()
    crop.save(out, "PNG")
    return out.getvalue()


def send_alert(changed, img, positions):
    kinds = {k for _, k in changed}
    if "نزلت تذاكر" in kinds:
        title = f"🎟 طرح تذاكر {EVENT_NAME}"
    elif kinds == {"رجع غير متاح"}:
        title = f"⛔ رجعت أقسام غير متاحة ({EVENT_NAME})"
    else:
        title = f"🔔 تغيّر في خريطة {EVENT_NAME}"
    text = f"{title}\n\n📍 الفئات: " + "، ".join(n for n, _ in changed) + f"\n\n🔗 رابط المباراة:\n{EVENT_URL}"
    print(time.strftime("%H:%M:%S"), text.replace("\n", " | "))
    photo = make_alert_image(img, positions, [n for n, _ in changed])
    tg("sendPhoto", {"caption": text}, {"photo": ("alert.png", photo)}) or tg("sendMessage", {"text": text})


# ======================================================================
# 5) فتح الخريطة
# ======================================================================
def make_context(browser, raw):
    """سياق متصفح مسجّل الدخول من الكوكيز (JSON من Cookie-Editor أو {"cookies": [...]})."""
    ctx = browser.new_context(viewport=VIEWPORT, device_scale_factor=1, locale="ar-SA")
    if not raw:
        print("تنبيه: WEBOOK_STATE غير مضبوط، سأفتح الصفحة بدون تسجيل دخول")
        return ctx
    data = json.loads(raw)
    items = data.get("cookies", []) if isinstance(data, dict) else data
    same_site = {"no_restriction": "None", "none": "None", "lax": "Lax", "strict": "Strict"}
    added = 0
    for c in items:
        try:
            ss = same_site.get(str(c.get("sameSite", "")).lower(), "Lax")
            exp = c.get("expires", c.get("expirationDate"))
            ctx.add_cookies([{
                "name": str(c["name"]), "value": str(c["value"]), "domain": str(c["domain"]),
                "path": str(c.get("path") or "/"),
                "expires": float(exp) if exp not in (None, "", False) and not c.get("session") else -1,
                "httpOnly": bool(c.get("httpOnly")),
                "secure": bool(c.get("secure")) or ss == "None",
                "sameSite": ss,
            }])
            added += 1
        except Exception:
            pass  # كوكي ناقص: نتجاوزه
    print("كوكيز محمّلة:", added, "من", len(items))
    return ctx


def dismiss_popups(page):
    """يقفل نافذة الكوكيز ونافذة شرح اختيار المقعد (الثانية داخل إطار الخريطة)."""
    for name in ["رفض الكل الغير ضروري", "حسناً", "حسنا"]:
        for frame in list(page.frames):
            try:
                frame.get_by_text(name, exact=True).first.click(timeout=2500)
                page.wait_for_timeout(1200)
                break
            except Exception:
                pass


TEAM = os.environ.get("TEAM", "")   # مثال: الاتحاد. لو ظهرت صفحة "أي فريق ستشجع؟" يختاره (الاختيار نهائي في ويبوك)


def choose_team(page):
    """لو الحساب ما اختار فريق لهذه المباراة: يختار TEAM ويوافق ويكمل. يرجّع True لو اختار."""
    if not TEAM:
        return False
    try:
        if "أي فريق ستشجع" not in page.locator("body").inner_text(timeout=3000):
            return False
        page.get_by_text(TEAM, exact=True).first.click(timeout=5000)
        page.wait_for_timeout(800)
        box = page.get_by_role("checkbox").first
        try:
            box.check(timeout=3000)
        except Exception:
            page.get_by_text("أوافق على", exact=False).first.click(timeout=3000)
        page.wait_for_timeout(500)
        page.get_by_text("اختر التذاكر", exact=True).last.click(timeout=5000)
        page.wait_for_timeout(5000)
        print("اخترت الفريق:", TEAM)
        return True
    except Exception as e:
        print("تعذر اختيار الفريق:", type(e).__name__)
        return False


MAP_W = 700   # عرض إطار الخريطة وقت أخذ المواقع (المواقع تتكبّر/تصغر لو اختلف العرض)


def map_frame_offset(page):
    """زاوية إطار الخريطة الظاهر (الأكبر) على الشاشة (x, y, scale) أو None.
    في الصفحة إطارات seatcloud مخفية بحجم 0، فنختار الأكبر مساحة."""
    try:
        b = page.evaluate("""() => {
            let best = null;
            for (const f of document.querySelectorAll('iframe')) {
                if (!(f.src || '').includes('seatcloud')) continue;
                const r = f.getBoundingClientRect();
                if (r.width * r.height > 0 && (!best || r.width * r.height > best.w * best.h))
                    best = {x: r.x, y: r.y, w: r.width, h: r.height};
            }
            return best;
        }""")
    except Exception:
        return None
    if not b:
        return None
    print("إطار الخريطة: x=%d y=%d عرض=%d ارتفاع=%d" % (b["x"], b["y"], b["w"], b["h"]))
    return (b["x"], b["y"], b["w"] / MAP_W)


def find_map_frame(page, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        for frame in page.frames:
            if "seatcloud" in frame.url:
                return frame
        time.sleep(1)
    return None


def open_map(page, settle_ms=8000):
    """يفتح (أو يحدّث) صفحة الحجز ويجهّز الخريطة. يرجّع: ok / login / blocked."""
    page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    dismiss_popups(page)
    choose_team(page)
    frame = find_map_frame(page)
    if not frame:
        try:
            text = page.locator("body").inner_text(timeout=5000)
        except Exception:
            text = ""
        return "login" if "تسجيل الدخول" in text else "blocked"
    page.wait_for_timeout(settle_ms)   # ينتظر رسم الخريطة
    dismiss_popups(page)               # نافذة الشرح تظهر بعد تحميل الخريطة
    page.wait_for_timeout(1500)
    return "ok"


def take_screenshot(page):
    page.mouse.move(2, 2)  # نبعد الماوس حتى لا يلوّن قسمًا بالتحويم
    return Image.open(io.BytesIO(page.screenshot(scale="css"))).convert("RGB")


def startup_check(img, positions, names):
    """تجربة: إن وُجد selftest.txt يرسل تنبيهًا تجريبيًا لقسم واحد (الصورة الحقيقية بإطار أحمر بدون تلوين)."""
    f = HERE / "selftest.txt"
    if not f.exists():
        return
    n = normalize(f.read_text(encoding="utf-8").split(",")[0])
    if n not in names:
        return
    fake = img.copy()
    ImageDraw.Draw(fake).rectangle(box_of(positions[n]), fill=(30, 200, 90))   # نلوّن القسم أخضر
    d = Detector(names, positions)
    d.update(img)
    d.update(fake)
    hits = d.update(fake)
    if hits:
        send_alert(hits, img, positions)


def send_diagnosis(page):
    """عند فشل الفتح: رسالة نصية فقط (عنوان الصفحة ونصها) بدون لقطات. اللقطات تُرسل فقط عند طرح تذاكر."""
    try:
        title = page.title()
    except Exception:
        title = "?"
    try:
        text = " ".join(page.locator("body").inner_text(timeout=5000).split())[:300]
    except Exception:
        text = ""
    try:
        tg("sendMessage", {"text": ("تشخيص: العنوان=%s | الرابط=%s | النص=%s" % (title, page.url, text))[:1000]})
    except Exception as e:
        print("تعذر إرسال التشخيص:", type(e).__name__)


STATUS_MESSAGES = {
    "ok": "✅ المراقبة شغّالة: فتحت الخريطة وتفحص الأقسام.",
    "blocked": "⚠️ ويبوك/Cloudflare منع فتح الخريطة من سيرفر GitHub. أعيد المحاولة.",
    "login": "⚠️ الجلسة انتهت. حدّث السر WEBOOK_STATE بكوكيز جديدة.",
    "error": "⚠️ خطأ أثناء المراقبة، راجع سجل Actions.",
}


def snap():
    """يفتح الخريطة ويرسل لقطة عليها شبكة إحداثيات (كل 100 بكسل) لمعايرة مواقع الأقسام لفعالية جديدة."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=PROXY, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = make_context(browser, os.environ.get("WEBOOK_STATE", "")).new_page()
        try:
            result = open_map(page)
        except Exception as e:   # مثلًا انقطاع الاتصال أو البروكسي لا يرد
            print("تعذر فتح الصفحة:", type(e).__name__, str(e).splitlines()[0][:200])
            tg("sendMessage", {"text": "⚠️ تعذر فتح الصفحة (" + type(e).__name__ + "): " + str(e).splitlines()[0][:200]})
            browser.close()
            return 1
        if result != "ok":
            tg("sendMessage", {"text": STATUS_MESSAGES[result]})
            send_diagnosis(page)
            browser.close()
            return 1
        img = take_screenshot(page)
        off = map_frame_offset(page)
        browser.close()
    positions = load_positions()
    apply_frame_offset(positions, off)
    draw = ImageDraw.Draw(img)
    for n in watched_sections(positions):   # إطار أحمر على الأقسام المراقبة للتأكد من مواقعها
        draw.rectangle(box_of(positions[n]), outline=(255, 40, 40), width=3)
    try:
        font = ImageFont.load_default(size=16)
    except TypeError:
        font = ImageFont.load_default()
    for v in range(0, 1400, 100):
        draw.line([(v, 0), (v, 1400)], fill=(255, 220, 0), width=1)
        draw.line([(0, v), (1400, v)], fill=(255, 220, 0), width=1)
        for w in range(0, 1400, 100):
            draw.text((v + 2, w + 2), f"{v},{w}", fill=(255, 255, 0), font=font)
    out = io.BytesIO()
    img.save(out, "PNG")
    print("أرسلت لقطة المعايرة")
    return 0 if tg("sendPhoto", {"caption": "📐 لقطة معايرة بشبكة كل 100 بكسل: " + EVENT_URL}, {"photo": ("snap.png", out.getvalue())}) else 1


# ======================================================================
# 6) الحلقة الرئيسية
# ======================================================================
def run():
    from playwright.sync_api import sync_playwright
    positions = load_positions()
    names = watched_sections(positions)
    print("الأقسام المراقبة:", ", ".join(names))
    print("الرابط:", EVENT_URL)
    detector = Detector(names, positions)
    if (HERE / "selftest.txt").exists():            # وضع التجربة: بأي وقت ولمدة قصيرة
        end = time.time() + TEST_MINUTES * 60
    elif os.environ.get("ANYTIME"):                 # تشغيل تجريبي بأي وقت (بدون ساعات المراقبة)
        end = time.time() + RUN_MINUTES * 60
    else:
        limit = window_end()
        if limit is None:
            print("خارج ساعات المراقبة (%02d:00 إلى %02d:00 بتوقيت الرياض)" % HOURS)
            return 0
        end = min(time.time() + RUN_MINUTES * 60, limit)
    status, fails, last_open, code = None, 0, 0.0, 0
    gap = next_refresh_gap()
    started_up = False
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=PROXY, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = make_context(browser, os.environ.get("WEBOOK_STATE", "")).new_page()
        while time.time() < end:
            started = time.time()
            try:
                if started - last_open >= gap:      # تحديث كل ~10 دقائق (عشوائي)
                    result = open_map(page)
                    if result == "ok" and RELATIVE:
                        off = map_frame_offset(page)
                        if off is None:
                            result = "blocked"
                        else:
                            before = dict(positions)
                            apply_frame_offset(positions, off)
                            if positions != before:   # الإطار تحرّك: نبدأ مرجعًا جديدًا
                                print("مكان إطار الخريطة:", off)
                                detector.base = None
                    gap = next_refresh_gap()
                    last_open = time.time() if result == "ok" else time.time() - gap + 60
                    if result != status:
                        tg("sendMessage", {"text": STATUS_MESSAGES[result]})
                        if result != "ok":
                            send_diagnosis(page)
                        status = result
                    fails = 0 if result == "ok" else fails + 1
                    if fails >= MAX_FAILS:
                        print("توقف: فشل فتح الخريطة", MAX_FAILS, "مرات متتالية")
                        code = 3   # يمنع إعادة التشغيل الفوري (الجدولة تعيد المحاولة لاحقًا)
                        break
                    if result != "ok":
                        continue
                img = take_screenshot(page)
                if is_blank(img, positions, names):   # الخريطة ما انرسمت: لا نعتمدها مرجعًا ولا نقارن بها
                    print("لقطة فاضية، أنتظر رسم الخريطة")
                    time.sleep(SHOT_EVERY)
                    continue
                if not started_up:
                    started_up = True
                    startup_check(img, positions, names)
                changed = detector.update(img)
                if changed:
                    send_alert(changed, img, positions)
            except Exception as e:
                print("خطأ:", type(e).__name__, str(e)[:200])
                last_open = 0.0   # نعيد فتح الصفحة في الدورة القادمة
                if status != "error":
                    tg("sendMessage", {"text": STATUS_MESSAGES["error"]})
                    status = "error"
                time.sleep(10)
            time.sleep(max(0.0, SHOT_EVERY - (time.time() - started)))
        browser.close()
    print("انتهت مدة التشغيل.")
    return code


if __name__ == "__main__":
    if "--snap" in sys.argv:
        sys.exit(snap())
    if "--test" in sys.argv:
        print("تم" if tg("sendMessage", {"text": "✅ تجربة تنبيه webook-seat-monitor"}) else "فشل")
    else:
        sys.exit(run())
