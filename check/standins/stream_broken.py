#!/usr/bin/env python3
"""Broken stream probes. Each class plants one bug in stream_good.py.

The environment variable STANDIN_BREAK picks the class by its `name`. A bug in
the transport is a Stream class with a name; Broken wraps it in a probe.
"""

import base64
import http.client
import json
import os
import socket
import sys
import time

from good import HandlerError
from stream_good import ERROR_BODY, ERROR_TYPE, HEAD_TYPE, LETTERS, Stream, StreamProbe

# T5 and S6: holding data back


class Buffered(Stream):
    """Collects every write and sends them when the handler is done."""

    name = "buffers-until-finish"
    held = None

    def holds(self, data):
        return True

    def write(self, data):
        if self.held is None:
            self.held = []
        if data and self.holds(data):
            self.held.append(data)
        else:
            super().write(data)

    def flush(self):
        held, self.held = self.held or [], []
        for data in held:
            Stream.write(self, data)

    def finish(self, trailers):
        self.flush()
        super().finish(trailers)


class BufferedProbe(StreamProbe):
    """Buffers only for some events."""

    def when(self, event):
        raise NotImplementedError

    def handler(self, event, stream):
        if self.when(event):
            stream.__class__ = Buffered
        super().handler(event, stream)

    def report_failure(self, invocation, stream, error):
        if isinstance(stream, Buffered) and stream.held:
            stream.start()
        super().report_failure(invocation, stream, error)


class BuffersAll(BufferedProbe):
    name = "buffers-until-finish"

    def when(self, event):
        return True


class BuffersBig(BufferedProbe):
    name = "buffers-big-only"

    def when(self, event):
        return event["op"] == "big"


class BuffersWithHead(BufferedProbe):
    name = "buffers-with-head"

    def when(self, event):
        return bool(event.get("http"))


class BuffersWhenFailing(BufferedProbe):
    name = "buffers-when-failing"

    def when(self, event):
        return bool(event.get("fail"))


class BuffersBinary(BufferedProbe):
    name = "buffers-binary"

    def when(self, event):
        return bool(event.get("b64"))


class OneLate(Stream):
    """Every write sends the data of the write before it."""

    name = "one-write-late"
    held = b""

    def write(self, data):
        if data:
            self.start()
            if self.held:
                self.send(self.held)
            self.held = data

    def finish(self, trailers):
        if self.held:
            self.send(self.held)
        super().finish(trailers)


class SmallBuffer(Stream):
    """Sends only when 4 KiB have come together, as a buffered writer does."""

    name = "buffers-small-writes"
    held = b""

    def write(self, data):
        if data:
            self.start()
            self.held += data
            if len(self.held) >= 4096:
                self.send(self.held)
                self.held = b""

    def finish(self, trailers):
        if self.held:
            self.send(self.held)
        super().finish(trailers)


class HoldsTail(Stream):
    """Sends 4 KiB blocks and keeps the rest of a large write back."""

    name = "holds-tail-of-large-writes"
    held = b""

    def write(self, data):
        if data:
            self.start()
            data = self.held + data
            keep = len(data) % 4096 or 4096 if len(data) >= 4096 else 0
            self.held = data[len(data) - keep :] if keep else b""
            if len(data) > keep:
                self.send(data[: len(data) - keep])

    def finish(self, trailers):
        if self.held:
            self.send(self.held)
        super().finish(trailers)


class Replays(StreamProbe):
    """Runs the handler to the end, then plays its writes with the pauses."""

    name = "replays-with-pauses"

    def handler(self, event, stream):
        tape, real = [], stream.write
        stream.write = lambda data: tape.append((time.monotonic(), data))
        try:
            super().handler(event, stream)
        except HandlerError as error:
            self.play(tape, real)
            raise error
        self.play(tape, real)

    @staticmethod
    def play(tape, write):
        for number, (at, data) in enumerate(tape):
            if number and at - tape[number - 1][0] > 0.05:
                time.sleep(at - tape[number - 1][0])
            write(data)


# T1 to T4: the request


class HeaderBug(Stream):
    def headers(self):
        return self.change(dict(super().headers()))

    def change(self, headers):
        raise NotImplementedError


