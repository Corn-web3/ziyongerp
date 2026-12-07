"""Local-only cancellation checks. No Coze credentials or network requests."""
import io
import json
import os
import socket
import ssl
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, HTTPResponse
from unittest.mock import Mock, patch
from urllib.request import ProxyHandler, build_opener

from backend.cancellation import Stopped, StopToken, check_stop, current_token, interruptible_sleep, stop_context
from backend.coze import Coze, _CozeHTTPSHandler


class CozeCancelTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"COZE_API_TOKEN": "offline", "COZE_WORKFLOW_ID": "123"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.client = Coze()
        self.client.opener = Mock()
        self.token = StopToken()

    def in_batch(self, call):
        with stop_context(self.token):
            return call()

    def test_stop_is_scoped_and_prevents_all_network_dispatches(self):
        self.token.cancel()
        self.token.cancel()
        with stop_context(self.token):
            for call in (lambda: self.client.generate({}), lambda: self.client.generate_smart({}),
                         lambda: self.client.resume("12"),
                         lambda: self.client.edit_image("https://example.org/a.jpg", "去中文"),
                         lambda: self.client.estimate_size_cells({"missing": ["x"]})):
                with self.assertRaises(Stopped):
                    call()
            with stop_context(StopToken()):
                check_stop()
            self.assertIs(current_token(), self.token)
        self.client.opener.open.assert_not_called()
        self.assertIsNone(current_token())
        self.assertTrue(self.token.cancelled)

    def test_cancelled_edit_image_stops_even_if_opener_returns_success(self):
        def edit_reply(*args, **kwargs):
            self.token.cancel()
            return io.BytesIO(b'{"code":0,"data":"{\\"code\\":0}"}')
        self.client.opener.open.side_effect = edit_reply
        with self.assertRaises(Stopped):
            self.in_batch(lambda: self.client.edit_image("https://example.org/a.jpg", "去中文"))
        self.client.opener.open.assert_called_once()

    def test_stop_interrupts_retry_backoff_and_async_poll(self):
        for response, call in (({"code": 4013}, lambda: self.client.generate({})),
                               ({"code": 0, "data": [{"execute_id": "12", "execute_status": "Running"}]},
                                lambda: self.client.resume("12"))):
            with self.subTest(response=response), ThreadPoolExecutor(max_workers=1) as pool:
                self.token = StopToken()
                sleeping = threading.Event()

                def wait(seconds):
                    sleeping.set()
                    interruptible_sleep(seconds)

                self.client.opener.open.reset_mock()
                self.client.opener.open.return_value = io.BytesIO(json.dumps(response).encode())
                with patch("backend.coze.interruptible_sleep", side_effect=wait):
                    future = pool.submit(self.in_batch, call)
                    try:
                        self.assertTrue(sleeping.wait(2))
                    finally:
                        self.token.cancel()
                    with self.assertRaises(Stopped):
                        future.result(timeout=2)
                    self.client.opener.open.assert_called_once()

    def test_stop_wakes_a_real_tls_handshake_before_http_headers(self):
        client, server = socket.socketpair()
        client.settimeout(5)
        server.settimeout(2)
        self.client.opener = build_opener(ProxyHandler({}), _CozeHTTPSHandler())
        with client, server, ThreadPoolExecutor(max_workers=1) as pool, \
                patch.object(HTTPConnection, "connect", lambda conn: setattr(conn, "sock", client)):
            future = pool.submit(self.in_batch, lambda: self.client.generate({}))
            try:
                self.assertTrue(server.recv(4096))  # TLS ClientHello, no remote response
            finally:
                self.token.cancel()
            with self.assertRaises(Stopped):
                future.result(timeout=2)

    def test_stop_interrupts_concurrent_header_and_body_reads_without_touching_other_socket(self):
        # Use socket pairs and a pass-through TLS shim so the real urllib handler,
        # HTTP response and makefile close/ownership paths run without a network.
        class Stream(socket.socket):
            def do_handshake(self):
                pass

        peers = {}
        waiting = {name: threading.Event() for name in ("headers", "body")}
        local = threading.local()
        read = HTTPResponse.read

        def connect(conn):
            client, peer = socket.socketpair()
            peers[local.name] = peer
            conn.sock = Stream(fileno=client.detach())
            conn.sock.settimeout(5)
            if local.name == "headers":
                waiting["headers"].set()
            else:
                peer.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 88\r\n\r\n{")

        def read_body(resp, *args, **kwargs):
            waiting["body"].set()
            return read(resp, *args, **kwargs)

        def worker(name):
            local.name = name
            self.in_batch(lambda: self.client.generate({}))

        self.client.opener = build_opener(ProxyHandler({}), _CozeHTTPSHandler())
        other, remote = socket.socketpair()
        with other, remote, ThreadPoolExecutor(max_workers=2) as pool, \
                patch.object(HTTPConnection, "connect", connect), \
                patch.object(ssl.SSLContext, "wrap_socket", side_effect=lambda sock, **kw: sock), \
                patch.object(HTTPResponse, "read", read_body):
            futures = [pool.submit(worker, name) for name in waiting]
            try:
                self.assertTrue(waiting["body"].wait(2))
                self.assertTrue(waiting["headers"].wait(2))
                peers["headers"].settimeout(2)
                self.assertIn(b"POST /v1/workflow/run", peers["headers"].recv(4096))
                self.token.cancel()
                for future in futures:
                    with self.assertRaises(Stopped):
                        future.result(timeout=2)
                remote.sendall(b"ok")
                self.assertEqual(other.recv(2), b"ok")
            finally:
                self.token.cancel()
                for peer in peers.values():
                    peer.close()
