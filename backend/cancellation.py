"""Cooperative cancellation shared by the workers for one batch of Coze calls."""
import socket
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar


class Stopped(Exception):
    """The operator stopped this batch. Never retry the interrupted operation."""


class StopToken:
    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._sockets = set()

    @property
    def cancelled(self):
        return self._event.is_set()

    def cancel(self):
        with self._lock:
            self._event.set()
            sockets = tuple(self._sockets)
            self._sockets.clear()
        for sock in sockets:
            try:
                # Interrupt the underlying TCP read/write. SSLSocket.shutdown()
                # mutates the TLS object and refuses a socket owned by makefile().
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass  # It may already have finished and closed on its own thread.

    @contextmanager
    def watch_socket(self, sock):
        with self._lock:
            if self.cancelled:
                raise Stopped("已停止扣子任务。")
            self._sockets.add(sock)
        try:
            yield
        finally:
            with self._lock:
                self._sockets.discard(sock)


_current = ContextVar("coze_stop_token", default=None)


def current_token():
    return _current.get()


@contextmanager
def stop_context(token):
    marker = _current.set(token)
    try:
        yield
    finally:
        _current.reset(marker)


def check_stop():
    token = current_token()
    if token is not None and token.cancelled:
        raise Stopped("已停止扣子任务。")


def interruptible_sleep(seconds):
    token = current_token()
    if token is None:
        time.sleep(seconds)
    elif token._event.wait(seconds):
        raise Stopped("已停止扣子任务。")
