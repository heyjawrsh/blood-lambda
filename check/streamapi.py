"""The fake runtime API for streamed responses.

Builds on fakeapi.py. For a response request it also records when each byte of
the body arrived, the chunk framing, the trailers, and who closed the
connection and when. Problems with the bytes themselves start with the number
of the contract's rule, such as "T2".

Source for the transport rules: runtimes-custom.html, "Implementing response
streaming in your runtime", under https://docs.aws.amazon.com/lambda/latest/dg/
"""

import re
import socket
import time

from common import CheckFailed, clip
from fakeapi import REPORT, BadRequest, Connection, FakeApi, Request, Session, describe_exit

MODE_HEADER = "Lambda-Runtime-Function-Response-Mode"
ERROR_TYPE = "Lambda-Runtime-Function-Error-Type"
ERROR_BODY = "Lambda-Runtime-Function-Error-Body"
CHUNK_SIZE = re.compile(rb"^([0-9A-Fa-f]{1,16})[ \t]*(;.*)?$")  # RFC 9112, section 7.1
TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")  # RFC 9110, section 5.6.2
REPLY_DELAY = 0.15  # shows whether the probe waits for the reply
CLOSE_LIMIT = 5


class StreamConnection(Connection):
    """Reads chunked bodies strictly and notes when bytes arrive."""

    def __init__(self, sock, number, api):
        super().__init__(sock, number)
        self.api = api
        self.filled_at = None

    def fill(self, what):
        super().fill(what)
        self.filled_at = time.time()

    def read_body(self, request):
        request.trailers = []
        request.arrivals = []  # (time, bytes of body so far)
        request.chunks = 0
        if self.filled_at is None:  # these bytes came together with the headers
            self.filled_at = time.time()
        chunked = (request.header("Transfer-Encoding") or "").lower() == "chunked"
        if not chunked:
            if request.method == "POST" and request.header("Content-Length") is None and REPORT.match(request.target):
                raise BadRequest(
                    "T1: %s has neither Transfer-Encoding: chunked nor Content-Length, so its body cannot be read"
                    % request
                )
            body = super().read_body(request)
            request.arrivals = [(self.filled_at, len(body))]
            self.carry(request)
            return body
        body = bytearray()
        self.api.open_body = (request, body)
        try:
            while True:
                line = self.take_line("a chunk size line (T2)")
                match = CHUNK_SIZE.match(line)
                if not match:
                    raise BadRequest(
                        "T2: expected a chunk size in hex after %d body bytes, saw %s" % (len(body), clip(repr(line), 80))
                    )
                size = int(match.group(1), 16)
                if size == 0:
                    break
                request.chunks += 1
                while size:
                    if not self.buffer:
                        self.fill("a chunk (T2)")
                    piece = self.buffer[:size]
                    del self.buffer[: len(piece)]
                    body += piece
                    size -= len(piece)
                    request.arrivals.append((self.filled_at, len(body)))
                if self.take(2, "the line break after a chunk (T2)") != b"\r\n":
                    raise BadRequest("T2: expected CR LF after a chunk that ends at body byte %d" % len(body))
            while True:
                line = self.take_line("the trailers or the final empty line (T2)").decode("latin-1")
                if not line:
                    break
                name, colon, value = line.partition(":")
                if not colon or not TOKEN.match(name):
                    raise BadRequest("T2: expected a `Name: value` trailer line, saw %s" % clip(repr(line), 120))
                request.trailers.append((name, value.strip(" \t")))
        finally:
            self.api.open_body = None
        self.carry(request)
        return bytes(body)

    def carry(self, request):
        """Connection.read_request builds a second Request; keep the details."""
        self.details = request.trailers, request.arrivals, request.chunks

    def read_request(self):
        self.details = [], [], 0
        self.filled_at = None
        request = super().read_request()
        if request is not None:
            request.trailers, request.arrivals, request.chunks = self.details
            request.ended_at = self.filled_at
            request.reply_from = request.replied_at = request.closed_at = None
            request.early_close = request.server_closed = False
        return request


