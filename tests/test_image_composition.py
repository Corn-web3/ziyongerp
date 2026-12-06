from io import BytesIO
import random
from unittest import TestCase

from PIL import Image, ImageDraw, ImageOps

from backend.image_composition import same_composition


def encoded(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class CompositionTests(TestCase):
    def test_crop_matches_but_color_label_and_angle_changes_do_not(self):
        rand = random.Random(104)
        image = Image.new("RGB", (384, 384), "white")
        draw = ImageDraw.Draw(image)
        for _ in range(140):
            x, y = rand.randrange(300), rand.randrange(300)
            draw.rectangle((x, y, x + 46, y + 39), fill=tuple(rand.randrange(256) for _ in range(3)))
        cropped = Image.new("RGB", image.size, "red")
        cropped.paste(image.crop((0, 34, 384, 384)), (0, 0))
        original = encoded(image)
        self.assertTrue(same_composition(original, encoded(cropped)))
        self.assertTrue(same_composition(encoded(cropped), original))
        self.assertFalse(same_composition(original, encoded(ImageOps.invert(image))))
        self.assertFalse(same_composition(original, encoded(image.rotate(18))))
        with_label = image.copy()
        ImageDraw.Draw(with_label).rectangle((310, 318, 355, 345), fill="black")
        self.assertFalse(same_composition(original, encoded(with_label)))
