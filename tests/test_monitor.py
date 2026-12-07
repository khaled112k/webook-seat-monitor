"""اختبارات بدون إنترنت: كشف التغيّر على خريطة مرسومة."""
import io
import os
import sys
import unittest

from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import webook_monitor as m  # noqa: E402

POS = m.load_positions()
NAMES = m.watched_sections(POS)


def fake_map(colored=()):
    img = Image.new("RGB", (1400, 1400), (30, 30, 30))
    d = ImageDraw.Draw(img)
    for n, (x, y) in POS.items():
        d.rectangle((x - 22, y - 18, x + 22, y + 18), fill=(45, 45, 45))
        if n in colored:
            d.rectangle((x - 22, y - 18, x + 22, y + 18), fill=(35, 90, 100))
            d.rectangle((x - 10, y - 5, x + 10, y + 5), fill=(40, 200, 230))
    return img


class Tests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(m.normalize("s9"), "S09")
        self.assertEqual(m.normalize("101"), "101")
        self.assertEqual(NAMES, ["S40", "S43", "S27", "S26", "S09", "S52", "S51"])

    def run_frames(self, *frames):
        det = m.Detector(NAMES, POS)
        return [det.update(f) for f in frames]

    def test_no_change(self):
        self.assertEqual(self.run_frames(*[fake_map()] * 4), [[]] * 4)

    def test_every_watched_section(self):
        for n in NAMES:
            f = fake_map([n])
            self.assertEqual(self.run_frames(fake_map(), f, f, f), [[], [], [(n, "نزلت تذاكر")], []], n)

    def test_unwatched_section_ignored(self):
        f = fake_map(["S54"])
        self.assertEqual(self.run_frames(fake_map(), f, f, f), [[]] * 4)

    def test_single_frame_flash_ignored(self):
        self.assertEqual(self.run_frames(fake_map(), fake_map(["S40"]), fake_map(), fake_map()), [[]] * 4)

    def test_two_sections_together_and_back(self):
        on, off = fake_map(["S40", "S52"]), fake_map()
        got = self.run_frames(off, on, on, off, off)
        self.assertEqual({n for n, _ in got[2]}, {"S40", "S52"})
        self.assertEqual({k for _, k in got[4]}, {"رجع غير متاح"})

    def test_alert_image_covers_all_changed(self):
        png = m.make_alert_image(fake_map(["S40", "S09"]), POS, ["S40", "S09"])
        self.assertGreater(Image.open(io.BytesIO(png)).height, 800)

    def test_blank_frame_detected(self):
        self.assertTrue(m.is_blank(Image.new("RGB", (1400, 1400), (0, 0, 0)), POS, NAMES))
        img = fake_map()
        d = ImageDraw.Draw(img)
        for n in NAMES:   # نص القسم يعطي تباينًا كما في الخريطة الحقيقية
            x, y = POS[n]
            d.rectangle((x - 8, y - 4, x + 8, y + 4), fill=(200, 200, 200))
        self.assertFalse(m.is_blank(img, POS, NAMES))

    def test_working_hours(self):
        from datetime import datetime
        day = lambda h, mi=0: datetime(2026, 12, 6, h, mi, tzinfo=m.RIYADH)
        self.assertIsNone(m.window_end(day(11, 59)))
        self.assertIsNotNone(m.window_end(day(12)))
        self.assertEqual(m.window_end(day(22, 59)), day(23).timestamp())
        self.assertIsNone(m.window_end(day(23)))
        self.assertIsNone(m.window_end(day(2)))

    def test_unknown_section(self):
        os.environ["WATCH"] = "S999"
        try:
            with self.assertRaises(SystemExit):
                m.watched_sections(POS)
        finally:
            del os.environ["WATCH"]


if __name__ == "__main__":
    unittest.main()


class IttihadTests(unittest.TestCase):
    def test_relative_positions(self):
        from pathlib import Path
        old = m.POSITIONS_FILE
        try:
            m.POSITIONS_FILE = Path(m.HERE / "sections_ittihad.json")
            pos = m.load_positions()
            self.assertTrue(m.RELATIVE)
            self.assertEqual(pos["322"], (395, 59))
            m.apply_frame_offset(pos, (560, 214))
            self.assertEqual(pos["322"], (955, 273))
            det = m.Detector(["322"], pos)
            img = Image.new("RGB", (1400, 1400), (45, 45, 45))
            on = img.copy()
            ImageDraw.Draw(on).rectangle((935, 258, 975, 288), fill=(160, 40, 90))
            self.assertEqual([det.update(f) for f in (img, on, on)], [[], [], [("322", "نزلت تذاكر")]])
        finally:
            m.POSITIONS_FILE = old
            m.load_positions()