class StreamApi(FakeApi):
    def __init__(self):
        self.open_body = None
        super().__init__()

    def serve(self, connection):
        connection = StreamConnection(connection.sock, connection.number, self)
        report = None
        try:
            while True:
                request = connection.read_request()
                if request is None:
                    break
                # A later request on the same connection breaks T4, which looks
                # at the connection numbers.
                streamed = REPORT.match(request.target) and request.target.endswith("/response")
                report = request if streamed else None
                if not self.answer(connection, request):
                    return
                if request.early_close:
                    request.early_close = self.refuses(connection.sock)
                request.replied_at = time.time()  # last, because checks wait for it
                if (request.header("Connection") or "").lower() == "close":
                    # RFC 9112, section 9.6: the server must close as well.
                    request.server_closed = True
                    connection.sock.shutdown(socket.SHUT_WR)
        except BadRequest as problem:
            with self.changed:
                if not self.closing:
                    text = str(problem)
                    if report is not None:
                        text = "T2: bytes after the end of the response body (%s)" % text
                    self.problems.append(text)
                    self.changed.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            if report is not None:
                report.closed_at = time.time()
            with self.changed:
                self.sockets.discard(connection.sock)
                self.changed.notify_all()
            connection.sock.close()


    def before_reply(self, connection, request):
        if request.target.endswith("/response"):
            time.sleep(REPLY_DELAY)
            request.early_close = self.hung_up(connection.sock)
            request.reply_from = time.time()  # nobody can have read it before this

    @staticmethod
    def refuses(sock):
        """True if the other side cannot read any more. A client that only
        finished sending looks the same until something is sent to it.
        """
        time.sleep(0.05)
        try:
            sock.recv(1)
            return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0
        except OSError:
            return True


class StreamSession(Session):
    api_class = StreamApi
    served = 0

    def invoke(self, payload, **options):
        self.served += 1
        return super().invoke(payload, **options)

    def explain(self):
        text = super().explain()
        opened = self.api.open_body
        if opened:
            text += " [%s is still open, %d body bytes so far]" % (opened[0], len(opened[1]))
        return text

    def reports(self, invocation):
        """Every report the probe sent for an invocation."""
        found = []
        for request in list(self.api.requests):
            match = REPORT.match(request.target)
            if match and match.group(1) == invocation.request_id:
                found.append(request)
        return found

    def stream(self, payload, **options):
        """Serves an event that must be answered with a streamed response."""
        invocation, request = self.invoke(payload, **options)
        self.expect_path(invocation, request)
        return invocation, request

    def expect_path(self, invocation, request, kinds=("response",)):
        wanted = ["/2018-06-01/runtime/invocation/%s/%s" % (invocation.request_id, kind) for kind in kinds]
        if request.method != "POST" or request.target not in wanted:
            raise CheckFailed(
                "payload %s: expected POST %s, saw %s with body %s"
                % (clip(repr(invocation.payload), 110), " or ".join(wanted), request, clip(repr(request.body)))
            )

    def settle(self, invocation):
        """Waits for the next `next`, then checks there was one report.

        Each served event used up one `next`, so one more must come. It may
        reach the server before the end of the response does, because the two
        use different connections.
        """

        def one_more():
            asked = [request for request in list(self.api.requests) if request.method == "GET"]
            return asked[self.served] if len(asked) > self.served else None

        found = self.wait_until(one_more, 10, "the probe to ask for the next invocation (S5)")
        reports = self.reports(invocation)
        if len(reports) != 1:
            raise CheckFailed(
                "expected one report for the invocation, saw %s" % ", ".join(str(report) for report in reports)
            )
        return found

    def alive(self):
        status = self.process.poll()
        if status is not None:
            raise CheckFailed("S5: expected the process to keep running, it %s" % describe_exit(status) + self.explain())


def names_in(request, header):
    """All names in a list header, which may be spread over several lines."""
    names = []
    for key, value in request.headers:
        if key.lower() == header.lower():
            names += [name.strip().lower() for name in value.split(",") if name.strip()]
    return names


def trailer(request, name):
    found = [value for key, value in request.trailers if key.lower() == name.lower()]
    if len(found) > 1:
        raise CheckFailed("S3: the trailer %s came %d times" % (name, len(found)))
    return found[0] if found else None


def arrival(request, count):
    """When the first `count` bytes of the body had arrived."""
    for at, total in request.arrivals:
        if total >= count:
            return at
    raise CheckFailed("expected at least %d body bytes, saw %d" % (count, len(request.body)))
