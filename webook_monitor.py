# -*- coding: utf-8 -*-
"""ينبّه عندما يصير قسم غير متاح متاحاً في خريطة المقاعد، بالنظر إلى الشاشة فقط.

لا يرسل أي طلب إلى webook أو seatcloud ولا يضغط على شيء.

التشغيل:              python webook_monitor.py
أقسام محددة فقط:      python webook_monitor.py --sections S13-S23,S33
تجربة التنبيه:        python webook_monitor.py --test-alert
"""
import argparse
import ctypes
import io
import os
import sys
import threading
import time
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw

SETTLE_FRAMES = 1        # لقطات تُتجاهل بعد عودة الخريطة (حتى يكتمل تحميلها)
LOST_FRAMES = 3          # لقطات متتالية بلا خريطة قبل التنبيه
RISE = 0.05              # زيادة بكسلات التوفر داخل القسم حتى يُعد متاحاً (5٪)


# ---------------------------------------------------------------- مواقع الأقسام
# إحداثيات (يسار، أعلى، يمين، أسفل) كما قيست من خريطة المملكة أرينا،
# وتُحوّل تلقائياً إلى شاشتك اعتماداً على موضع وحجم أرضية الملعب.
PITCH_REF = (759, 88, 1071, 303)


def build_sections():
    boxes = {}

    def grid(rows, cols):
        for names, (top, bottom) in rows:
            for n, (left, right) in zip(names, cols):
                boxes[f"S{n:02d}"] = (left, top, right, bottom)

    grid([((27, 26, 25), (63, 97)), ((24, 23, 22), (97, 136)), ((21, 20, 19), (136, 185)),
          ((18, 17, 16), (185, 234)), ((15, 14, 13), (234, 284)), ((12, 11, 10), (284, 323)),
          ((9, 8, 7), (323, 356))],
         [(563, 637), (637, 704), (704, 737)])
    grid([((50, 51, 52), (54, 97)), ((53, 54, 55), (97, 143)), ((56, 57, 58), (143, 191)),
          ((59, 60, 61), (191, 237)), ((62, 63, 64), (237, 284)), ((65, 66, 67), (284, 331)),
          ((68, 69, 70), (331, 360))],
         [(1097, 1136), (1136, 1187), (1187, 1257)])
    boxes["S33"] = (873, -15, 916, 12)
    boxes["S47"] = (916, -15, 961, 12)
    return boxes


SECTIONS = build_sections()
# الأقسام التي ظهرت غير متاحة يوم 2026-11-30
DEFAULT = "S07,S10,S11,S13-S23,S25,S33,S47,S53,S54,S56,S57,S59,S60,S62,S63,S65-S70"


def parse_sections(text):
    names = []
    for part in text.upper().replace(" ", "").split(","):
        if not part:
            continue
        ends = [int(x.lstrip("S")) for x in part.split("-")]
        for n in range(ends[0], ends[-1] + 1):
            name = f"S{n:02d}"
            if name not in SECTIONS:
                raise SystemExit(f"Unknown section: {name}. Known: {', '.join(sorted(SECTIONS))}")
            names.append(name)
    return names


# ---------------------------------------------------------------- التحليل
def pitch_mask(rgb):
    """أرضية الملعب الخضراء: ثابتة دائماً."""
    a = rgb.astype(np.int16)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    return (g - r > 30) & (g - b > 30) & (g > 80)


def pitch_box(mask):
    cols, rows = mask.sum(axis=0), mask.sum(axis=1)
    if cols.max() < 40 or rows.max() < 40:
        raise ValueError("pitch not found")
    xs = np.nonzero(cols > cols.max() * 0.3)[0]
    ys = np.nonzero(rows > rows.max() * 0.3)[0]
    return xs[0], ys[0], xs[-1] + 1, ys[-1] + 1


def available_mask(rgb):
    """ملون، أو رمادي فاتح (فئة Silver). الرمادي الغامق = غير متاح."""
    a = rgb.astype(np.int16)
    mx, mn = a.max(axis=2), a.min(axis=2)
    return ((mx - mn > 35) & (mx > 60)) | (mx > 110)