class NoMode(HeaderBug):
    name = "no-mode-header"

    def change(self, headers):
        del headers["Lambda-Runtime-Function-Response-Mode"]
        return list(headers.items())


class WrongMode(HeaderBug):
    name = "wrong-mode-value"

    def change(self, headers):
        return list(dict(headers, **{"Lambda-Runtime-Function-Response-Mode": "chunked"}).items())


class ExtraLength(HeaderBug):
    name = "sends-content-length"

    def change(self, headers):
        return list(headers.items()) + [("Content-Length", "5")]


class NotChunked(Buffered):
    """An ordinary response with a Content-Length."""

    name = "not-chunked"

    def headers(self):
        headers = [pair for pair in super().headers() if pair[0] != "Transfer-Encoding"]
        return headers + [("Content-Length", str(len(self.head) + sum(map(len, self.held or []))))]

    def send(self, data):
        self.sock.sendall(data)

    def finish(self, trailers):
        self.flush()
        self.read_reply()
        self.close()


class NotChunkedProbe(StreamProbe):
    name = "not-chunked"
    stream_class = NotChunked

    def report_failure(self, invocation, stream, error):
        if stream.held:
            stream.end()
        else:
            super().report_failure(invocation, stream, error)


class NoTrailerHeader(HeaderBug):
    name = "no-trailer-header"

    def change(self, headers):
        del headers["Trailer"]
        return list(headers.items())


class HalfTrailerHeader(HeaderBug):
    name = "trailer-header-names-one"

    def change(self, headers):
        return list(dict(headers, Trailer=ERROR_TYPE).items())


class TwoTrailerLines(HeaderBug):
    """Allowed: two Trailer lines, in lower case, as in AWS's own client."""

    name = "two-trailer-lines"

    def change(self, headers):
        del headers["Trailer"]
        return list(headers.items()) + [("trailer", ERROR_TYPE.lower()), ("trailer", ERROR_BODY.lower())]


class AlwaysTrailers(Stream):
    name = "trailers-on-success"

    def finish(self, trailers):
        super().finish(trailers or [(ERROR_TYPE, "Function.None"), (ERROR_BODY, "e30=")])


class ExtraTrailer(Stream):
    name = "extra-trailer"

    def finish(self, trailers):
        super().finish(trailers + [("X-Checksum", "1")] if trailers else [])


class SaysClose(HeaderBug):
    """Allowed: asks the server to close, and waits for that."""

    name = "connection-close-header"

    def change(self, headers):
        return list(headers.items()) + [("Connection", "close")]

    def close(self):
        while self.sock.recv(4096):
            pass
        super().close()


class Reuses(Stream):
    name = "reuses-connection"

    def close(self):
        self.probe.kept = self.sock


class ReusesProbe(StreamProbe):
    name = "reuses-connection"
    stream_class = Reuses
    kept = None

    def call(self, method, path, body=None, headers=None, timeout=None):
        connection = http.client.HTTPConnection(self.address)
        connection.sock, self.kept = self.kept, None
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        try:
            return response.status, response.headers, response.read()
        finally:
            connection.close()


class NeverCloses(Stream):
    name = "never-closes"
    open_sockets = []

    def close(self):
        self.open_sockets.append(self.sock)


class ClosesEarly(Stream):
    name = "closes-before-reply"

    def read_reply(self):
        pass


class ClosesThenWaits(ClosesEarly):
    """Closes without the reply, but does not ask for the next event early."""

    name = "closes-early-then-waits"

    def close(self):
        super().close()
        time.sleep(0.4)


class HalfCloses(Stream):
    """Allowed: says that it has finished sending, then reads the reply."""

    name = "half-closes"

    def read_reply(self):
        self.sock.shutdown(socket.SHUT_WR)
        super().read_reply()


class AsksEarly(Stream):
    """Asks for the next event first, and reads the reply after that."""

    name = "asks-before-reply"

    def read_reply(self):
        early = http.client.HTTPConnection(self.probe.address)
        early.request("GET", "/2018-06-01/runtime/invocation/next")
        self.probe.early = early
        super().read_reply()


