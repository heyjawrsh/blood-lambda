"""A fake Lambda runtime API and a session that runs a probe against it.

The server works on raw sockets so that a check can decide how each byte of a
response is written and can see exactly what the probe sends.

Paths, headers and status codes follow
https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html
"""

import collections
import re
import select
import socket
import subprocess
import threading
import time
import uuid

from common import CheckFailed, clip, parse_json

# runtimes-api.html: the endpoint from AWS_LAMBDA_RUNTIME_API, then the API
# version, then the resource path.
API = "/2018-06-01/runtime"
NEXT = API + "/invocation/next"
INIT_ERROR = API + "/init/error"
REPORT = re.compile(r"^/2018-06-01/runtime/invocation/([^/]+)/(response|error)$")

ERROR_TYPE_HEADER = "Lambda-Runtime-Function-Error-Type"
INVOCATION_ID_HEADER = "Lambda-Runtime-Invocation-Id"

# Set when the run is interrupted, so that every wait ends at once.
INTERRUPTED = threading.Event()


class Request:
    def __init__(self, connection, method, target, version, headers, body):
        self.connection = connection
        self.method = method
        self.target = target
        self.version = version
        self.headers = headers
        self.body = body
        self.received_at = time.time()

    def header(self, name):
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None

    def __str__(self):
        return "%s %s %s" % (self.method, self.target, self.version)


class Invocation:
    """One event to serve, and how to write it on the wire."""

    def __init__(
        self,
        payload,
        timeout_ms=30000,
        trace_id="Root=1-5bef4de7-ad49b0e87f6ef6c87fc2e700;Parent=9a9197af755a6419;Sampled=1",
        header_name=str,
        separator=": ",
        reverse_headers=False,
        framing="length",
        split=None,
        close=False,
        report_status=202,
    ):
        self.payload = payload
        self.request_id = str(uuid.uuid4())
        self.invocation_id = str(uuid.uuid4())
        self.arn = "arn:aws:lambda:us-east-2:123456789012:function:probe:" + uuid.uuid4().hex[:8]
        self.trace_id = trace_id
        self.timeout_ms = timeout_ms
        self.header_name = header_name
        self.separator = separator
        self.reverse_headers = reverse_headers
        self.framing = framing
        self.split = split
        self.close = close
        self.report_status = report_status
        self.deadline_ms = None
        self.served_at = None

    def render(self):
        """Returns the response as a list of byte strings, one per TCP write."""
        self.served_at = time.time()
        self.deadline_ms = int(self.served_at * 1000) + self.timeout_ms
        # runtimes-api.html, "Next invocation", response headers.
        headers = [
            ("Content-Type", "application/json"),
            ("Lambda-Runtime-Aws-Request-Id", self.request_id),
            ("Lambda-Runtime-Deadline-Ms", str(self.deadline_ms)),
            ("Lambda-Runtime-Invoked-Function-Arn", self.arn),
            (INVOCATION_ID_HEADER, self.invocation_id),
        ]
        if self.trace_id is not None:
            headers.append(("Lambda-Runtime-Trace-Id", self.trace_id))
        body = self.payload
        if self.framing == "length":
            headers.append(("Content-Length", str(len(body))))
        elif self.framing == "chunked":
            headers.append(("Transfer-Encoding", "chunked"))
            middle = len(body) // 2
            body = b"".join(
                b"%x\r\n%s\r\n" % (len(part), part) for part in (body[:middle], body[middle:]) if part
            ) + b"0\r\n\r\n"
        if self.close or self.framing == "close":
            headers.append(("Connection", "close"))
        if self.reverse_headers:
            headers.reverse()
        head = "HTTP/1.1 200 OK\r\n" + "".join(
            "%s%s%s\r\n" % (self.header_name(name), self.separator, value) for name, value in headers
        )
        head = head.encode("ascii") + b"\r\n"
        return self.split(head, body) if self.split else [head + body]


class BadRequest(Exception):
    pass


