"""Offline OCR and conservative edits. No image is sent to a generative model."""
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock

from .image_probe import MAX_BYTES, MAX_PIXELS

_CN = re.compile(r"[\u3400-\u9fff]")
_MEASURE = re.compile(r"(\d+(?:[.,]\d+)?)(厘米|毫米|米|cm|mm|m|ml|l|毫升|升)", re.I)
_EMBEDDED_MEASURE = re.compile(
    r"\d(?:[.,]\d+)?\s*(?:[毫厘千公分]?米|[毫]?升|英寸|公斤|克|斤|磅|cm|mm|kg|mg|ml|m²|inches?\b|[mlg]\b|[×x*]\s*\d)", re.I)
_UNITS = {"厘米": "cm", "毫米": "mm", "米": "m", "毫升": "ml", "升": "L"}
_BLOCK = re.compile(r"尺码表|尺码信息|胸围|装箱|包装方式|报告编|认证|证书|test\s*report|招商|定制|工厂|厂家|贴牌|批发|跨境服务|跨境专属|合作伙伴|OEM|ODM", re.I)
_BUILD = Lock()


@lru_cache(maxsize=1)
def _binary():
    # One private, short-lived build per server process; do not execute persistent
    # binaries from the product data folder or a shared temporary directory.
    root = TemporaryDirectory(prefix="temu-vision-")
    exe = Path(root.name) / "recognize"
    subprocess.run(["/usr/bin/swiftc", "-module-cache-path", str(exe.parent / "cache"),
                    str(Path(__file__).with_name("image_ocr.swift")), "-o", str(exe)],
                   capture_output=True, timeout=90, check=True)
    return root, exe


def _ocr(data):
    if sys.platform != "darwin":
        raise ValueError("当前系统没有 macOS Vision，需人工复核。")
    try:
        with _BUILD:
            _, exe = _binary()
        proc = subprocess.run([str(exe)], input=data, capture_output=True, check=True, timeout=24)
        return json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("本机文字识别不可用，请检查 Apple Vision 和 Swift 工具链。") from exc


def _open(data):
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("本机图片处理缺少 Pillow。") from exc
    try:
        if len(data) > MAX_BYTES:
            raise ValueError
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as img:
            if (min(img.size) < 32 or img.width * img.height > MAX_PIXELS or
                    getattr(img, "is_animated", False)):
                raise ValueError
            return ImageOps.exif_transpose(img).convert("RGBA" if "A" in img.getbands()
                                                       or "transparency" in img.info else "RGB")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError("图片尺寸或格式不支持安全局部编辑。") from exc


def _measure(text):
    return _MEASURE.fullmatch(re.sub(r"\s+", "", text))


def same_measurements(before, after):
    """An OCR engine can return rows in a different order. Match at the number's location."""
    def labels(rows):
        for row in rows:
            match = _measure(row["text"])
            if match:
                unit = _UNITS.get(match[2], match[2]).lower()
                x, y, _, bottom = row["box"]
                yield match[1].replace(",", "."), unit, x, (y + bottom) / 2

    remaining = list(labels(after.get("regions", [])))
    for value, unit, x, y in labels(before.get("regions", [])):
        match = next((item for item in remaining if item[:2] == (value, unit)
                      and abs(item[2] - x) <= 12 and abs(item[3] - y) <= 12), None)
        if match is None:
            return False
        remaining.remove(match)
    return not remaining


def _classify(rows):
    text = " ".join(row["text"] for row in rows)
    labels = [m for row in rows if (m := _measure(row["text"]))]
    numbers = [m[1] for m in labels]
    role = "plain" if not rows else "overlay"
    reason = ""
    if _BLOCK.search(text) or len(rows) > 12 or len(text) > 170:
        role, reason = "other", "疑似宣传页、证书、表格或密集文字，停止自动修图。"
    elif labels and len(labels) == len(rows):
        role = "dimensions"
    elif (any(m[2] in _UNITS for m in labels)
          or any(not _measure(row["text"]) and _EMBEDDED_MEASURE.search(row["text"]) for row in rows)):
        role, reason = "other", "尺寸标注与其他说明混排，需要人工核对。"
    return dict(role=role, text=text, regions=rows, numbers=numbers, reason=reason,
                translate=role == "dimensions" and any(m[2] in _UNITS for m in labels))


