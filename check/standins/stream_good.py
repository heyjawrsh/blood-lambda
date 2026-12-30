#!/usr/bin/env python3
"""A correct stream probe in Python, used to prove that the check can pass.

Written against AWS's page on response streaming in custom runtimes and the
probe's contract. stream_broken.py subclasses it to plant one bug at a time.
"""

import base64
import json
import re
import socket
import time

from good import API, HandlerError, Probe, reject_constant

HEAD_TYPE = "application/vnd.awslambda.http-integration-response"
ERROR_TYPE = "Lambda-Runtime-Function-Error-Type"
ERROR_BODY = "Lambda-Runtime-Function-Error-Body"
LETTERS = b"abcdefghijklmnopqrstuvwxyz"


class Stream:
    """One streamed response. The request starts with the first byte."""

    def __init__(self, probe, invocation):
        self.probe = probe
        self.invocation = invocation
        self.content_type = "application/octet-stream"
        self.head = b""
        self.sock = None

    # What the handler calls

    def set_head(self, head):
        self.content_type = HEAD_TYPE
        self.head = json.dumps(head, ensure_ascii=False).encode("utf-8") + self.delimiter()

    def write(self, data):
        if data:
            self.start()
            self.send(data)

    # What the runtime calls

    def end(self):
        self.start()
        self.finish([])

    def fail(self, error):
        self.finish(self.error_trailers(error))

    # Transport

    def delimiter(self):
        return bytes(8)

    def headers(self):
        return [
            ("Host", self.probe.address),
            ("Content-Type", self.content_type),
            ("Lambda-Runtime-Function-Response-Mode", "streaming"),
            ("Transfer-Encoding", "chunked"),
            ("Trailer", "%s, %s" % (ERROR_TYPE, ERROR_BODY)),
        ] + list(self.probe.echo_headers(self.invocation).items())

    def start(self):
        if self.sock:
            return
        host, port = self.probe.address.split(":")
        self.sock = socket.create_connection((host, int(port)))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        path = self.probe.invocation_path(self.invocation["Lambda-Runtime-Aws-Request-Id"], "response")
        lines = ["POST %s HTTP/1.1" % path] + ["%s: %s" % pair for pair in self.headers()]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        if self.head:
            self.send(self.head)

    def send(self, data):
        self.sock.sendall(b"%x\r\n%s\r\n" % (len(data), data))

    def shorten(self, error):
        """AWS's emulator refuses trailers of more than about 4 KB."""
        message = error.message
        while True:
            body = json.dumps(self.probe.error_body(error.error_type, message)).encode("utf-8")
            lines = len(ERROR_TYPE + ERROR_BODY + error.error_type) + 8 + 4 * -(-len(body) // 3)
            if lines < 3900 or not message:
                return body
            message = message[: len(message) * 3 // 4]

    def error_trailers(self, error):
        safe = re.match(r"^([!-~]([ -~]*[!-~])?)?$", error.error_type) and "\n" not in error.error_type
        body = self.shorten(error)
        return [
            (ERROR_TYPE, error.error_type if safe else "Function.Unknown"),
            (ERROR_BODY, base64.b64encode(body).decode("ascii")),
        ]

    def finish(self, trailers):
        lines = "".join("%s: %s\r\n" % pair for pair in trailers)
        self.sock.sendall(("0\r\n%s\r\n" % lines).encode("latin-1"))
        self.read_reply()
        self.close()

    def read_reply(self):
        data = b""
        while b"\r\n\r\n" not in data:
            more = self.sock.recv(65536)
            if not more:
                return
            data += more
        head, _, body = data.partition(b"\r\n\r\n")
        length = int(re.search(rb"(?i)content-length: *(\d+)", head).group(1))
        while len(body) < length:
            body += self.sock.recv(65536)

    def close(self):
        self.sock.close()


def need(condition, what):
    if not condition:
        raise HandlerError("BadInput", what)


class StreamProbe(Probe):
    stream_class = Stream

    def run_one(self):
        invocation, body = self.get_next()
        self.count += 1
        stream = self.stream_class(self, invocation)
        try:
            self.handler(self.parse(body), stream)
        except HandlerError as error:
            self.report_failure(invocation, stream, error)
        else:
            stream.end()

    def report_failure(self, invocation, stream, error):
        if stream.sock:
            stream.fail(error)
        else:
            self.send_error(invocation, error.error_type, error.message)

    def run(self):
        import os

        if os.environ.get("PROBE_INIT_FAIL") == "1":
            self.init_failure()
        while True:
            self.run_one()

    def parse(self, body):
        try:
            event = json.loads(body.decode("utf-8"), parse_constant=reject_constant)
            if self.from_url(event):
                body = event["body"].encode("utf-8")
                if event.get("isBase64Encoded"):
                    body = base64.b64decode(body, validate=True)
                event = json.loads(body.decode("utf-8"), parse_constant=reject_constant)
        except ValueError as error:
            raise HandlerError("InvalidEvent", "payload is not valid JSON: %s" % error)
        if not isinstance(event, dict) or not isinstance(event.get("op"), str):
            raise HandlerError("InvalidEvent", "payload is not an object with a string op")
        return event

    def from_url(self, event):
        """Contract: a function URL's event holds the input in `body`."""
        return (
            isinstance(event, dict) and "op" not in event and isinstance(event.get("requestContext"), dict)
            and isinstance(event.get("body"), str)
        )

    def handler(self, event, stream):
        if event["op"] == "stream":
            self.op_stream(event, stream)
        elif event["op"] == "big":
            self.op_big(event, stream)
        elif event["op"] == "count":
            stream.write(json.dumps({"count": self.count}).encode())
        else:
            self.unknown_op(event["op"])

    def op_stream(self, event, stream):
        parts, gap, http = event.get("parts"), event.get("gap_ms", 0), event.get("http")
        kind, fail = event.get("content_type"), event.get("fail")
        need(isinstance(parts, list) and all(isinstance(part, str) for part in parts), "parts")
        need(type(gap) is int and gap >= 0, "gap_ms")
        if event.get("b64"):
            try:
                parts = [base64.b64decode(part, validate=True) for part in parts]
            except ValueError as error:
                need(False, "b64: %s" % error)
        else:
            parts = [part.encode("utf-8") for part in parts]
        if kind is not None:
            need(isinstance(kind, str) and re.match(r"^[!-~][ -~]*$", kind) and kind != HEAD_TYPE, "content_type")
            need(http is None, "content_type with http")
            stream.content_type = kind
        if http is not None:
            need(isinstance(http, dict) and type(http.get("status")) is int, "http")
            head = {"statusCode": http["status"]}
            if http.get("headers") is not None:
                need(isinstance(http["headers"], dict), "headers")
                need(all(isinstance(value, str) for value in http["headers"].values()), "headers")
                head["headers"] = http["headers"]
            if http.get("cookies") is not None:
                need(isinstance(http["cookies"], list), "cookies")
                head["cookies"] = http["cookies"]
            stream.set_head(head)
        if fail is not None:
            need(isinstance(fail, dict) and isinstance(fail.get("type"), str), "fail")
            need(isinstance(fail.get("message"), str), "fail")
        for index, part in enumerate(parts):
            if index and gap:
                time.sleep(gap / 1000)
            stream.write(part)
        if fail is not None:
            raise HandlerError(fail["type"], fail["message"])

    def op_big(self, event, stream):
        total, size = event.get("bytes"), event.get("chunk")
        need(type(total) is int and total >= 0 and type(size) is int and size > 0, "bytes or chunk")
        gap, at = event.get("gap_ms"), event.get("gap_at")
        need((gap is None) == (at is None) and type(gap or 0) is int and type(at or 0) is int, "gap_ms and gap_at")
        letters = LETTERS * (size // 26 + 2)
        for start in range(0, total, size):
            end = min(start + size, total)
            stream.write(letters[start % 26 : start % 26 + end - start])
            if gap is not None and end >= at:
                time.sleep(gap / 1000)
                gap = None


if __name__ == "__main__":
    StreamProbe().run()
