"""Validate public product images without following a redirect into a private network."""
from hashlib import sha256
import http.client
import ipaddress
import os
import socket
import ssl
import time
from io import BytesIO
from urllib.parse import urljoin, urlsplit, quote

MAX_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 32_000_000
# Clash / Mihomo / Surge / sing-box TUN Fake-IP default range (RFC 2544).
_FAKE_IP_NETWORK = ipaddress.IPv4Network("198.18.0.0/15")
_FAKE_IP_GATEWAY = ipaddress.IPv4Address("198.18.0.1")
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".localdomain", ".internal", ".home.arpa", ".arpa")


def _allow_fake_ip():
    return os.getenv("IMAGE_PROBE_ALLOW_FAKE_IP", "1").strip().lower() not in ("0", "false", "no", "off")


def _is_int_label(label):
    try:
        int(label, 0)
        return True
    except ValueError:
        return False


def _is_public_domain(host):
    name = host.rstrip(".").lower()
    if not name or "." not in name:
        return False
    try:
        ipaddress.ip_address(name)
        return False
    except ValueError:
        pass
    labels = name.split(".")
    if any(not label for label in labels) or all(_is_int_label(label) for label in labels) or labels[-1].isdigit():
        return False
    return not any(name.endswith(suffix) for suffix in _LOCAL_SUFFIXES)


def _public(address, *, allow_fake_ip=False):
    ip = ipaddress.ip_address(address)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if (allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NETWORK
            and _FAKE_IP_GATEWAY < ip < _FAKE_IP_NETWORK.broadcast_address):
        return str(ip)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_link_local:
        raise ValueError("图片地址必须指向公网。")
    return str(ip)


def _fetch(url, deadline):
    for _ in range(4):
        if not isinstance(url, str) or len(url) > 12000 or any(ord(c) <= 32 for c in url) or "\\" in url:
            raise ValueError("图片地址无效。")
        parsed = urlsplit(url)
        https = parsed.scheme == "https"
        host = parsed.hostname
        port = 443 if https else 80
        if (not host or parsed.scheme not in ("http", "https") or parsed.username is not None
                or parsed.port not in (None, port) or "%" in host):
            raise ValueError("请使用公开的 HTTP 或 HTTPS 图片链接。")
        host = host.encode("idna").decode("ascii")
        allow_fake = _allow_fake_ip() and _is_public_domain(host)
        addresses = [_public(info[4][0], allow_fake_ip=allow_fake)
                     for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
        # Connect to the checked numeric address; use the original host for SNI and Host.
        sock = None
        for addr in sorted(set(addresses), key=lambda value: ":" in value):
            if time.monotonic() >= deadline:
                break
            try:
                sock = socket.create_connection((addr, port), timeout=max(.1, min(4, deadline-time.monotonic())))
                break
            except OSError:
                continue
        if sock is None:
            raise ValueError("无法连接图片服务器。")
        # Use the scheme's default port for Host. Some signed CDNs reject
        # "host:443". The socket still connects only to the validated IP above.
        cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
        conn = cls(host, port=port)
        try:
            sock.settimeout(max(.1, deadline-time.monotonic()))
            conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host) if https else sock
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            conn.request("GET", quote(target, safe="/%?&=+:,;~@!$'()*-._[]"),
                         headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*", "Connection": "close"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    continue
                if response.status != 200:
                    raise ValueError("图片不可访问（HTTP %d）。" % response.status)
                if int(response.getheader("Content-Length") or "0") > MAX_BYTES:
                    raise ValueError("图片文件超过 16 MB。")
                data = bytearray()
                while len(data) <= MAX_BYTES:
                    if time.monotonic() >= deadline:
                        raise ValueError("读取图片超时。")
                    block = response.read1(65536)
                    if not block:
                        return bytes(data)
                    data.extend(block)
                raise ValueError("图片文件超过 16 MB。")
        finally:
            conn.close()
            sock.close()
    raise ValueError("图片跳转次数过多。")


def fingerprint(data):
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("智能图片审核需要 Pillow，请安装 requirements.txt 中的依赖。") from exc
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF", "BMP")) as image:
            if image.width * image.height > MAX_PIXELS or min(image.size) < 32:
                raise ValueError("图片像素尺寸异常。")
            im = ImageOps.exif_transpose(image).convert("RGB")
            # Compare the subject separately so that removed headers do not dominate the hash.
            w, h = im.size
            center = im.crop((w//10, h//5, w-w//10, h-h//6))
            def dhash(img):
                grey = list(img.convert("L").resize((17, 16), Image.Resampling.LANCZOS).getdata())
                bits = 0
                for y in range(16):
                    for x in range(16):
                        i = y*17 + x
                        bits = (bits << 1) | (grey[i] > grey[i+1]+2)
                return "%064x" % bits
            colors = center.resize((4, 4), Image.Resampling.BILINEAR).tobytes().hex()
            # Keep a separate exact digest for cache invalidation and the final preflight.
            return dhash(im) + dhash(center) + colors + sha256(data).hexdigest()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解码图片或像素尺寸异常。") from exc


def similar(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) not in (224, 288) or len(b) not in (224, 288):
        return False
    def distance(i):
        return bin(int(a[i:i+64], 16) ^ int(b[i:i+64], 16)).count("1")
    color = sum(abs(x-y) for x,y in zip(bytes.fromhex(a[128:224]), bytes.fromhex(b[128:224]))) / 48
    whole, subject = distance(0), distance(64)
    return (color < 13 and (whole <= 14 or (subject <= 12 and whole <= 46))
            or color < 8 and whole <= 45 and subject <= 32)


def download_image(url):
    try:
        data = _fetch(url, time.monotonic() + 12)
    except (OSError, http.client.HTTPException, UnicodeError, OverflowError) as exc:
        raise ValueError("图片下载失败，请检查地址和网络后重试。") from exc
    return data


def probe(url):
    return fingerprint(download_image(url))