def inspect_image(data):
    image = _open(data)
    # Use the very same oriented pixels when locating and removing text.
    encoded = BytesIO()
    image.save(encoded, format="PNG", compress_level=1)
    rows = _ocr(encoded.getvalue())
    # A low-confidence digit is easy to lose on a full photo. Re-read that
    # label alone, accepting a correction only with the same physical unit.
    for row in rows[:12]:
        label = _measure(row["text"])
        if row["confidence"] >= .5 or not label:
            continue
        x, y, r, b = _rect(row, image.size)
        pad = max(6, b - y)
        detail = image.crop((max(0, x-pad), max(0, y-pad),
                             min(image.width, r+pad), min(image.height, b+pad)))
        detail_bytes = BytesIO()
        detail.save(detail_bytes, format="PNG")
        found = _ocr(detail_bytes.getvalue())
        candidate = _measure(found[0]["text"]) if len(found) == 1 else None
        if candidate and candidate[2].lower() == label[2].lower() and found[0]["confidence"] >= .8:
            row.update(text=found[0]["text"], confidence=found[0]["confidence"])
    result = _classify(rows)
    if any(_measure(row["text"]) and row["confidence"] < .5 for row in rows):
        result.update(role="other", reason="尺寸或容量读数不确定，请人工复核。", translate=False)
    return dict(result, digest=sha256(data).hexdigest())


def _rect(row, size):
    w, h = size
    x, y, r, b = row["box"]
    if not (0 <= x < r <= 1000 and 0 <= y < b <= 1000):
        raise ValueError("文字定位超出图像范围。")
    return round(x*w/1000), round(y*h/1000), round(r*w/1000), round(b*h/1000)


def _font(size):
    from PIL import ImageFont
    for face in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(face, size)
        except OSError:
            continue
    raise ValueError("本机缺少尺寸标注字体。")


