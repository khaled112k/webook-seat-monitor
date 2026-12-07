"""مراقب مربعات الاتحاد (ديربي جدة) على سيرفرات GitHub.

كل تشغيل يمر بخطوات مرقمة. أي خطوة تفشل ترسل لك صورة للشاشة على تيليجرام مع اسم الخطوة والسبب:
  1 فتح صفحة الحجز          5 رسم الخريطة
  2 إغلاق نوافذ الكوكيز      6 تحديد أماكن الأقسام
  3 اختيار الفريق            7 المراقبة (لقطة كل 5 ثواني)
  4 ظهور إطار الخريطة

التشغيل الواحد يستمر مدة عشوائية (من RUN_MIN_MINUTES إلى RUN_MAX_MINUTES) ثم يتوقف،
وقبل نهايته بـ OVERLAP_MINUTES يبدأ التشغيل التالي تلقائيًا حتى موعد STOP_AT.
الصفحة تتحدّث كل ~10 دقائق (عشوائيًا بين 85% و95% منها لأن مدة الحجز 10 دقائق).

الأقسام المراقبة: sections_ittihad.txt . مواقعها: sections_ittihad.json (نسبية لإطار الخريطة).
"""
import io
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageStat

def load_settings():
    """يقرأ settings.txt ويضعها كقيم افتراضية للمتغيرات (متغيرات البيئة الصريحة تتقدم عليها)."""
    f = Path(__file__).resolve().parent / "settings.txt"
    keys = {"المباراة": "EVENT_URL", "الاسم": "EVENT_NAME", "الفريق": "TEAM", "الأقسام": "WATCH", "النهاية": "STOP_AT"}
    if not f.exists():
        return
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        name = keys.get(k)
        if not name:
            raise SystemExit("settings.txt: اسم غير معروف «%s» (المسموح: %s)" % (k, "، ".join(keys)))
        if name == "STOP_AT" and v:
            v = v.replace(" ", "T") + ("" if re.search(r"[+-]\d\d:\d\d$|Z$", v) else ":00+03:00" if v.count(":") == 1 else "+03:00")
        if name == "WATCH" or v:
            os.environ.setdefault(name, v)


load_settings()
import webook_monitor as wm  # noqa: E402  (يقرأ TEAM وغيره من البيئة عند الاستيراد)

# ======================================================================
# 1) الإعدادات
# ======================================================================
HERE = Path(__file__).resolve().parent
EVENT_URL = os.environ.get("EVENT_URL") or "https://webook.com/ar/sa/jeddah/sports-event/events/rsl-26-27-the-jeddah-derby-ittihad-vs-ahli/book"
SECTIONS_FILE = HERE / (os.environ.get("SECTIONS_FILE") or "sections_ittihad.txt")
POSITIONS_FILE = HERE / (os.environ.get("POSITIONS_FILE") or "sections_ittihad.json")
wm.EVENT_URL = EVENT_URL
wm.EVENT_NAME = os.environ.get("EVENT_NAME") or "الاتحاد والأهلي"

SHOT_EVERY = float(os.environ.get("SHOT_EVERY") or 5)                       # ثواني بين اللقطات
REFRESH_MINUTES = float(os.environ.get("REFRESH_MINUTES") or 10)            # مدة الحجز
REFRESH_RANGE = (0.85, 0.95)                                                # التحديث بعد 85%-95% منها
RUN_MIN = float(os.environ.get("RUN_MIN_MINUTES") or 270)                   # مدة التشغيل الواحد (عشوائية)
RUN_MAX = float(os.environ.get("RUN_MAX_MINUTES") or 320)
OVERLAP_MINUTES = float(os.environ.get("OVERLAP_MINUTES") or 8)             # يبدأ التالي قبل النهاية بهذه المدة
STOP_AT = datetime.fromisoformat(os.environ.get("STOP_AT") or "2026-12-11T21:00:00+03:00")
RIYADH = timezone(timedelta(hours=3))

