"""A plain HTTP client for the live URLs. It notes when each byte arrives."""

import http.client
import os
import socket
import ssl
import time
from urllib.parse import urlsplit

TIMEOUT = 60  # seconds without a byte


class Unreachable(Exception):
    """No HTTP answer at all. It says nothing about the probe."""


class Response:
    def __init__(self, status, headers):
        self.status = status
        self.headers = headers  # list of (name, value), as they arrived
        self.body = b""
        self.arrivals = []  # (seconds since the request was sent, bytes so far)
        self.total = 0.0
        self.problem = None  # what went wrong after the headers

    def all(self, name):
        return [value for key, value in self.headers if key.lower() == name.lower()]

    def arrival(self, count):
        """When the first `count` bytes were there."""
        return next((when for when, size in self.arrivals if size >= count), None)


def _tls():
    context = ssl.create_default_context()
    if not context.get_ca_certs() and os.path.exists("/etc/ssl/cert.pem"):
        context.load_verify_locations("/etc/ssl/cert.pem")  # a Python without its own certificates
    return context


def request(method, url, headers=(), body=None):
    """Sends one request on its own connection. `headers` is a list of pairs."""
    parts = urlsplit(url)
    if parts.scheme == "https":
        connection = http.client.HTTPSConnection(parts.netloc, timeout=TIMEOUT, context=_tls())
    else:
        connection = http.client.HTTPConnection(parts.netloc, timeout=TIMEOUT)
    try:
        connection.connect()
        connection.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        connection.putrequest(method, (parts.path or "/") + ("?" + parts.query if parts.query else ""))
        connection.putheader("User-Agent", "blood-lambda-check")
        for name, value in headers:
            connection.putheader(name, value)
        if body is not None:
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body)
        began = time.monotonic()
        answer = connection.getresponse()
        response = Response(answer.status, answer.getheaders())
        pieces, size = [], 0
        # Older Pythons do not count down the length for read1, so count here.
        length = answer.length
        try:
            while size != length:
                piece = answer.read1(1 << 20)
                if not piece:
                    break
                size += len(piece)
                pieces.append(piece)
                response.arrivals.append((time.monotonic() - began, size))
            if length is not None and size != length:
                response.problem = "the connection ended %d bytes early" % (length - size)
        except (OSError, http.client.HTTPException) as error:
            response.problem = "%s while reading the body" % type(error).__name__
        response.body = b"".join(pieces)
        response.total = time.monotonic() - began
        return response
    except (OSError, http.client.HTTPException) as error:
        # Not the whole text: it can hold the host name.
        reason = getattr(error, "verify_message", "") or getattr(error, "strerror", "") or ""
        raise Unreachable(("%s %s" % (type(error).__name__, reason)).strip())
    finally:
        connection.close()