class AsksEarlyProbe(StreamProbe):
    name = "asks-before-reply"
    stream_class = AsksEarly
    early = None

    def get_next(self):
        if self.early is None:
            return super().get_next()
        connection, self.early = self.early, None
        response = connection.getresponse()
        try:
            return response.headers, response.read()
        finally:
            connection.close()


class NoFinalChunk(Stream):
    name = "no-final-chunk"

    def finish(self, trailers):
        self.close()


class DecimalSizes(Stream):
    name = "decimal-chunk-sizes"

    def send(self, data):
        self.sock.sendall(b"%d\r\n%s\r\n" % (len(data), data))


class EmptyEnds(Stream):
    """An empty write becomes the zero chunk that ends the body."""

    name = "empty-part-ends-body"

    def write(self, data):
        if data or self.sock:
            self.start()
            self.send(data)


class TrailingBytes(Stream):
    name = "bytes-after-end"

    def read_reply(self):
        self.sock.sendall(b"\r\n\r\n")
        super().read_reply()


# S1: the body


class DropsLast(Stream):
    name = "drops-last-part"
    held = None

    def write(self, data):
        if data:
            self.start()
            if self.held:
                self.send(self.held)
            self.held = data


class TextOnly(Stream):
    name = "text-only"

    def write(self, data):
        super().write(data.decode("utf-8", "replace").encode("utf-8"))


class StopsAtNull(Stream):
    name = "stops-at-null-byte"

    def write(self, data):
        super().write(data.split(b"\0")[0])


class CutsLargeWrites(Stream):
    name = "cuts-writes-at-1-mib"

    def write(self, data):
        super().write(data[: 1 << 20])


class NoAnswerWithoutParts(StreamProbe):
    name = "error-without-parts"

    def handler(self, event, stream):
        super().handler(event, stream)
        if not stream.sock:
            raise HandlerError("EmptyResponse", "nothing was written")


class IgnoresType(HeaderBug):
    name = "ignores-content-type"

    def change(self, headers):
        if headers["Content-Type"] != HEAD_TYPE:
            headers["Content-Type"] = "application/octet-stream"
        return list(headers.items())


# S2: the HTTP head


class SevenNulls(Stream):
    name = "seven-null-bytes"

    def delimiter(self):
        return bytes(7)


class NineNulls(Stream):
    name = "nine-null-bytes"

    def delimiter(self):
        return bytes(9)


class HeadBug(Stream):
    def set_head(self, head):
        super().set_head(self.change(head))

    def change(self, head):
        return head


class ExtraKey(HeadBug):
    name = "extra-key-in-head"

    def change(self, head):
        return dict(head, isBase64Encoded=False)


class TextStatus(HeadBug):
    name = "status-as-text"

    def change(self, head):
        return dict(head, statusCode=str(head["statusCode"]))


class NoCookies(HeadBug):
    name = "drops-cookies"

    def change(self, head):
        return {key: value for key, value in head.items() if key != "cookies"}


class JsonType(HeadBug):
    name = "wrong-type-with-head"

    def set_head(self, head):
        super().set_head(head)
        self.content_type = "application/json"


class HeadTypeAlways(HeaderBug):
    name = "head-type-without-head"

    def change(self, headers):
        return list(dict(headers, **{"Content-Type": HEAD_TYPE}).items())


class HeadOnFirstWrite(Stream):
    """Leaves the head out when nothing is written, as AWS's client does."""

    name = "no-head-without-parts"

    def end(self):
        if not self.sock:
            self.head = b""
        super().end()


# S3 and S4: failures


class TrailerBug(Stream):
    def error_trailers(self, error):
        pairs = dict(super().error_trailers(error))
        self.change(pairs, error)
        return list(pairs.items())


class PlainBody(TrailerBug):
    name = "error-body-not-base64"

    def change(self, pairs, error):
        pairs[ERROR_BODY] = json.dumps({"errorType": error.error_type, "errorMessage": error.message})


class UrlBase64(TrailerBug):
    name = "error-body-without-padding"

    def change(self, pairs, error):
        pairs[ERROR_BODY] = pairs[ERROR_BODY].rstrip("=").replace("+", "-").replace("/", "_")


