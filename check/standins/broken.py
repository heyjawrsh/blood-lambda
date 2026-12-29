#!/usr/bin/env python3
"""Broken probes. Each class plants one bug in the correct probe from good.py.

The environment variable STANDIN_BREAK picks the class by its `name`.
"""

import json
import os
import socket
import sys
import time

from good import API, HandlerError, Probe


class WrongResponsePath(Probe):
    name = "wrong-response-path"

    def invocation_path(self, request_id, kind):
        return super().invocation_path(request_id, "result" if kind == "response" else kind)


class WrongErrorPath(Probe):
    name = "wrong-error-path"

    def invocation_path(self, request_id, kind):
        return super().invocation_path(request_id, "failure" if kind == "error" else kind)


class WrongRequestId(Probe):
    name = "wrong-request-id"

    def invocation_path(self, request_id, kind):
        return super().invocation_path("00000000-0000-0000-0000-000000000000", kind)


class ReportsTwice(Probe):
    name = "reports-twice"

    def send_response(self, invocation, result):
        super().send_response(invocation, result)
        super().send_response(invocation, result)

    def send_error(self, *arguments):
        super().send_error(*arguments)
        super().send_error(*arguments)


class NoErrorTypeHeader(Probe):
    name = "no-error-type-header"

    def error_headers(self, error_type):
        return {}


class EmptyTypeNoHeader(Probe):
    name = "empty-type-no-header"

    def error_headers(self, error_type):
        return super().error_headers(error_type) if error_type else {}


class EmptyTypeReplaced(Probe):
    name = "empty-type-replaced"

    def error_body(self, error_type, message):
        return super().error_body(error_type or "Error", message)


class HeaderTypeMismatch(Probe):
    name = "header-type-mismatch"

    def error_headers(self, error_type):
        return {"Lambda-Runtime-Function-Error-Type": "Unhandled"}


class BodyTypeMismatch(Probe):
    name = "body-type-mismatch"

    def error_body(self, error_type, message):
        return super().error_body("Error", message)


class NoErrorMessage(Probe):
    name = "no-error-message"

    def error_body(self, error_type, message):
        return {"errorType": error_type}


class ExitsAfterError(Probe):
    name = "exits-after-error"

    def after_error(self):
        sys.exit(1)


class CountResets(Probe):
    name = "count-resets"

    def after_error(self):
        self.count = 0


class CountStuck(Probe):
    name = "count-stuck"

    def handle(self, invocation, body):
        self.count = 1
        return super().handle(invocation, body)


class ManglesNonAscii(Probe):
    name = "mangles-non-ascii"

    def encode(self, value):
        return json.dumps(value, ensure_ascii=False).encode("ascii", "replace")


class ManglesEscapes(Probe):
    name = "mangles-escapes"

    def encode(self, value):
        return json.dumps(value, ensure_ascii=False).replace("\\n", " ").encode("utf-8")


class StopsAtNul(Probe):
    name = "stops-at-nul"

    def encode(self, value):
        if isinstance(value.get("value"), str):
            value = {"value": value["value"].split("\0")[0]}
        return super().encode(value)


class FloatNumbers(Probe):
    """Stores every number as a 64-bit float, as JavaScript does."""

    name = "float-numbers"

    def encode(self, value):
        def floats(item):
            if isinstance(item, dict):
                return {key: floats(entry) for key, entry in item.items()}
            if isinstance(item, list):
                return [floats(entry) for entry in item]
            if isinstance(item, int) and not isinstance(item, bool):
                return int(float(item))
            return item

        return super().encode(floats(value))


class IntegerNumbers(Probe):
    name = "drops-fractions"

    def encode(self, value):
        text = json.dumps(value, ensure_ascii=False)
        return json.dumps(json.loads(text, parse_float=lambda n: int(float(n)))).encode()


class DropsNull(Probe):
    name = "null-becomes-false"

    def encode(self, value):
        return super().encode({k: False if v is None else v for k, v in value.items()})


class PicksOpByText(Probe):
    """Looks for the op in the raw text instead of parsing the payload."""

    name = "op-by-text-search"

    def handle(self, invocation, body):
        if body.lstrip().startswith(b"{") and b'"op":"' in body:
            start = body.index(b'"op":"') + 6
            op = body[start : body.index(b'"', start)].decode()
            event = json.loads(body.decode())
            event["op"] = op
            body = json.dumps(event).encode()
        return super().handle(invocation, body)