def _replace_unit(img, row, np):
    """Split the glyphs at empty pixel columns. Original number pixels are never redrawn."""
    from PIL import ImageDraw
    m = _measure(row["text"])
    if not m or m[2] not in _UNITS:
        return
    x, y, r, b = _rect(row, img.size)
    h = b - y
    if h < 14 or r-x < 1.5*h or row["confidence"] < .5:
        raise ValueError("尺寸标注倾斜或过小，需人工核对。")
    margin = max(3, h//6)
    left, top = max(0, x-margin), max(0, y-margin)
    area = img.crop((left, top, min(img.width, r+margin), min(img.height, b+margin)))
    a = np.asarray(area)
    shade = np.asarray(area.convert("L"))
    bg = np.median(np.concatenate((a[0], a[-1], a[:, 0], a[:, -1])), axis=0)
    if min(bg) < 218 or np.percentile(shade, 5) > 166:
        raise ValueError("尺寸标注不在清晰浅色底上。")
    ink = shade < min(200, float(bg.min())-45)
    edges = np.flatnonzero(np.diff(np.r_[0, ink.any(axis=0), 0]))
    groups = edges.reshape(-1, 2)
    # Narrow gaps inside a glyph may be JPEG artifacts. Ambiguity fails closed.
    if (len(groups) != len(m[1])+len(m[2]) or edges[0] == 0 or edges[-1] >= area.width
            or ink[[0, -1], :].any()):
        raise ValueError("数字和中文单位无法精确分割。")
    prev = groups[len(m[1])-1, 1]
    start = groups[len(m[1]), 0]
    if start-prev < 2:
        raise ValueError("数字和单位相连，无法保留原数字。")
    split = int((prev+start)//2)
    yy, xx = np.nonzero(ink[:, split:])
    x0, x1 = int(xx.min()+split), int(xx.max()+split+1)
    y0, y1 = int(yy.min()), int(yy.max()+1)
    if (x1-x0 < .65*h*len(m[2]) or y1-y0 < .58*h or
            min(y0, area.height-y1, area.width-x1) < 2):
        raise ValueError("未能确认尺寸单位的完整轮廓。")
    color = tuple(int(v) for v in np.median(a[shade <= np.percentile(shade, 9)], axis=0))
    background = tuple(int(v) for v in bg)
    draw = ImageDraw.Draw(img)
    label = _UNITS[m[2]]
    font = _font(max(10, int((y1-y0)*1.2)))
    for _ in range(4):
        l, t, u, v = font.getbbox(label)
        factor = min((x1-x0)/(u-l), (y1-y0)/(v-t))
        if factor >= 1:
            break
        font = _font(max(1, int(font.size*factor)))
    if font.size < 9 or u-l > x1-x0 or v-t > y1-y0:
        raise ValueError("单位替换空间不足。")
    draw.rectangle((left+split, top+y0-2, left+x1+1, top+y1+1), fill=background)
    draw.text((left+x0-l, top+y1-v), label, font=font, fill=color)


def _matches(text, targets):
    key = re.sub(r"\W", "", text).lower()
    return bool(key and any(key in t or (len(t) >= 2 and t in key) for t in targets))


def _overlay_rows(rows, targets):
    if isinstance(targets, str):
        targets = [targets]
    hints = [re.sub(r"\W", "", str(t.get("text", "") if isinstance(t, dict) else t)).lower()
             for t in (targets or [])]
    for row in rows:
        txt = row["text"]
        if _measure(txt):
            continue
        x, y, r, b = row["box"]
        # No inference from an unverified model rectangle. Keep small real
        # labels and brand marks out of the mask, even when the model asks.
        edge = b <= 360 or y >= 725
        grid = len(rows) >= 4 and b-y >= 32 and r-x > 130
        matched = _matches(txt, hints)
        if (b-y < 18 or b-y > 185 or r-x < 65 or row["confidence"] < .25
                or (not edge and not grid and not matched)
                or not (_CN.search(txt) or (matched and edge and len(txt) >= 7))):
            raise ValueError("无法将叠字与实物印字或标识可靠分开。")
        yield row


def _stroke_mask(rgb, row, cv, np):
    h, w = rgb.shape[:2]
    x, y, r, b = _rect(row, (w, h))
    height = b-y
    if height < 10 or r-x < 3:
        raise ValueError("叠字过小，无法可靠去除。")
    pad = max(4, round(height*.15))
    x0, y0 = max(0, x-pad), max(0, y-pad)
    x1, y1 = min(w, r+pad), min(h, b+pad)
    crop = rgb[y0:y1, x0:x1]
    patch = rgb[y:b, x:r]
    gray = cv.cvtColor(patch, cv.COLOR_RGB2GRAY)
    low, high = np.percentile(gray, [10, 90])
    if high-low < 36:
        raise ValueError("文字与背景反差不足。")
    # Estimate the ink from the most uniform extreme; letter strokes have
    # nearly constant color across a line even over a variable background.
    dark = patch[gray<=low]
    light = patch[gray>=high]

    def spread(arr):
        return np.median(np.max(np.abs(arr-np.median(arr, axis=0)), axis=1))

    bright = high >= 230 and (
        low > 135 or (high >= 246 and low > 92) or spread(light) + 2 < spread(dark)
        or (np.ptp(np.median(dark, axis=0)) > 130 and low < 85)
    )
    ink = np.median(light if bright else dark, axis=0)
    distance = np.max(np.abs(crop.astype(np.int16)-ink.astype(np.int16)), axis=2)
    mask = (distance < min(68, max(24, (high-low)*.35))).astype("uint8")*255
    if bright:
        # Colored caption capsules are removable only if their whole contour
        # is contained near the OCR line. Never expand onto a connected frame.
        base = np.median(dark, axis=0)
        if np.ptp(base) > 90 and spread(dark) < 10:
            ext = height
            lx, ty = max(0, x-ext*2), max(0, y-ext)
            piece = rgb[ty:min(h, b+ext), lx:min(w, r+ext*2)]
            solid = (np.max(np.abs(piece.astype(np.int16)-base.astype(np.int16)), axis=2)<39).astype("uint8")
            contours, _ = cv.findContours(solid, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
            for contour in contours:
                px, py, pw, ph = cv.boundingRect(contour)
                if (1.1*height < ph < 2*height and r-x <= pw <= r-x+3.6*height and
                        0 < px and px+pw < piece.shape[1] and 0 < py and py+ph < piece.shape[0]
                        and px+lx <= x and py+ty <= y and px+pw+lx >= r and py+ph+ty >= b
                        and cv.contourArea(contour) > .8*pw*ph):
                    badge = np.zeros(solid.shape, "uint8")
                    cv.drawContours(badge, [contour], -1, 255, -1)
                    return lx, ty, cv.dilate(badge, np.ones((5, 5), "uint8"))
    density = np.count_nonzero(mask)/(height*(r-x))
    if not .07 < density < .67:
        raise ValueError("无法可靠定位文字笔画。")
    radius = max(2, min(6, round(height*.045)))
    mask = cv.dilate(mask, cv.getStructuringElement(cv.MORPH_ELLIPSE, (radius*2+1,)*2))
    return x0, y0, mask


def _fill(rgb, mask, cv):
    """Interpolate from adjacent pixels. Keep any feathering inside the mask."""
    output = cv.inpaint(rgb, mask, 4, cv.INPAINT_NS)
    soft = cv.GaussianBlur(output, (0, 0), max(1.5, min(rgb.shape[:2]) / 260))
    cv.copyTo(soft, mask, output)
    cv.copyTo(rgb, cv.bitwise_not(mask), output)
    return output


def edit_image(data, inspection, *, translate=False, targets=None):
    try:
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise ValueError("本机缺少 Pillow 或 NumPy，无法安全修图。") from exc
    if inspection.get("digest") != sha256(data).hexdigest():
        raise ValueError("文字定位与原图不一致。")
    rows = inspection["regions"]
    layout = _classify(rows)
    role = layout["role"]
    image = _open(data)
    if inspection.get("role") != role:
        raise ValueError("文字识别结论不确定，需要人工复核。")
    if image.width * image.height > 12_000_000:
        raise ValueError("原图过大，已停止本机局部编辑。")
    if image.mode != "RGB":
        raise ValueError("透明图层需人工复核。")
    if translate:
        if role != "dimensions" or not layout["translate"]:
            raise ValueError("没有可安全原位替换的中文单位。")
        for row in rows:
            _replace_unit(image, row, np)
    else:
        if role != "overlay":
            raise ValueError("没有明确可去除的叠字。")
        try:
            import cv2 as cv
        except ImportError as exc:
            raise ValueError("本机缺少 OpenCV，无法局部修图。") from exc
        rgb = np.asarray(image)
        mask = np.zeros(rgb.shape[:2], "uint8")
        for row in _overlay_rows(rows, targets):
            x, y, m = _stroke_mask(rgb, row, cv, np)
            mask[y:y+m.shape[0], x:x+m.shape[1]] |= m
        # Abort on any intersection, including a safety border for the first
        # or last digit when an OCR rectangle is under-estimated.
        for row in rows:
            if _measure(row["text"]):
                x, y, r, b = _rect(row, image.size)
                pad = max(4, (b-y)//2)
                if np.any(mask[max(0, y-pad):b+pad, max(0, x-pad):r+pad]):
                    raise ValueError("需要去除的文字与尺寸或容量标注重叠。")
        if not 0 < np.count_nonzero(mask) < mask.size*.18:
            raise ValueError("局部替换范围过大或为空。")
        output = _fill(rgb, mask, cv)
        image = Image.fromarray(output)
    stream = BytesIO()
    image.save(stream, format="PNG", compress_level=3)
    if stream.tell()>MAX_BYTES:
        raise ValueError("无损候选图过大，需人工核对。")
    return stream.getvalue()


def _caption_mask(rgb, row, cv, np):
    """Use only a locally recognised line. Include its shadow, not a remote rectangle."""
    h, w = rgb.shape[:2]
    x, y, r, b = _rect(row, (w, h))
    height = b-y
    if height < 4 or r-x < 3 or height > h*.28:
        raise ValueError("文字区域尺寸不适合局部去字。")
    pad = max(3, min(20, round(height*.21)))
    side = min(32, max(pad, round(height*.44)))
    left, top = max(0, x-side), max(0, y-pad)
    right, bottom = min(w, r+side), min(h, b+pad)
    crop = rgb[top:bottom, left:right]
    patch = rgb[y:b, x:r]
    # Inspect the natural background around the letters. Inpainting a caption
    # across fabric, stitching or other intricate detail can destroy the product.
    gray = cv.cvtColor(crop, cv.COLOR_RGB2GRAY)
    edges = np.maximum(np.abs(cv.Sobel(gray, cv.CV_16S, 1, 0)),
                       np.abs(cv.Sobel(gray, cv.CV_16S, 0, 1)))
    rim = np.concatenate((edges[:3].ravel(), edges[-3:].ravel(),
                          edges[:, :3].ravel(), edges[:, -3:].ravel()))
    frame = np.concatenate((crop[0], crop[-1], crop[:, 0], crop[:, -1]))
    span = np.ptp(np.percentile(frame, [4, 96], axis=0), axis=0).max()
    if (np.mean(rim > 55) > .26 or np.median(rim) > 22
            or (span > 180 and np.mean(rim > 55) > .1)
            or (np.max(np.std(patch, axis=(0, 1))) < 3
                and np.max(np.abs(np.median(frame, axis=0) - np.median(patch, axis=(0, 1)))) < 12)):
        raise ValueError("叠字覆盖复杂纹理，无法安全修复。")
    # A dark object entering a bright heading must not be flattened along
    # with the text. Limit such edits to the high-key glyph strokes.
    if span > 155 and np.percentile(gray, 1) < 108:
        white = np.min(crop, axis=2) > 246
        if np.mean(white) < .05 or np.mean(white) > .6:
            raise ValueError("文字与主体轮廓交叠，无法安全修复。")
        radius = max(3, min(12, round(height*.1)))
        return left, top, cv.dilate(white.astype("uint8")*255,
                                    cv.getStructuringElement(cv.MORPH_ELLIPSE, (2*radius+1,)*2))
    # Vision can omit a separated colour bullet at the start of a label.
    # Extend only for a fully enclosed, saturated, circular component.
    start = max(0, x-round(height*1.3))
    if start < left:
        gutter = rgb[top:bottom, start:x]
        solid = (np.ptp(gutter, axis=2) > 145).astype("uint8")
        contours, _ = cv.findContours(solid, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            px, py, width, depth = cv.boundingRect(contour)
            if (0 < px and 0 < py and py+depth < len(gutter) and px+width < x-start
                    and .45*height < depth < height and .85 < width/depth < 1.15
                    and .65 < cv.contourArea(contour)/(width*depth) < .86):
                left = min(left, max(0, start+px-4))
    return left, top, np.full((bottom-top, right-left), 255, "uint8")


def _interpolate(rgb, mask, cv):
    # Diffuse only within the caption. Never sample the product from far
    # outside a smooth strip, which would create a shadow in the repaired area.
    out = cv.inpaint(rgb, mask, 3, cv.INPAINT_NS)
    for sigma in (8, 5, 3, 2):
        soft = cv.GaussianBlur(out, (0, 0), sigma)
        cv.copyTo(soft, mask, out)
    return out


def edit_overlays(data, inspection, erase_rows, protected_rows):
    """Erase classified overlays only. Both lists must partition this image's OCR rows."""
    try:
        import cv2 as cv
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise ValueError("本机缺少局部去字组件。") from exc
    if inspection.get("digest") != sha256(data).hexdigest():
        raise ValueError("文字定位与原图不一致。")
    rows = inspection.get("regions")
    if (not isinstance(rows, list) or not isinstance(erase_rows, (list, tuple))
            or not isinstance(protected_rows, (list, tuple)) or not erase_rows or len(rows) > 48
            or len(erase_rows)+len(protected_rows) != len(rows)):
        raise ValueError("没有完整的文字分类结果。")
    remaining = rows.copy()
    for row in [*erase_rows, *protected_rows]:
        if row not in remaining:
            raise ValueError("文字分类与本机识别位置不一致。")
        remaining.remove(row)
    image = _open(data)
    if image.width * image.height > 12_000_000 or image.mode != "RGB":
        raise ValueError("图片过大或包含透明图层，已跳过。")
    rgb = np.asarray(image)
    mask = np.zeros(rgb.shape[:2], "uint8")
    for row in erase_rows:
        x, y, m = _caption_mask(rgb, row, cv, np)
        mask[y:y+m.shape[0], x:x+m.shape[1]] |= m
    for row in protected_rows:
        x, y, r, b = _rect(row, image.size)
        pad = max(4, (b-y)//3)
        if np.any(mask[max(0, y-pad):b+pad, max(0, x-pad):r+pad]):
            raise ValueError("叠字与实物印字保护区重叠，已跳过。")
    if not 0 < np.count_nonzero(mask) < mask.size*.24:
        raise ValueError("叠字范围过大或为空，已跳过。")
    output = _interpolate(rgb, mask, cv)
    stream = BytesIO()
    Image.fromarray(output).save(stream, format="PNG", compress_level=3)
    if stream.tell() > MAX_BYTES:
        raise ValueError("无损候选图过大，已跳过。")
    return stream.getvalue()


def has_diagonal_overlay(data, protected_rows=()):
    """Detect a faint line of repeated glyph strokes missed by upright OCR.

    Only a rejection signal. Never use inferred watermark locations for editing.
    """
    try:
        import cv2 as cv
        import numpy as np
    except ImportError as exc:
        raise ValueError("本机缺少水印检测组件。") from exc
    img = _open(data).convert("L")
    w, h = [max(1, round(v*900/max(img.size))) for v in img.size]
    gray = cv.resize(np.asarray(img), (w, h), interpolation=cv.INTER_AREA)
    smooth = cv.GaussianBlur(gray.astype(np.float32), (0, 0), 1.6)
    delta = smooth - cv.GaussianBlur(smooth, (0, 0), 10)
    kernel = np.ones((15, 15), "uint8")
    contrast = cv.dilate(smooth, kernel) - cv.erode(smooth, kernel)
    # Suppress fur, stitching, labels and other high-contrast physical features.
    weak = contrast < 14
    for row in protected_rows:
        x, y, right, bottom = _rect(row, (w, h))
        pad = max(8, (bottom-y)//3)
        weak[max(0, y-pad):bottom+pad, max(0, x-pad):right+pad] = False
    strokes = ((delta > 1.05) & weak).astype("uint8") * 255
    if np.count_nonzero(strokes) < 1200:
        return False
    # A watermark has repeated vertical strokes along a long, narrow band.
    # Compare row density with adjacent bands to exclude general texture.
    side = int(np.ceil(np.hypot(w, h)))
    for angle in (30, -30, 45, -45):
        matrix = cv.getRotationMatrix2D((w/2, h/2), angle, 1)
        matrix[:, 2] += ((side-w)/2, (side-h)/2)
        rotated = cv.warpAffine(strokes, matrix, (side, side))
        mask = cv.morphologyEx((rotated > 128).astype("uint8"), cv.MORPH_OPEN,
                               np.ones((3, 3), "uint8"))
        starts = (mask[:, 1:] > mask[:, :-1]).astype(np.float32)
        for height in (38, 55, 70):
            hits = cv.boxFilter(starts, -1, (7*height, height), normalize=False,
                                borderType=cv.BORDER_CONSTANT) / height
            _, peak, _, (x, y) = cv.minMaxLoc(hits)
            if peak < 11.5:
                continue
            above = hits[max(0, y-height), x]
            below = hits[min(side-1, y+height), x]
            if above + below < .85 * peak:
                return True
    return False