class NoMessage(TrailerBug):
    name = "error-body-without-message"

    def change(self, pairs, error):
        pairs[ERROR_BODY] = base64.b64encode(json.dumps({"errorType": error.error_type}).encode()).decode()


class FixedType(TrailerBug):
    name = "fixed-error-type"

    def change(self, pairs, error):
        pairs[ERROR_TYPE] = "Runtime.StreamError"


class NoEmptyType(TrailerBug):
    name = "no-trailer-for-empty-type"

    def change(self, pairs, error):
        if not error.error_type:
            del pairs[ERROR_TYPE]


class RawType(TrailerBug):
    name = "raw-error-type"

    def change(self, pairs, error):
        pairs[ERROR_TYPE] = error.error_type.encode("utf-8").decode("latin-1")


class ShortMessages(Stream):
    name = "cuts-messages-at-1000"

    def error_trailers(self, error):
        return super().error_trailers(HandlerError(error.error_type, error.message[:1000]))


class LongMessages(Stream):
    """Allowed by the contract, but AWS's emulator refuses it."""

    name = "never-shortens-messages"

    def shorten(self, error):
        return json.dumps(self.probe.error_body(error.error_type, error.message)).encode("utf-8")


class NoTrailersAfterHead(Stream):
    name = "no-trailers-after-head"

    def fail(self, error):
        self.finish([] if self.head else self.error_trailers(error))


class HidesFailure(StreamProbe):
    """Ends a failed stream as if nothing had happened."""

    name = "hides-failure"

    def report_failure(self, invocation, stream, error):
        if stream.sock:
            stream.end()
        else:
            super().report_failure(invocation, stream, error)


class ErrorAfterBytes(StreamProbe):
    name = "error-endpoint-after-bytes"

    def report_failure(self, invocation, stream, error):
        if stream.sock:
            stream.end()
        self.send_error(invocation, error.error_type, error.message)


class ErrorInstead(StreamProbe):
    """Leaves the stream hanging and calls the error endpoint."""

    name = "abandons-stream-on-error"

    def report_failure(self, invocation, stream, error):
        if stream.sock:
            stream.close()
        self.send_error(invocation, error.error_type, error.message)


class StreamsEarlyFailure(StreamProbe):
    """Sends trailers when nothing was written, as AWS's client does."""

    name = "trailers-when-nothing-written"

    def report_failure(self, invocation, stream, error):
        if error.error_type not in ("InvalidEvent", "UnknownOp"):
            stream.start()
        super().report_failure(invocation, stream, error)


class EmptyFailureSucceeds(StreamProbe):
    name = "empty-parts-hide-failure"

    def op_stream(self, event, stream):
        if event.get("fail") and event.get("parts") and not any(event["parts"]):
            event = dict(event, fail=None)
        super().op_stream(event, stream)


# S5, count, big, errors


class ExitsAfterFailure(StreamProbe):
    name = "exits-after-failed-stream"

    def report_failure(self, invocation, stream, error):
        super().report_failure(invocation, stream, error)
        if stream.sock:
            os._exit(1)


class ExitsAfterStream(StreamProbe):
    name = "exits-after-stream"

    def run_one(self):
        super().run_one()
        os._exit(0)


class CountResets(StreamProbe):
    name = "count-resets-after-failure"

    def report_failure(self, invocation, stream, error):
        super().report_failure(invocation, stream, error)
        self.count = 0


class CountStuck(StreamProbe):
    name = "count-not-per-process"

    def handler(self, event, stream):
        self.count = 1
        super().handler(event, stream)


class BigBug(StreamProbe):
    def write_big(self, event, write):
        raise NotImplementedError

    def op_big(self, event, stream):
        real = stream.write
        stream.write = lambda data: self.write_big(event, real, data)
        super().op_big(event, stream)