class ShortPayloadBuffer(Probe):
    name = "payload-buffer-64k"

    def get_next(self):
        headers, body = super().get_next()
        return headers, body[:65536]


class SizeTruncated(Probe):
    name = "size-truncated"

    def size_data(self, count):
        return "a" * min(count, 65535)


class SizeCapped(Probe):
    name = "size-capped-4mib"

    def size_data(self, count):
        return "a" * min(count, 4 * 1024 * 1024)


class SizeMinimumTwo(Probe):
    name = "size-never-below-2"

    def size_data(self, count):
        return "a" * max(count, 2)


class RemainingZero(Probe):
    name = "remaining-zero"

    def remaining_ms(self, deadline_ms):
        return 0


class RemainingNegative(Probe):
    name = "remaining-negative"

    def remaining_ms(self, deadline_ms):
        return -super().remaining_ms(deadline_ms)


class RemainingTooLong(Probe):
    name = "remaining-too-long"

    def remaining_ms(self, deadline_ms):
        return super().remaining_ms(deadline_ms) + 500


class StaleContext(Probe):
    name = "stale-context"
    first = None

    def handle(self, invocation, body):
        self.first = self.first or invocation
        return super().handle(self.first, body)


class StaleTraceId(Probe):
    name = "stale-trace-id"
    trace = ""

    def handle(self, invocation, body):
        self.trace = invocation.get("Lambda-Runtime-Trace-Id", self.trace)
        result = super().handle(invocation, body)
        if "trace_id" in result:
            result["trace_id"] = self.trace
        return result


class DefaultFunctionName(Probe):
    name = "made-up-function-name"

    def handle(self, invocation, body):
        result = super().handle(invocation, body)
        if result.get("function_name") == "":
            result["function_name"] = "unknown"
        return result


class SleepsTooLittle(Probe):
    name = "sleep-returns-early"

    def handle(self, invocation, body):
        real, time.sleep = time.sleep, lambda seconds: None
        try:
            return super().handle(invocation, body)
        finally:
            time.sleep = real


class PollsInTightLoop(Probe):
    name = "next-tight-loop"
    next_timeout = 0.05

    def get_next(self):
        while True:
            try:
                return super().get_next()
            except socket.timeout:
                pass


class GivesUpWaiting(Probe):
    name = "next-times-out"
    next_timeout = 10


class InitExitsZero(Probe):
    name = "init-exits-zero"

    def init_failure(self):
        try:
            super().init_failure()
        except SystemExit:
            sys.exit(0)


class InitAsksFirst(Probe):
    name = "init-asks-for-next"

    def init_failure(self):
        self.get_next()
        super().init_failure()


class InitIgnored(Probe):
    name = "init-failure-ignored"

    def init_failure(self):
        pass


class InitWrongType(Probe):
    name = "init-wrong-type"

    def error_body(self, error_type, message):
        return super().error_body("Error" if error_type == "InitFailed" else error_type, message)


class UnknownOpSucceeds(Probe):
    name = "unknown-op-succeeds"

    def unknown_op(self, op):
        return {"error": "unknown op: " + op}


class LenientJson(Probe):
    """Ignores whatever follows the first JSON value."""

    name = "lenient-json"

    def handle(self, invocation, body):
        try:
            text = body.decode()
            body = text[: json.JSONDecoder().raw_decode(text)[1]].encode()
        except ValueError:
            pass
        return super().handle(invocation, body)


class LooseOpTypes(Probe):
    """Accepts events that are not an object with a string op."""

    name = "accepts-any-shape"

    def handle(self, invocation, body):
        try:
            event = json.loads(body)
        except ValueError:
            return super().handle(invocation, body)
        if not isinstance(event, dict) or not isinstance(event.get("op"), str):
            raise HandlerError("UnknownOp", "unknown op: %r" % event)
        return super().handle(invocation, body)


class WrongInvocationId(Probe):
    name = "wrong-invocation-id"

    def echo_headers(self, invocation):
        return {"Lambda-Runtime-Invocation-Id": "not-the-one-served"}


class NoInvocationId(Probe):
    name = "no-invocation-id"

    def echo_headers(self, invocation):
        return {}


class IgnoresContainerError(Probe):
    name = "ignores-500"

    def post(self, path, body, headers):
        self.call("POST", path, body=body, headers=headers)