class Detector:
    def __init__(self, reference, names):
        self.ref = reference.astype(np.int16)
        self.pitch = pitch_mask(reference)
        px0, py0, px1, py1 = pitch_box(self.pitch)
        sx = (px1 - px0) / (PITCH_REF[2] - PITCH_REF[0])
        sy = (py1 - py0) / (PITCH_REF[3] - PITCH_REF[1])
        if not 0.9 < sx / sy < 1.1:
            raise ValueError("pitch is partly hidden")
        h, w = reference.shape[:2]
        self.boxes, outside = {}, []
        for name in names:
            l, t, r, b = SECTIONS[name]
            # نقص هامشاً صغيراً حتى لا يدخل لون القسم المجاور
            box = (round(px0 + (l + 3 - PITCH_REF[0]) * sx), round(py0 + (t + 3 - PITCH_REF[1]) * sy),
                   round(px0 + (r - 3 - PITCH_REF[0]) * sx), round(py0 + (b - 3 - PITCH_REF[1]) * sy))
            if box[0] < 0 or box[1] < 0 or box[2] > w or box[3] > h:
                outside.append(name)
            self.boxes[name] = box
        if outside:
            raise ValueError("these sections are outside the selected area: " + ", ".join(outside))
        self.base = self.measure(reference)
        self.reported = set()
        self.prev = set()
        self.settle = 0

    def measure(self, frame):
        mask = available_mask(frame)
        return {n: mask[t:b, l:r].mean() for n, (l, t, r, b) in self.boxes.items()}

    def map_visible(self, frame):
        diff = np.abs(frame.astype(np.int16) - self.ref).max(axis=2)
        return (diff[self.pitch] < 30).mean() >= 0.97

    def reset_after_gap(self):
        self.prev = set()
        self.settle = SETTLE_FRAMES

    def update(self, frame):
        """يعيد الأقسام التي صارت متاحة للتو (ثبتت في لقطتين)."""
        if self.settle > 0:
            self.settle -= 1
            return []
        now = self.measure(frame)
        up = {n for n in now if now[n] - self.base[n] >= RISE}
        fresh = sorted((up & self.prev) - self.reported)
        # إذا رجع القسم غير متاح ننبّه عليه من جديد لاحقاً
        self.reported -= {n for n in now if now[n] - self.base[n] < RISE / 2}
        self.reported |= set(fresh)
        self.prev = up
        return fresh


def annotate(frame, boxes):
    img = Image.fromarray(frame)
    draw = ImageDraw.Draw(img)
    for l, t, r, b in boxes:
        draw.rectangle([l - 4, t - 4, r + 4, b + 4], outline=(255, 0, 0), width=3)
    return img


# ---------------------------------------------------------------- التنبيهات
def telegram_config():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return (token, chat) if token and chat else None


def send_telegram(text, image=None):
    cfg = telegram_config()
    if not cfg:
        return False
    import requests
    token, chat = cfg
    base = f"https://api.telegram.org/bot{token}/"
    try:
        if image is None:
            r = requests.post(base + "sendMessage", data={"chat_id": chat, "text": text}, timeout=15)
        else:
            buf = io.BytesIO()
            image.save(buf, "PNG")
            r = requests.post(base + "sendPhoto", data={"chat_id": chat, "caption": text},
                              files={"photo": ("map.png", buf.getvalue(), "image/png")}, timeout=30)
        if r.ok:
            return True
        print("Telegram error:", r.status_code)
    except Exception as e:  # لا نطبع الرابط لأنه يحتوي التوكن
        print("Telegram failed:", type(e).__name__)
    return False


def beep():
    import winsound
    for _ in range(4):
        winsound.Beep(1500, 250)
        winsound.Beep(1000, 250)


popup_thread = None


def alert(text, image=None):
    global popup_thread
    print(datetime.now().strftime("%H:%M:%S"), "ALERT")
    sent = send_telegram(text, image)
    threading.Thread(target=beep, daemon=True).start()
    if not sent and not (popup_thread and popup_thread.is_alive()):
        # بدون تيليجرام: نافذة على الكمبيوتر (المراقبة تتوقف حتى تغلقها)
        flags = 0x40 | 0x40000 | 0x100000 | 0x80000   # معلومة، فوق الكل، من اليمين لليسار
        popup_thread = threading.Thread(
            target=ctypes.windll.user32.MessageBoxW,
            args=(0, text, "Webook", flags), daemon=True)
        popup_thread.start()


# ---------------------------------------------------------------- الشاشة
def grab(sct, area):
    shot = sct.grab(area)
    return np.array(Image.frombytes("RGB", shot.size, shot.rgb))