class BigRestarts(StreamProbe):
    """Starts the alphabet again with every write."""

    name = "big-wrong-content"

    def op_big(self, event, stream):
        if type(event.get("bytes")) is not int or type(event.get("chunk")) is not int or event["chunk"] <= 0:
            return super().op_big(event, stream)
        for start in range(0, event["bytes"], event["chunk"]):
            size = min(event["chunk"], event["bytes"] - start)
            stream.write((LETTERS * (size // 26 + 1))[:size])


class BigShort(BigBug):
    name = "big-stops-at-16-million"
    sent = 0

    def write_big(self, event, write, data):
        self.sent = self.sent + len(data) if self.sent else len(data)
        if event["bytes"] <= 16000000 or self.sent <= 16000000:
            write(data)


class BigLosesBytes(BigBug):
    """Loses a byte now and then when writes are tiny."""

    name = "big-loses-tiny-writes"
    writes = 0

    def write_big(self, event, write, data):
        self.writes += 1
        if len(data) > 1 or self.writes % 50000:
            write(data)


class BigInMemory(StreamProbe):
    """Right in every byte, but holds the whole response. Worth a warning."""

    name = "big-in-memory"

    def op_big(self, event, stream):
        if type(event.get("bytes")) is int and event["bytes"] > 0 and event.get("gap_ms") is None:
            self.whole = (LETTERS * (event["bytes"] // 26 + 1))[: event["bytes"]]
        super().op_big(event, stream)


class StreamsRejections(StreamProbe):
    """Answers bad events with a stream that ends in trailers."""

    name = "streams-rejected-events"

    def report_failure(self, invocation, stream, error):
        if error.error_type in ("InvalidEvent", "UnknownOp"):
            stream.start()
        super().report_failure(invocation, stream, error)


class ExitsOnOddInput(StreamProbe):
    name = "exits-on-undefined-input"

    def report_failure(self, invocation, stream, error):
        if error.error_type == "BadInput":
            os._exit(1)
        super().report_failure(invocation, stream, error)


class SilentOnOddInput(StreamProbe):
    """Never reports an undefined input and asks for the next event."""

    name = "no-report-for-undefined-input"

    def report_failure(self, invocation, stream, error):
        if error.error_type != "BadInput":
            super().report_failure(invocation, stream, error)


class TwoReports(StreamProbe):
    name = "two-reports-for-undefined-input"

    def report_failure(self, invocation, stream, error):
        super().report_failure(invocation, stream, error)
        if error.error_type == "BadInput":
            stream.end()


class IgnoresInitFail(StreamProbe):
    name = "init-failure-ignored"

    def init_failure(self):
        pass


class NoInvocationId(StreamProbe):
    name = "no-invocation-id"

    def echo_headers(self, invocation):
        return {}


class WrongInvocationId(StreamProbe):
    name = "wrong-invocation-id"

    def echo_headers(self, invocation):
        return {"Lambda-Runtime-Invocation-Id": "not-the-one-served"}


# Probes that do nothing


class DoesNothing(StreamProbe):
    name = "does-nothing"

    def run(self):
        while True:
            time.sleep(60)


class IgnoresUrlBody(StreamProbe):
    name = "ignores-url-body"

    def from_url(self, event):
        return False


class UrlBodyNeverBase64(StreamProbe):
    name = "url-body-never-base64"

    def from_url(self, event):
        found = super().from_url(event)
        if found:
            event["isBase64Encoded"] = False
        return found


class UnwrapsAnyBody(StreamProbe):
    name = "unwraps-any-body"

    def from_url(self, event):
        return isinstance(event, dict) and "op" not in event and isinstance(event.get("body"), str)


class UrlBodyComesFirst(StreamProbe):
    name = "url-body-comes-first"

    def from_url(self, event):
        return isinstance(event, dict) and isinstance(event.get("requestContext"), dict) and isinstance(event.get("body"), str)


class ExitsAtOnce(StreamProbe):
    name = "exits-at-once"

    def run(self):
        sys.exit(0)


def named(base):
    """Every class below `base` with a name of its own."""
    for variant in base.__subclasses__():
        if "name" in vars(variant):
            yield variant.name, variant
        yield from named(variant)


def variants():
    found = {}
    for name, stream_class in named(Stream):
        found[name] = type("Broken", (StreamProbe,), {"stream_class": stream_class})
    found.update(dict(named(StreamProbe)))  # a probe class wins over a stream
    return found


if __name__ == "__main__":
    variants()[os.environ["STANDIN_BREAK"]]().run()