MAP_W = 700            # عرض إطار الخريطة وقت أخذ المواقع
MIN_STD = 8            # أقل تباين لاعتبار الخريطة مرسومة (الرمادي الفاضي = 0)
FAIL_PHOTO_GAP = 20 * 60   # لا نكرر صورة نفس الخطوة أكثر من مرة كل 20 دقيقة
REARM_MINUTES = float(os.environ.get("REARM_MINUTES") or 30)   # تنبيه جديد لنفس القسم فقط بعد أن يبقى رماديًا هذه المدة
NOTIFIED = {x.strip() for x in (os.environ.get("NOTIFIED") or "").split(",") if x.strip()}   # أقسام تم التنبيه عنها (تنتقل للتشغيل التالي)
GREY_SINCE = {}

STEPS = {1: "فتح صفحة الحجز", 2: "إغلاق نوافذ الكوكيز", 3: "اختيار الفريق", 4: "ظهور إطار الخريطة",
         5: "رسم الخريطة", 6: "تحديد أماكن الأقسام", 7: "المراقبة"}

MAP_BOX_JS = """() => {
  let best = null;
  for (const f of document.querySelectorAll('iframe')) {
    if (!(f.src || '').includes('seatcloud')) continue;
    const r = f.getBoundingClientRect();
    const a = r.width * r.height;
    if (a > 0 && (!best || a > best.w * best.h)) best = {x: r.x, y: r.y, w: r.width, h: r.height};
  }
  return best;
}"""


# ======================================================================
# 2) صورة الفشل
# ======================================================================
_last_photo = {}


def page_text(page, n=300):
    try:
        return " ".join(page.locator("body").inner_text(timeout=5000).split())[:n]
    except Exception:
        return ""


def warn(page, step, why):
    """يطبع ويرسل صورة الشاشة (مرة كل FAIL_PHOTO_GAP لكل خطوة) مع اسم الخطوة والسبب."""
    print(time.strftime("%H:%M:%S"), "الخطوة %d (%s): %s" % (step, STEPS[step], why))
    if time.time() - _last_photo.get(step, 0) < FAIL_PHOTO_GAP:
        return
    _last_photo[step] = time.time()
    try:
        url = page.url if page is not None else EVENT_URL
    except Exception:
        url = EVENT_URL
    caption = ("❌ الخطوة %d: %s\n%s\n🔗 %s" % (step, STEPS[step], why, url))[:1000]
    png = None
    if page is not None:
        try:
            png = page.screenshot(scale="css", timeout=15000)
        except Exception:
            png = None
    if png:
        wm.tg("sendPhoto", {"caption": caption}, {"photo": ("step%d.png" % step, png)}) or wm.tg("sendMessage", {"text": caption})
    else:
        wm.tg("sendMessage", {"text": caption})


def fail(page, step, why):
    warn(page, step, why)
    return False