class Connection:
    def __init__(self, sock, number):
        self.sock = sock
        self.number = number
        self.buffer = bytearray()

    def fill(self, what):
        try:
            data = self.sock.recv(1 << 20)
        except socket.timeout:
            raise BadRequest(
                "the probe stopped sending before %s was complete (%d bytes waiting)"
                % (what, len(self.buffer))
            )
        if not data:
            raise BadRequest(
                "the probe closed the connection before %s was complete (%d bytes waiting)"
                % (what, len(self.buffer))
            )
        self.buffer += data

    def take(self, count, what):
        while len(self.buffer) < count:
            self.fill(what)
        data = bytes(self.buffer[:count])
        del self.buffer[:count]
        return data

    def take_line(self, what):
        while True:
            end = self.buffer.find(b"\r\n")
            if end >= 0:
                line = bytes(self.buffer[:end])
                del self.buffer[: end + 2]
                return line
            if len(self.buffer) > 1 << 16:
                raise BadRequest("%s is longer than 64 KiB" % what)
            self.fill(what)

    def read_request(self):
        """Reads one HTTP/1.1 request. Returns None if the probe hung up first."""
        self.sock.settimeout(None)
        if not self.buffer:
            data = self.sock.recv(1 << 20)
            if not data:
                return None
            self.buffer += data
        self.sock.settimeout(10)
        line = self.take_line("the request line").decode("latin-1")
        parts = line.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/"):
            raise BadRequest("expected a request line `METHOD path HTTP/1.1`, saw %s" % clip(line))
        method, target, version = parts
        headers = []
        while True:
            line = self.take_line("the request headers").decode("latin-1")
            if not line:
                break
            name, colon, value = line.partition(":")
            if not colon:
                raise BadRequest("expected a `Name: value` header line, saw %s" % clip(line))
            headers.append((name, value.strip(" \t")))
        body = self.read_body(Request(self.number, method, target, version, headers, b""))
        return Request(self.number, method, target, version, headers, body)

    def read_body(self, request):
        if (request.header("Expect") or "").lower() == "100-continue":
            self.sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        if (request.header("Transfer-Encoding") or "").lower() == "chunked":
            body = b""
            while True:
                size = int(self.take_line("a chunk size").split(b";")[0], 16)
                if size == 0:
                    while self.take_line("the trailers"):
                        pass
                    return body
                body += self.take(size, "a chunk")
                self.take(2, "a chunk")
        length = request.header("Content-Length")
        if length is None:
            if request.method == "POST":
                raise BadRequest(
                    "%s has neither Content-Length nor Transfer-Encoding: chunked, "
                    "so its body cannot be read" % request
                )
            return b""
        if not length.isdigit():
            raise BadRequest("%s has Content-Length %s" % (request, clip(length)))
        return self.take(int(length), "the %s-byte body of %s" % (length, request))


class FakeApi:
    def __init__(self):
        self.changed = threading.Condition()
        self.requests = []
        self.connections = 0
        self.waiting = 0  # `next` requests open right now
        self.abandoned = 0  # `next` requests the probe gave up on
        self.problems = []
        self.queue = collections.deque()
        self.current = None
        self.closing = False
        self.sockets = set()
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.address = "127.0.0.1:%d" % self.listener.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def close(self):
        with self.changed:
            self.closing = True
            sockets = list(self.sockets)
            self.changed.notify_all()
        # shutdown() wakes the accept thread; close() alone may leave it blocked.
        for sock in [self.listener] + sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.changed:
                if self.closing:
                    sock.close()
                    return
                self.connections += 1
                self.sockets.add(sock)
                connection = Connection(sock, self.connections)
            threading.Thread(target=self.serve, args=(connection,), daemon=True).start()

    def serve(self, connection):
        try:
            while True:
                request = connection.read_request()
                if request is None or not self.answer(connection, request):
                    return
                if (request.header("Connection") or "").lower() == "close":
                    return
        except BadRequest as problem:
            with self.changed:
                if not self.closing:
                    self.problems.append(str(problem))
                    self.changed.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self.changed:
                self.sockets.discard(connection.sock)
            connection.sock.close()

    def answer(self, connection, request):
        with self.changed:
            self.requests.append(request)
            self.changed.notify_all()
        if request.method == "GET" and request.target == NEXT:
            return self.answer_next(connection)
        status, body = self.judge(request)
        self.before_reply(connection, request)
        reason = {202: "Accepted", 400: "Bad Request", 404: "Not Found", 500: "Internal Server Error"}
        connection.sock.sendall(
            b"HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
            % (status, reason[status].encode(), len(body), body)
        )
        return True

    def before_reply(self, connection, request):
        """A hook for streamapi.py."""

    def judge(self, request):
        accepted = (202, b'{"status":"OK"}')
        if request.method == "POST" and request.target == INIT_ERROR:
            return accepted
        match = REPORT.match(request.target)
        if request.method != "POST" or not match:
            return 404, b'{"errorType":"NotFound","errorMessage":"no such path"}'
        current = self.current
        if current is None or match.group(1) != current.request_id:
            return 400, b'{"errorType":"InvalidRequestID","errorMessage":"Invalid request ID"}'
        # runtimes-api.html: Lambda rejects with 400 InvalidInvocationId when the
        # header is present and does not match. Leaving it out is accepted.
        echoed = request.header(INVOCATION_ID_HEADER)
        if echoed is not None and echoed != current.invocation_id:
            return 400, b'{"errorType":"InvalidInvocationId","errorMessage":"wrong invocation id"}'
        if current.report_status == 500:
            return 500, b'{"errorType":"Container","errorMessage":"non-recoverable"}'
        return accepted

    def answer_next(self, connection):
        with self.changed:
            self.waiting += 1
            self.changed.notify_all()
            try:
                while not self.queue:
                    if self.closing:
                        return False
                    if self.hung_up(connection.sock):
                        self.abandoned += 1
                        return False
                    self.changed.wait(0.05)
                invocation = self.queue.popleft()
                self.current = invocation
            finally:
                self.waiting -= 1
                self.changed.notify_all()
            pieces = invocation.render()
        for index, piece in enumerate(pieces):
            if index:
                time.sleep(0.01)  # paces the writes so they arrive separately
            connection.sock.sendall(piece)
        return not (invocation.close or invocation.framing == "close")

    @staticmethod
    def hung_up(sock):
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return False
        try:
            return sock.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True


