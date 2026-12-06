from hashlib import sha256
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw

from backend.image_local import _classify, edit_image, inspect_image, same_measurements


def row(text, box=(100, 100, 660, 200)):
    return dict(text=text, box=box, confidence=1.0)


def encode(image):
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def audit(data, *rows):
    with patch("backend.image_local._ocr", return_value=list(rows)):
        return inspect_image(data)


class ImageLocalTests(TestCase):
    def test_reading_order_can_change_but_measurements_cannot_move_or_change_units(self):
        high, low = (50, 60, 175, 100), (50, 800, 175, 840)
        original = dict(regions=[row("32厘米", high), row("60厘米", low)])
        self.assertTrue(same_measurements(original, dict(regions=[row("60cm", low), row("32cm", high)])))
        for labels in ([row("60cm", high), row("32cm", low)], [row("32mm", high), row("60cm", low)],
                       [row("32cm", high)]):
            self.assertFalse(same_measurements(original, dict(regions=labels)))

    def test_classification(self):
        self.assertEqual(_classify([])["role"], "plain")
        for text in ["1000ml", "40 cm", "62cm", "60.5mm"]:
            info = _classify([row(text)])
            self.assertEqual(info["role"], "dimensions")
            self.assertFalse(info["translate"])
        for text in ["尺码表", "测试报告 Test report", "厂家直销", "支持定制开模", "高度62厘米", "新款 30x40cm", "约700ml", "约0.4mm"]:
            self.assertEqual(_classify([row(text)])["role"], "other")
        self.assertEqual(_classify([row("高度"), row("62厘米")])["role"], "other")
        info = _classify([row("海量大满贯"), row("1000ml"), row("700ml")])
        self.assertEqual(info["role"], "overlay")
        self.assertEqual(info["numbers"], ["1000", "700"])

    def test_replace_units_changes_no_digits_or_product(self):
        # Separated pixel glyphs with a dark number prefix and two unit glyphs.
        original = Image.new("RGB", (500, 500), "white")
        draw = ImageDraw.Draw(original)
        draw.rectangle((40, 75, 370, 300), fill="tan")
        for x, width in ((50, 12), (67, 12), (84, 21), (109, 21)):
            draw.rectangle((x, 400, x+width-1, 424), fill="black")
        data = encode(original)
        review = audit(data, row("32厘米", (100, 800, 260, 850)))
        self.assertTrue(review["translate"])
        self.assertEqual(review["digest"], sha256(data).hexdigest())
        result = Image.open(BytesIO(edit_image(data, review, translate=True)))
        changes = ImageChops.difference(original, result).getbbox()
        self.assertGreaterEqual(changes[0], 80)
        self.assertGreaterEqual(changes[1], 398)
        self.assertLessEqual(changes[2], 132)
        self.assertLessEqual(changes[3], 427)
        self.assertEqual(result.crop((0, 0, 80, 500)).tobytes(), original.crop((0, 0, 80, 500)).tobytes())

    def test_unit_never_guesses_a_boundary_or_redraws_english(self):
        img = Image.new("RGB", (500, 500), "white")
        ImageDraw.Draw(img).rectangle((50, 400, 129, 424), fill="black")
        data = encode(img)
        for text in ("32厘米", "32cm"):
            review = audit(data, row(text, (100, 800, 260, 850)))
            with self.assertRaises(ValueError):
                edit_image(data, review, translate=True)

    def test_edit_cannot_touch_unmarked_content(self):
        img = Image.new("RGB", (500, 500), "white")
        draw = ImageDraw.Draw(img)
        draw.rectangle((10, 135, 480, 460), fill="orange")
        for x in range(55, 320, 20):
            draw.rectangle((x, 55, x+6, 96), fill="black")
        data = encode(img)
        review = audit(data, row("特价广告"), row("700ml", (120, 560, 320, 620)))
        result = Image.open(BytesIO(edit_image(data, review)))
        delta = ImageChops.difference(img, result).getbbox()
        self.assertLess(delta[3], 110)
        self.assertGreater(delta[1], 43)
        self.assertGreater(result.getpixel((58, 63))[0], 215)
        self.assertEqual(img.crop((0, 110, 500, 500)).tobytes(), result.crop((0, 110, 500, 500)).tobytes())

    def test_unsafe_input_goes_to_review(self):
        img = Image.new("RGB", (500, 500), "white")
        data = encode(img)
        for label in [row("尺码信息"), row("x"), row("文字", (100, 100, 1200, 200)),
                      row("衣物印花", (250, 480, 520, 550))]:
            review = audit(data, label)
            with self.assertRaises(ValueError):
                edit_image(data, review)
        with self.assertRaisesRegex(ValueError, "原图不一致"):
            edit_image(data + b"changed", audit(data, row("特价广告")))
        with self.assertRaises(ValueError):
            inspect_image(b"not an image")

    def test_lower_confidence_measurement_requires_a_second_read(self):
        data = encode(Image.new("RGB", (500, 500), "white"))
        first = dict(row("00ml"), confidence=.3)
        with patch("backend.image_local._ocr", side_effect=[[first.copy()], [row("700ml")]]):
            self.assertEqual(inspect_image(data)["numbers"], ["700"])
        for response in [[], [row("700cm")], [first.copy()]]:
            with patch("backend.image_local._ocr", side_effect=[[first.copy()], response]):
                self.assertEqual(inspect_image(data)["role"], "other")

    def test_overlap_with_capacity_aborts_the_whole_edit(self):
        img = Image.new("RGB", (500, 500), "white")
        draw = ImageDraw.Draw(img)
        for x in range(55, 320, 20):
            draw.rectangle((x, 55, x+6, 96), fill="black")
        data = encode(img)
        review = audit(data, row("特价广告"), row("1000ml", (120, 160, 320, 220)))
        with self.assertRaisesRegex(ValueError, "重叠"):
            edit_image(data, review)

    def test_unsupported_system_never_treats_ocr_failure_as_clean(self):
        with patch("backend.image_local.sys.platform", "linux"):
            with self.assertRaisesRegex(ValueError, "Vision"):
                inspect_image(encode(Image.new("RGB", (100, 100), "white")))