# ======================================================================
# 3) الخطوات 1-6: فتح الصفحة وتجهيز الخريطة
# ======================================================================
def step1_open(page):
    try:
        resp = page.goto(EVENT_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        return fail(page, 1, "تعذر فتح الصفحة: %s %s" % (type(e).__name__, str(e).splitlines()[0][:150]))
    page.wait_for_timeout(5000)
    status = resp.status if resp else 0
    try:
        title = page.title()
    except Exception:
        title = ""
    text = page_text(page, 600)
    if status in (403, 429) or re.search(r"just a moment|attention required|access denied|verify you are human|التحقق من أنك", title + " " + text, re.I):
        return fail(page, 1, "ويبوك/Cloudflare منع الصفحة أو طلب فحص أمان (HTTP %s). العنوان: %s" % (status, title[:80]))
    if "تسجيل الدخول أو انشاء حساب" in text:
        return fail(page, 1, "الجلسة انتهت: حدّث السر WEBOOK_STATE بكوكيز جديدة")
    return True


def step2_popups(page):
    try:
        wm.dismiss_popups(page)
    except Exception as e:
        return fail(page, 2, "خطأ أثناء إغلاق النوافذ: %s" % type(e).__name__)
    return True


def step3_team(page):
    if "أي فريق ستشجع" not in page_text(page, 3000):
        return True   # الفريق مختار مسبقًا للحساب
    if not wm.TEAM:
        return fail(page, 3, "الحساب ما اختار فريق وTEAM غير مضبوط")
    if not wm.choose_team(page):
        return fail(page, 3, "تعذر اختيار الفريق «%s»" % wm.TEAM)
    wm.dismiss_popups(page)
    return True


def map_box(page):
    try:
        return page.evaluate(MAP_BOX_JS)
    except Exception:
        return None


def step4_frame(page, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        b = map_box(page)
        if b and b["w"] >= 300 and b["h"] >= 200:
            return b
        page.wait_for_timeout(2000)
    n = sum(1 for f in page.frames if "seatcloud" in f.url)
    fail(page, 4, "إطار الخريطة ما ظهر خلال %d ثانية (إطارات seatcloud: %d). النص: %s" % (timeout, n, page_text(page, 150)))
    return None


def frame_std(img, box):
    x0, y0 = max(0, int(box["x"])), max(0, int(box["y"]))
    x1, y1 = min(img.width, int(box["x"] + box["w"])), min(img.height, int(box["y"] + box["h"]))
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return ImageStat.Stat(img.crop((x0, y0, x1, y1)).convert("L")).stddev[0]


def step5_render(page, box, timeout=90):
    """ينتظر رسم الخريطة داخل الإطار. يرجّع (الصورة، الإطار) أو None."""
    end = time.time() + timeout
    while time.time() < end:
        img = wm.take_screenshot(page)
        if frame_std(img, box) >= MIN_STD:
            wm.dismiss_popups(page)         # نافذة شرح اختيار المقعد تظهر بعد رسم الخريطة
            page.wait_for_timeout(1500)
            box = map_box(page) or box
            return wm.take_screenshot(page), box
        page.wait_for_timeout(2000)
    fail(page, 5, "الخريطة ما انرسمت خلال %d ثانية (الإطار فاضي/رمادي)" % timeout)
    return None


def load_relative():
    data = json.loads(POSITIONS_FILE.read_text(encoding="utf-8"))
    return {wm.normalize(k): tuple(v) for k, v in data.items() if not k.startswith("_")}


def watched(rel):
    raw = os.environ.get("WATCH") or (SECTIONS_FILE.read_text(encoding="utf-8") if SECTIONS_FILE.exists() else "")
    names = list(dict.fromkeys(wm.normalize(x) for x in raw.replace("\n", ",").split(",") if x.strip()))
    unknown = [n for n in names if n not in rel]
    if unknown:
        raise SystemExit("أقسام غير موجودة في %s: %s" % (POSITIONS_FILE.name, ", ".join(unknown)))
    if not names:
        raise SystemExit("sections_ittihad.txt فاضي")
    return names


def place(rel, names, box, positions):
    """يحوّل المواقع النسبية إلى مواقع على الشاشة حسب مكان الإطار وحجمه (يعدّل القاموس نفسه)."""
    k = box["w"] / MAP_W
    positions.clear()
    for n in names:
        x, y = rel[n]
        positions[n] = (int(round(box["x"] + x * k)), int(round(box["y"] + y * k)))
    return k


def step6_positions(page, rel, names, box, positions):
    k = place(rel, names, box, positions)
    if not 0.6 <= k <= 1.6:
        return fail(page, 6, "حجم إطار الخريطة غير متوقع (%dx%d، المقياس %.2f)" % (box["w"], box["h"], k))
    ratio = box["h"] / box["w"]
    if abs(ratio / (574 / 700) - 1) > 0.25:
        warn(page, 6, "شكل إطار الخريطة مختلف عن المتوقع (%dx%d): قد تكون مواقع الأقسام غير دقيقة" % (box["w"], box["h"]))
    for n, (x, y) in positions.items():
        if not (box["x"] <= x <= box["x"] + box["w"] and box["y"] <= y <= box["y"] + box["h"]):
            return fail(page, 6, "القسم %s خارج إطار الخريطة (%d,%d)" % (n, x, y))
    return True


def open_all(page, rel, names, positions):
    """الخطوات 1-6. يرجّع (الصورة، الإطار) عند النجاح أو None."""
    if not step1_open(page) or not step2_popups(page) or not step3_team(page):
        return None
    box = step4_frame(page)
    if not box:
        return None
    got = step5_render(page, box)
    if not got:
        return None
    img, box = got
    if not step6_positions(page, rel, names, box, positions):
        return None
    return img, box


# ======================================================================
# 4) وضع المعايرة (--snap): صورة بإطار أحمر على الأقسام المراقبة
# ======================================================================
def snap():
    from playwright.sync_api import sync_playwright
    rel = load_relative()
    names = watched(rel)
    positions = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, proxy=wm.PROXY, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = wm.make_context(browser, os.environ.get("WEBOOK_STATE", "")).new_page()
        got = open_all(page, rel, names, positions)
        browser.close()
    if not got:
        return 1
    img, box = got
    d = ImageDraw.Draw(img)
    d.rectangle((box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"]), outline=(0, 255, 0), width=2)
    for n in names:
        d.rectangle(wm.box_of(positions[n]), outline=(255, 40, 40), width=3)
    out = io.BytesIO()
    img.crop((max(0, int(box["x"]) - 20), max(0, int(box["y"]) - 20), min(img.width, int(box["x"] + box["w"]) + 20),
              min(img.height, int(box["y"] + box["h"]) + 20))).save(out, "PNG")
    caption = "📐 معايرة: الأخضر = إطار الخريطة، الأحمر = الأقسام المراقبة (%s)" % "، ".join(names)
    return 0 if wm.tg("sendPhoto", {"caption": caption}, {"photo": ("snap.png", out.getvalue())}) else 1


# ======================================================================
# 5) الخطوة 7: المراقبة والتشغيل التالي
# ======================================================================
def trigger_next():
    if datetime.now(RIYADH) >= STOP_AT - timedelta(minutes=30):
        print("لا تشغيل جديد: اقترب موعد المباراة")
        return
    try:
        r = subprocess.run(["gh", "workflow", "run", "ittihad.yml", "-f", "mode=watch", "-f", "notified=" + ",".join(sorted(NOTIFIED))], capture_output=True, text=True, timeout=60)
        print("بدء التشغيل التالي:", r.returncode, (r.stdout + r.stderr).strip()[:200])
        if r.returncode:
            wm.tg("sendMessage", {"text": "⚠️ تعذر بدء التشغيل التالي تلقائيًا: " + (r.stdout + r.stderr).strip()[:300]})
    except Exception as e:
        print("تعذر بدء التشغيل التالي:", type(e).__name__)
        wm.tg("sendMessage", {"text": "⚠️ تعذر بدء التشغيل التالي تلقائيًا: " + type(e).__name__})


def launch(p):
    browser = p.chromium.launch(headless=True, proxy=wm.PROXY, args=["--no-sandbox", "--disable-dev-shm-usage"])
    return browser, wm.make_context(browser, os.environ.get("WEBOOK_STATE", "")).new_page()


def send_drop_alert(names_dropped, img, positions):
    """تنبيه طرح تذاكر: اسم المباراة، جملة الطرح، الأقسام، ثم رابط المباراة (مع صورة الخريطة)."""
    text = "🎟 %s\n✅ تم طرح دفعة لجماهير %s\n\n📍 المربعات المطروحة: %s\n\n🔗 رابط المباراة:\n%s" % (
        wm.EVENT_NAME, wm.TEAM or "الاتحاد", "، ".join(names_dropped), EVENT_URL)
    print(time.strftime("%H:%M:%S"), text.replace("\n", " | "))
    photo = wm.make_alert_image(img, positions, names_dropped)
    wm.tg("sendPhoto", {"caption": text}, {"photo": ("alert.png", photo)}) or wm.tg("sendMessage", {"text": text})


def dedupe(changed, img, positions):
    """لا يكرر التنبيه: القسم المنبَّه عنه يُتجاهل حتى يبقى رماديًا REARM_MINUTES ثم يتلوّن من جديد."""
    now = time.time()
    for n in positions:
        if wm.is_colored(img, positions[n]):
            GREY_SINCE.pop(n, None)
        elif now - GREY_SINCE.setdefault(n, now) >= REARM_MINUTES * 60:
            NOTIFIED.discard(n)
    out = []
    for n, k in changed:
        if k != "نزلت تذاكر":
            print("تغيّر بدون تنبيه:", n, k)
        elif n in NOTIFIED:
            print("تنبيه مكرر تم تجاهله:", n)
        else:
            NOTIFIED.add(n)
            out.append((n, k))
    return out


def send_changes(changed, img, positions):
    drops = [n for n, k in changed if k == "نزلت تذاكر"]
    if drops:
        send_drop_alert(drops, img, positions)
    other = [(n, k) for n, k in changed if k != "نزلت تذاكر"]
    if other:
        wm.send_alert(other, img, positions)


def run():
    from playwright.sync_api import sync_playwright
    rel = load_relative()
    names = watched(rel)
    stop = STOP_AT.timestamp()
    if time.time() >= stop:
        print("انتهت فترة المراقبة (موعد المباراة)")
        return 0
    minutes = random.uniform(RUN_MIN, RUN_MAX)
    end = min(time.time() + minutes * 60, stop)
    next_at = end - OVERLAP_MINUTES * 60
    next_started = end >= stop     # لو هذا آخر تشغيل ما نبدأ تشغيل جديد
    print("الأقسام المراقبة:", ", ".join(names))
    print("مدة هذا التشغيل: %.0f دقيقة" % ((end - time.time()) / 60))
    positions, frame_key = {}, None
    detector = wm.Detector(names, positions)
    ok, last_open, gap, fails, errs = False, 0.0, 0.0, 0, 0
    announced = False
    with sync_playwright() as p:
        browser, page = launch(p)
        while time.time() < end:
            t0 = time.time()
            if not next_started and t0 >= next_at:
                next_started = True
                trigger_next()
            try:
                if not ok or t0 - last_open >= gap:                 # تحديث الصفحة كل ~10 دقائق (عشوائي)
                    last_open = time.time()
                    gap = REFRESH_MINUTES * 60 * random.uniform(*REFRESH_RANGE)
                    got = open_all(page, rel, names, positions)
                    ok = bool(got)
                    if not ok:
                        fails += 1
                        time.sleep(min(30 * fails, 300))
                        continue
                    fails = 0
                    key = tuple(round(box_v) for box_v in (got[1]["x"], got[1]["y"], got[1]["w"], got[1]["h"]))
                    if key != frame_key:                            # الإطار تحرّك أو تغيّر حجمه: مرجع جديد
                        frame_key, detector.base = key, None
                        print("إطار الخريطة:", key)
                    img = got[0]
                else:
                    img = wm.take_screenshot(page)
                    if frame_std(img, {"x": frame_key[0], "y": frame_key[1], "w": frame_key[2], "h": frame_key[3]}) < MIN_STD:
                        print("لقطة فاضية")
                        time.sleep(SHOT_EVERY)
                        continue
                errs = 0
                changed = detector.update(img)
                if not announced:                                   # أول لقطة بعد فتح المراقبة: لو القسم ملوّن فتذاكره موجودة الآن
                    announced = True
                    now = [(n, "نزلت تذاكر") for n in names if wm.is_colored(img, positions[n])]
                    changed = now + [c for c in changed if c[0] not in {n for n, _ in now}]
                changed = dedupe(changed, img, positions)
                if changed:
                    send_changes(changed, img, positions)
            except Exception as e:
                errs += 1
                ok = False
                warn(page, 7, "خطأ أثناء المراقبة: %s %s" % (type(e).__name__, str(e).splitlines()[0][:150] if str(e) else ""))
                if errs >= 3:                                       # المتصفح يمكن انهار: نعيد تشغيله
                    try:
                        browser.close()
                    except Exception:
                        pass
                    browser, page = launch(p)
                    errs = 0
                time.sleep(10)
            time.sleep(max(0.0, SHOT_EVERY - (time.time() - t0)))
        browser.close()
    print("انتهت مدة التشغيل.")
    return 0


if __name__ == "__main__":
    sys.exit(snap() if "--snap" in sys.argv else run())