class Session:
    """A probe process running against its own fake API.

    Use as a context manager: the process and the server are gone afterwards.
    """

    api_class = FakeApi

    FUNCTION_ENV = {
        # configuration-envvars.html, "Defined runtime environment variables".
        "AWS_LAMBDA_FUNCTION_NAME": "probe-function",
        "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": "512",
        "AWS_LAMBDA_FUNCTION_VERSION": "$LATEST",
        "AWS_REGION": "us-east-2",
        "_HANDLER": "probe",
        "LANG": "en_US.UTF-8",
    }

    def __init__(self, probe, env=None, without=()):
        self.api = self.api_class()
        self.output = collections.deque(maxlen=20)
        environment = {"PATH": "/usr/bin:/bin"}
        environment.update(self.FUNCTION_ENV)
        environment.update(probe.env)
        environment.update(env or {})
        for name in without:
            environment.pop(name, None)
        environment["AWS_LAMBDA_RUNTIME_API"] = self.api.address
        try:
            self.process = subprocess.Popen(
                probe.command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        except OSError as error:
            self.api.close()
            raise CheckFailed("the probe could not be started: %s" % error)
        self.reader = threading.Thread(target=self.read_output, daemon=True)
        self.reader.start()

    def read_output(self):
        for line in self.process.stdout:
            self.output.append(line.decode("utf-8", "replace").rstrip())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        self.api.close()
        self.reader.join(2)
        self.process.stdout.close()

    # Waiting

    def explain(self):
        """Extra facts for a failure message."""
        parts = []
        status = self.process.poll()
        if status is not None:
            parts.append("the probe %s" % describe_exit(status))
            self.reader.join(1)
        if self.api.problems:
            parts.append("; ".join(self.api.problems[-3:]))
        sent = [str(request) for request in self.api.requests[-4:]]
        parts.append("last requests: %s" % (", ".join(sent) or "none"))
        if self.output:
            parts.append("probe output: %s" % clip(" | ".join(self.output)))
        return " [%s]" % "; ".join(parts)

    def wait_until(self, ready, timeout, expected, needs_process=True):
        """Waits until ready() is truthy and returns it, or fails saying why."""
        deadline = time.monotonic() + timeout
        exited = False
        with self.api.changed:
            while True:
                value = ready()
                if value:
                    return value
                if INTERRUPTED.is_set():
                    raise CheckFailed("interrupted")
                if exited or self.api.problems or time.monotonic() >= deadline:
                    break
                # Look once more after an exit: its last request may still be
                # on its way through the socket.
                exited = needs_process and self.process.poll() is not None
                self.api.changed.wait(0.3 if exited else 0.05)
        reason = "" if self.api.problems or exited else " within %g seconds" % timeout
        raise CheckFailed("expected %s%s" % (expected, reason) + self.explain())

    def next_count(self):
        return sum(1 for r in self.api.requests if r.method == "GET" and r.target == NEXT)

    def wait_for_next(self, count, when):
        self.wait_until(
            lambda: self.next_count() >= count, 10, "the probe to GET %s %s" % (NEXT, when)
        )

    # Driving

    def invoke(self, payload, timeout=20, **options):
        """Serves one invocation and returns it with the probe's report."""
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        invocation = Invocation(payload, **options)
        label = clip(payload.decode("utf-8", "replace"), 80)
        with self.api.changed:
            seen = len(self.api.requests)
            self.api.queue.append(invocation)
            self.api.changed.notify_all()

        def report():
            for request in self.api.requests[seen:]:
                if request.method != "GET":
                    return request
            return None

        self.wait_until(
            lambda: invocation.served_at, 10, "the probe to ask for an invocation (GET %s)" % NEXT
        )
        request = self.wait_until(report, timeout, "a response or error for payload %s" % label)
        return invocation, request

    def expect(self, kind, invocation, request):
        """Checks the report's method and path, and returns its parsed body."""
        # runtimes-api.html, "Invocation response" and "Invocation error":
        # POST /runtime/invocation/AwsRequestId/response or /error.
        wanted = "%s/invocation/%s/%s" % (API, invocation.request_id, kind)
        label = "payload %s" % clip(invocation.payload.decode("utf-8", "replace"), 80)
        if request.method != "POST" or request.target != wanted:
            raise CheckFailed(
                "%s: expected POST %s, saw %s with body %s"
                % (label, wanted, request, clip(request.body.decode("utf-8", "replace")))
            )
        return parse_json(request.body, label)

    def success(self, payload, **options):
        return self.expect("response", *self.invoke(payload, **options))

    def error(self, payload, **options):
        invocation, request = self.invoke(payload, **options)
        return self.expect("error", invocation, request), request


def describe_exit(status):
    if status < 0:
        return "was killed by signal %d" % -status
    return "exited with status %d" % status