class BareRejections(Probe):
    """Sends no errorMessage for events it rejects."""

    name = "rejections-without-message"

    def error_body(self, error_type, message):
        body = super().error_body(error_type, message)
        if error_type == "InvalidEvent":
            del body["errorMessage"]
        return body


class InvalidEventNoHeader(Probe):
    name = "invalid-event-no-header"

    def error_headers(self, error_type):
        return {} if error_type == "InvalidEvent" else super().error_headers(error_type)


class UnknownOpWrongHeader(Probe):
    name = "unknown-op-wrong-header"

    def error_headers(self, error_type):
        return super().error_headers("InvalidEvent" if error_type == "UnknownOp" else error_type)


class SaturatesIntegers(Probe):
    """Clamps integers that do not fit 64 bits."""

    name = "clamps-to-int64"

    def encode(self, value):
        if isinstance(value.get("value"), list):
            low, high = -(2**63), 2**63 - 1
            clamp = lambda n: min(max(n, low), high) if type(n) is int else n
            value = {"value": [clamp(n) for n in value["value"]]}
        return super().encode(value)


class AcceptsBadUtf8(Probe):
    name = "accepts-bad-utf8"

    def handle(self, invocation, body):
        return super().handle(invocation, body.decode("utf-8", "replace").encode("utf-8"))


# Hand-written HTTP clients with one mistake each.


class NaiveHttp(Probe):
    host = True
    any_case = True
    separator = ":"
    reads_all = True
    knows_chunked = True
    needs_length = False
    keeps_connection = False
    connection = None

    def get_next(self):
        host = "Host: %s\r\n" % self.address if self.host else ""
        request = "GET %s/invocation/next HTTP/1.1\r\n%s\r\n" % (API, host)
        address, port = self.address.split(":")
        if self.connection is None or not self.keeps_connection:
            self.connection = socket.create_connection((address, int(port)))
        self.connection.sendall(request.encode())
        data = self.connection.recv(65536)
        while self.reads_all and b"\r\n\r\n" not in data:
            data += self.connection.recv(65536)
        head, _, body = data.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        if lines[0].split(" ")[1] != "200":
            sys.exit("next answered: " + lines[0])
        pairs = [line.split(self.separator, 1) for line in lines[1:]]
        lower = {key.lower(): value.strip() for key, value in pairs}
        while self.reads_all:
            if self.knows_chunked and lower.get("transfer-encoding") == "chunked":
                if body.endswith(b"0\r\n\r\n"):
                    body = self.unchunk(body)
                    break
            elif "content-length" in lower:
                if len(body) >= int(lower["content-length"]):
                    break
            elif self.needs_length:
                body = b""  # no Content-Length, so it assumes no body
                break
            more = self.connection.recv(65536)
            if not more:
                break
            body += more
        if self.any_case:
            names = (
                "Lambda-Runtime-Aws-Request-Id", "Lambda-Runtime-Deadline-Ms",
                "Lambda-Runtime-Invoked-Function-Arn", "Lambda-Runtime-Trace-Id",
                "Lambda-Runtime-Invocation-Id",
            )
            return {name: lower[name.lower()] for name in names if name.lower() in lower}, body
        return {key: value.strip() for key, value in pairs}, body

    @staticmethod
    def unchunk(data):
        body = b""
        while True:
            size, _, data = data.partition(b"\r\n")
            if int(size, 16) == 0:
                return body
            body += data[: int(size, 16)]
            data = data[int(size, 16) + 2 :]


class NoHostHeader(NaiveHttp):
    name = "http-no-host"
    host = False


class CaseSensitiveHeaders(NaiveHttp):
    name = "http-case-sensitive"
    any_case = False


class NeedsSpaceAfterColon(NaiveHttp):
    name = "http-needs-space"
    separator = ": "


class ReadsOnce(NaiveHttp):
    name = "http-reads-once"
    reads_all = False


class NoChunked(NaiveHttp):
    name = "http-no-chunked"
    knows_chunked = False
    needs_length = True


class AssumesKeepAlive(NaiveHttp):
    name = "http-assumes-keep-alive"
    keeps_connection = True


def every_variant(base=Probe):
    for variant in base.__subclasses__():
        if "name" in vars(variant):
            yield variant
        yield from every_variant(variant)


if __name__ == "__main__":
    wanted = os.environ["STANDIN_BREAK"]
    {variant.name: variant for variant in every_variant()}[wanted]().run()
