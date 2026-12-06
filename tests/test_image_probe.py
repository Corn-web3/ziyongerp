from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from backend.image_probe import download_image, fingerprint, probe, similar


def sample(color="navy", text=False):
    img = Image.new("RGB", (400, 400), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((65, 95, 335, 360), fill=color)
    draw.ellipse((100, 110, 230, 240), fill="white")
    if text:
        draw.rectangle((65, 15, 230, 42), fill="red")
    data = BytesIO()
    img.save(data, format="JPEG", quality=92)
    return data.getvalue()


class ProductImageProbeTests(TestCase):
    def test_signed_https_host_omits_default_port_but_keeps_tls_and_signature(self):
        tls = Mock()
        tls.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        with patch("backend.image_probe.socket.getaddrinfo",
                   return_value=[(0, 0, 0, "", ("1.1.1.1", 443))]), \
                patch("backend.image_probe.socket.create_connection") as connect, \
                patch("backend.image_probe.ssl.create_default_context") as context:
            context.return_value.wrap_socket.return_value = tls
            self.assertEqual(download_image("https://cdn.example.org:443/photo?a=3%2F4&b=x+y"), b"ok")
            self.assertEqual(connect.call_args.args[0], ("1.1.1.1", 443))
            context.return_value.wrap_socket.assert_called_once_with(connect.return_value,
                                                                     server_hostname="cdn.example.org")
            sent = tls.sendall.call_args.args[0]
            self.assertIn(b"Host: cdn.example.org\r\n", sent)
            self.assertIn(b"GET /photo?a=3%2F4&b=x+y HTTP/1.1", sent)

    def test_same_scene_with_header_but_not_different_variant(self):
        a = fingerprint(sample())
        self.assertTrue(similar(a, fingerprint(sample(text=True))))
        different_file = fingerprint(sample() + b"other metadata")
        self.assertNotEqual(a, different_file)
        self.assertTrue(similar(a, different_file))
        self.assertFalse(similar(a, fingerprint(sample("orange"))))
        with self.assertRaises(ValueError):
            fingerprint(b"not an image")

    def test_prevents_private_targets_and_mixed_dns_answers(self):
        with patch("backend.image_probe.socket.create_connection") as connect:
            for url in ["http://127.0.0.1/", "https://[::1]/", "file:///tmp/image",
                        "https://user:pw@localhost/img", "https://[::ffff:127.0.0.1]/",
                        "https://example.com:9443/img", "https://169.254.169.254/latest/"]:
                with self.assertRaises(ValueError):
                    probe(url)
            with patch("backend.image_probe.socket.getaddrinfo",
                       return_value=[(0, 0, 0, "", (ip, 443)) for ip in ["1.1.1.1", "10.0.0.1"]]):
                with self.assertRaises(ValueError):
                    probe("https://example.org/img")
            connect.assert_not_called()

    def test_redirect_to_loopback_is_blocked(self):
        with patch("backend.image_probe.socket.create_connection") as connect, \
                patch("backend.image_probe.http.client.HTTPConnection") as conn:
            response = conn.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            response.getheader.return_value = "http://127.0.0.1/"
            with self.assertRaises(ValueError):
                probe("http://1.1.1.1/a.jpg")
            self.assertEqual(connect.call_count, 1)
