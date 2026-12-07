"""Fast local OCR (Apple Vision) for Chinese text detection and per-run image cache."""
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

from .image_probe import MAX_BYTES, MAX_PIXELS, download_image, fingerprint

_CHINESE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_NON_PRODUCT = re.compile(
    r"发货须知|退货须知|售后须知|运费说明|质检报告|检测报告|报告编号|"
    r"营业执照|招商加盟|诚招代理|贴牌定制|工厂直供|联系客服|微信同号|微信号|OEM|ODM",
    re.I,
)
_BUILD_LOCK = Lock()


@lru_cache(maxsize=1)
def _ocr_binary():
    root = TemporaryDirectory(prefix="temu-vision-")
    exe = Path(root.name) / "recognize"
    subprocess.run(
        ["/usr/bin/swiftc", "-module-cache-path", str(exe.parent / "cache"),
         str(Path(__file__).with_name("image_ocr.swift")), "-o", str(exe)],
        capture_output=True, timeout=90, check=True,
    )
    return root, exe


def _run_ocr(data):
    if sys.platform != "darwin":
        return []
    try:
        with _BUILD_LOCK:
            _, exe = _ocr_binary()
        proc = subprocess.run([str(exe)], input=data, capture_output=True, check=True, timeout=24)
        rows = json.loads(proc.stdout)
        return rows if isinstance(rows, list) else []
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("本机文字识别失败，请检查 macOS Vision 工具链。") from exc


def normalize_for_ocr(data):
    from PIL import Image, ImageOps
    if len(data) > MAX_BYTES:
        raise ValueError("图片文件超过 16 MB。")
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as img:
            if min(img.size) < 32 or img.width * img.height > MAX_PIXELS:
                raise ValueError("图片像素尺寸异常。")
            im = ImageOps.exif_transpose(img).convert("RGB")
            buf = BytesIO()
            im.save(buf, format="PNG", compress_level=1)
            return buf.getvalue()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解码图片或像素尺寸异常。") from exc


def inspect_chinese(data):
    """Run local OCR and report Chinese characters and non-product text signals."""
    rows = _run_ocr(normalize_for_ocr(data))
    texts = [str(row.get("text") or "").strip() for row in rows if isinstance(row, dict)]
    texts = [t for t in texts if t]
    joined = " ".join(texts)
    chinese = "".join(_CHINESE.findall(joined))
    line_count = len(texts)
    chinese_count = len(chinese)
    blocked_ad = bool(_NON_PRODUCT.search(joined)) or (line_count >= 18 and chinese_count >= 35)
    return {
        "rows": rows,
        "text": joined[:600],
        "chinese": chinese[:120],
        "chinese_count": chinese_count,
        "line_count": line_count,
        "blocked_ad": blocked_ad,
        "digest": sha256(data).hexdigest(),
    }


class ImageCache:
    """Thread-safe per-operation download, fingerprint, and OCR cache."""

    def __init__(self, downloader=None, ocr_fn=None):
        self._download = downloader or download_image
        self._ocr_fn = ocr_fn or inspect_chinese
        self._lock = Lock()
        self._bytes = {}
        self._hashes = {}
        self._ocr = {}

    def get_bytes(self, url):
        with self._lock:
            cached = self._bytes.get(url)
        if cached is not None:
            return cached
        data = self._download(url)
        with self._lock:
            self._bytes.setdefault(url, data)
            return self._bytes[url]

    def get_fingerprint(self, url):
        with self._lock:
            cached = self._hashes.get(url)
        if cached is not None:
            return cached
        digest = fingerprint(self.get_bytes(url))
        with self._lock:
            self._hashes.setdefault(url, digest)
            return self._hashes[url]

    def get_ocr(self, url):
        with self._lock:
            cached = self._ocr.get(url)
        if cached is not None:
            return cached
        report = self._ocr_fn(self.get_bytes(url))
        with self._lock:
            self._ocr.setdefault(url, report)
            return self._ocr[url]
