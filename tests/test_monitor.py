"""اختبارات على خريطة مرسومة (لا تتصل بأي موقع ولا تلتقط الشاشة)."""
import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import webook_monitor as m  # noqa: E402

DX, DY = -543, 40                      # إزاحة الإحداثيات داخل الصورة المرسومة
TEAL, LABEL, SILVER = (35, 70, 75), (40, 200, 230), (190, 190, 190)


def fake_map(available=(), label=LABEL, tint=TEAL):
    img = np.full((420, 735, 3), 30, np.uint8)
    l, t, r, b = m.PITCH_REF
    img[t + DY:b + DY, l + DX:r + DX] = (80, 160, 35)
    for name, (l, t, r, b) in m.SECTIONS.items():
        l, t, r, b = l + DX, t + DY, r + DX, b + DY
        img[t + 1:b - 1, l + 1:r - 1] = 45
        if name in available:
            img[t + 1:b - 1, l + 1:r - 1] = tint
            cy, cx = (t + b) // 2, (l + r) // 2
            img[cy - 5:cy + 5, cx - 10:cx + 10] = label
    return img


class DetectorTests(unittest.TestCase):
    def setUp(self):
        self.names = m.parse_sections(m.DEFAULT)
        self.det = m.Detector(fake_map(), self.names)

    def run_frames(self, *frames):
        return [self.det.update(f) for f in frames]

    def test_default_sections(self):
        self.assertEqual(len(self.names), 31)
        self.assertEqual(m.parse_sections("s13-s15,S33"), ["S13", "S14", "S15", "S33"])
        with self.assertRaises(SystemExit):
            m.parse_sections("S99")

    def test_no_change_no_alert(self):
        self.assertEqual(self.run_frames(*[fake_map()] * 4), [[]] * 4)

    def test_every_section_is_detected_once(self):
        for name in self.names:
            self.det = m.Detector(fake_map(), self.names)
            f = fake_map([name])
            self.assertEqual(self.run_frames(f, f, f), [[], [name], []], name)

    def test_single_frame_flash_is_ignored(self):
        got = self.run_frames(fake_map(), fake_map(["S18"]), fake_map(), fake_map())
        self.assertEqual(got, [[]] * 4)

    def test_alerts_again_after_sold_out(self):
        on, off = fake_map(["S18"]), fake_map()
        self.assertEqual(self.run_frames(on, on, off, off, on, on),
                         [[], ["S18"], [], [], [], ["S18"]])

    def test_grey_silver_section(self):
        f = fake_map(["S20"], label=SILVER, tint=(45, 45, 45))
        self.assertEqual(self.run_frames(f, f)[1], ["S20"])

    def test_watched_only(self):
        f = fake_map(["S24"])           # قسم غير مراقب
        self.assertEqual(self.run_frames(f, f, f), [[]] * 3)

    def test_covered_map(self):
        self.assertTrue(self.det.map_visible(fake_map()))
        self.assertFalse(self.det.map_visible((fake_map() * 0.4).astype(np.uint8)))
        self.assertFalse(self.det.map_visible(np.zeros_like(fake_map())))

    def test_section_outside_selection(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            m.Detector(fake_map()[:, :600], self.names)


class AlertTests(unittest.TestCase):
    def test_telegram_photo_and_token_not_printed(self):
        env = {"TELEGRAM_BOT_TOKEN": "SECRET123", "TELEGRAM_CHAT_ID": "42"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            with mock.patch("requests.post", return_value=mock.Mock(ok=True)) as post:
                self.assertTrue(m.send_telegram("hi", m.annotate(fake_map(), [(1, 1, 9, 9)])))
            self.assertTrue(post.call_args.args[0].endswith("/sendPhoto"))
            with mock.patch("requests.post", side_effect=OSError("SECRET123")):
                self.assertFalse(m.send_telegram("hi"))
        self.assertNotIn("SECRET123", out.getvalue())


class MainLoopTests(unittest.TestCase):
    """يشغّل main() كاملاً مع شاشة وهمية."""

    def test_full_run(self):
        ref, on, blank = fake_map(), fake_map(["S18"]), np.zeros((420, 735, 3), np.uint8)
        frames = iter([ref, ref, on, on, on, blank, blank, blank, blank, on, on])

        def fake_grab(sct, area):
            try:
                return next(frames)
            except StopIteration:
                raise KeyboardInterrupt

        class FakeSct:
            monitors = [None, {"left": 0, "top": 0, "width": 735, "height": 420}]
            __enter__ = lambda self: self
            __exit__ = lambda self, *a: False

        alerts = []
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with mock.patch.dict(sys.modules, {"mss": types.SimpleNamespace(mss=FakeSct)}), \
                     mock.patch.object(sys, "argv", ["webook_monitor.py"]), \
                     mock.patch.object(m, "grab", fake_grab), \
                     mock.patch.object(m, "select_area", return_value=(0, 0, 735, 420)), \
                     mock.patch.object(m, "cursor_inside", return_value=False), \
                     mock.patch.object(m, "alert", lambda text, image=None: alerts.append(text)), \
                     mock.patch.object(m.time, "sleep"), \
                     mock.patch.object(m.ctypes, "windll", create=True), \
                     contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(KeyboardInterrupt):
                        m.main()
                self.assertTrue(os.path.exists("check_sections.png"))
            finally:
                os.chdir(old)
        self.assertEqual(len(alerts), 2, alerts)
        self.assertIn("S18", alerts[0])
        self.assertIn("لم تعد ظاهرة", alerts[1])


if __name__ == "__main__":
    unittest.main()