def select_area(screen):
    """يعرض لقطة الشاشة وتسحب بالماوس حول الخريطة."""
    import tkinter as tk
    from PIL import ImageTk
    root = tk.Tk()
    root.attributes("-fullscreen", True)
    root.attributes("-topmost", True)
    canvas = tk.Canvas(root, cursor="crosshair", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    photo = ImageTk.PhotoImage(Image.fromarray(screen))
    canvas.create_image(0, 0, image=photo, anchor="nw")
    canvas.create_text(screen.shape[1] // 2, 24, fill="yellow", font=("Segoe UI", 16, "bold"),
                       text="اسحب بالماوس حول الخريطة كاملة (Esc للإلغاء)")
    state = {}

    def down(e):
        state["start"] = (e.x, e.y)
        state["rect"] = canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=3)

    def move(e):
        if "rect" in state:
            canvas.coords(state["rect"], *state["start"], e.x, e.y)

    def up(e):
        x0, y0 = state["start"]
        state["box"] = (min(x0, e.x), min(y0, e.y), max(x0, e.x), max(y0, e.y))
        root.destroy()

    canvas.bind("<ButtonPress-1>", down)
    canvas.bind("<B1-Motion>", move)
    canvas.bind("<ButtonRelease-1>", up)
    root.bind("<Escape>", lambda e: root.destroy())
    root.focus_force()
    root.mainloop()
    return state.get("box")


def cursor_inside(area):
    class P(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = P()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return (area["left"] <= p.x < area["left"] + area["width"]
            and area["top"] <= p.y < area["top"] + area["height"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sections", default=DEFAULT, help="مثال: S13-S23,S33")
    ap.add_argument("--interval", type=float, default=20, help="ثوانٍ بين اللقطات")
    ap.add_argument("--test-alert", action="store_true")
    args = ap.parse_args()
    names = parse_sections(args.sections)

    if args.test_alert:
        alert("تجربة: مراقب تذاكر ويبوك يعمل ✅")
        if popup_thread:
            popup_thread.join()
        else:
            time.sleep(3)
        return

    ctypes.windll.shcore.SetProcessDpiAwareness(2)   # تطابق الإحداثيات مع تكبير ويندوز
    import mss

    print("Telegram:", "ON" if telegram_config() else "OFF (desktop popup + sound only)")
    print("Switch to Chrome now. Screenshot in 6 seconds...")
    time.sleep(6)
    screen_capture = getattr(mss, "MSS", None) or mss.mss   # الاسم الجديد ثم القديم
    with screen_capture() as sct:
        mon = sct.monitors[1]                        # الشاشة الرئيسية
        screen = grab(sct, mon)
        box = select_area(screen)
        if not box or box[2] - box[0] < 100 or box[3] - box[1] < 100:
            sys.exit("No area selected.")
        x0, y0, x1, y1 = box
        area = {"left": mon["left"] + x0, "top": mon["top"] + y0, "width": x1 - x0, "height": y1 - y0}
        reference = screen[y0:y1, x0:x1]
        try:
            det = Detector(reference, names)
        except ValueError as e:
            sys.exit(f"Cannot start: {e}. Show the whole zoomed-out map and try again.")
        # صورة للمربعات حتى تتأكد أنها على الأقسام الصحيحة
        check = annotate(reference, det.boxes.values())
        check.save("check_sections.png")
        print(f"Watching {len(names)} sections. Check that check_sections.png boxes are correct.")

        # يمنع الكمبيوتر والشاشة من النوم أثناء المراقبة
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
        print("Bring Chrome to the front and keep the mouse off the map. Ctrl+C to stop.")
        time.sleep(8)

        lost, lost_alerted = 0, False
        while True:
            time.sleep(args.interval)
            now = datetime.now().strftime("%H:%M:%S")
            if popup_thread and popup_thread.is_alive():
                continue
            if cursor_inside(area):
                print(now, "paused: mouse is over the map")
                det.prev = set()
                continue
            frame = grab(sct, area)
            if not det.map_visible(frame):
                lost += 1
                det.prev = set()
                print(now, "map not visible", lost)
                if lost >= LOST_FRAMES and not lost_alerted:
                    lost_alerted = True
                    alert("⚠️ الخريطة لم تعد ظاهرة (انتهت الجلسة أو تغطّت النافذة). "
                          "المراقبة متوقفة حتى تعيد عرض الخريطة كاملة.", Image.fromarray(frame))
                continue
            if lost:
                lost, lost_alerted = 0, False
                det.reset_after_gap()
                print(now, "map is back")
            fresh = det.update(frame)
            print(now, "ok", ("NEW: " + ", ".join(fresh)) if fresh else "")
            if fresh:
                alert(f"🎟️ صارت متاحة: {', '.join(fresh)}\nافتح صفحة الحجز الآن ({now}).",
                      annotate(frame, [det.boxes[n] for n in fresh]))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
