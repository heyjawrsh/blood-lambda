"""Section `stream-fake`: response streaming, checked on the raw socket.

Every check starts its own probe and its own server. Failure messages start
with the contract's rule, T1 to T5 for the transport and S1 to S6 for the
content. README.md repeats the rules.

Sources: runtimes-custom.html and runtimes-api.html under
https://docs.aws.amazon.com/lambda/latest/dg/, response-transfer-mode-lambda.html
under https://docs.aws.amazon.com/apigateway/latest/developerguide/, and AWS's
Node.js runtime interface client for the content type of an HTTP head.
"""

import base64
import json
import os
import re
import sys
import time

import section_fake
from common import CheckFailed, CheckWarned, clip, expect_equal, expect_error_body, parse_json
from events_checks import load_fixtures
from fakeapi import ERROR_TYPE_HEADER, INTERRUPTED, INVOCATION_ID_HEADER
from streamapi import CLOSE_LIMIT, ERROR_BODY, ERROR_TYPE, MODE_HEADER, StreamSession, arrival, names_in, trailer

SECTION = "stream-fake"
HEAD_TYPE = "application/vnd.awslambda.http-integration-response"
HEAD_KEYS = {"statusCode", "headers", "multiValueHeaders", "cookies"}
TRAILERS = {ERROR_TYPE.lower(), ERROR_BODY.lower()}
FAIL = {"type": "Custom.Broken", "message": 'it "broke" \\ caf\u00e9 \u65e5\u672c\nline two'}
COUNT = {"op": "count"}
MIB = 1 << 20
# Rule S3 is exact while both trailer lines together stay under this.
TRAILER_LIMIT = 3500

CHECKS = []


def check(function):
    CHECKS.append((function.__name__.replace("_", "-"), function))
    return function


# Events


def stream(*parts, **fields):
    return dict({"op": "stream", "parts": list(parts)}, **fields)


def binary(*parts, **fields):
    return stream(*(base64.b64encode(part).decode() for part in parts), b64=True, **fields)


def big(total, size, **fields):
    return dict({"op": "big", "bytes": total, "chunk": size}, **fields)


def dumps(event):
    return event if isinstance(event, (str, bytes)) else json.dumps(event, ensure_ascii=False)


def written(event):
    """The bytes the handler writes for an event, one entry per part."""
    if event["op"] == "big":
        return [alphabet(event["bytes"])]
    if event.get("b64"):
        return [base64.b64decode(part) for part in event["parts"]]
    return [part.encode("utf-8") for part in event["parts"]]


def alphabet(total):
    return (b"abcdefghijklmnopqrstuvwxyz" * (total // 26 + 1))[:total]


def name(event):
    return clip(dumps(event), 110)


# Judging a response


def split_head(body, what):
    """S2: one JSON object, exactly 8 null bytes, then the parts."""
    start = body.find(b"\0")
    if start < 0:
        raise CheckFailed("S2: %s: expected 8 null bytes after the JSON head, saw no null byte in %s" % (what, clip(repr(body))))
    head = parse_json(body[:start], "S2: %s: the head before the null bytes" % what)
    if not isinstance(head, dict):
        raise CheckFailed("S2: %s: expected the head to be a JSON object, saw %s" % (what, clip(repr(head))))
    nulls = len(body[start : start + 8]) - len(body[start : start + 8].lstrip(b"\0"))
    if nulls != 8:
        raise CheckFailed("S2: %s: expected 8 null bytes after the head, saw %d" % (what, nulls))
    return head, body[start + 8 :]


def check_head(head, http, what):
    extra = sorted(set(head) - HEAD_KEYS)
    if extra:
        raise CheckFailed("S2: %s: the head may not have the key %s" % (what, ", ".join(extra)))
    if type(head.get("statusCode")) is not int:
        raise CheckFailed("S2: %s: expected an integer statusCode, saw %s" % (what, clip(repr(head))))
    expect_equal(http["status"], head["statusCode"], "S2: %s: statusCode" % what)
    expect_equal(http.get("headers") or {}, head.get("headers") or {}, "S2: %s: headers" % what)
    expect_equal(http.get("cookies") or [], head.get("cookies") or [], "S2: %s: cookies" % what)
    if head.get("multiValueHeaders"):
        raise CheckFailed("S2: %s: multiValueHeaders was not asked for, saw %s" % (what, clip(repr(head))))


def same_bytes(wanted, seen, what):
    if wanted == seen:
        return
    limit = min(len(wanted), len(seen))
    at = next((i for i in range(limit) if wanted[i] != seen[i]), limit)
    raise CheckFailed(
        "%s: expected %d bytes, saw %d. They differ from byte %d: expected %r, saw %r"
        % (what, len(wanted), len(seen), at, wanted[at : at + 24], seen[at : at + 24])
    )


def check_body(event, request):
    """S1 and S2 for a request's body and content type."""
    what = name(event)
    kind = request.header("Content-Type")
    body = request.body
    http = event.get("http")
    rule = "S1"
    if http is not None:
        rule = "S2"
        if kind != HEAD_TYPE:
            raise CheckFailed("S2: %s: expected Content-Type %s, saw %s" % (what, HEAD_TYPE, kind))
        head, body = split_head(body, what)
        check_head(head, http, what)
    elif kind is not None and kind.lower() == HEAD_TYPE:
        raise CheckFailed("S2: %s: there is no HTTP head, but Content-Type is %s" % (what, kind))
    elif event.get("content_type") is not None and kind != event["content_type"]:
        raise CheckFailed("S1: %s: expected Content-Type %r, saw %r" % (what, event["content_type"], kind))
    same_bytes(b"".join(written(event)), body, "%s: %s: the body" % (rule, what))


def check_trailers(event, request, exact=True):
    """S3 for a response that ends in a failure."""
    what = name(event)
    error_type, message = event["fail"]["type"], event["fail"]["message"]
    seen = trailer(request, ERROR_TYPE)
    if re.match(r"^([!-~]([ -~]*[!-~])?)?\Z", error_type) and seen != error_type:
        raise CheckFailed(
            "S3: %s: expected the trailer %s: %s, saw %s"
            % (what, ERROR_TYPE, error_type, "no such trailer" if seen is None else repr(seen))
        )
    raw = trailer(request, ERROR_BODY)
    if raw is None:
        raise CheckFailed("S3: %s: expected the trailer %s, saw trailers %s" % (what, ERROR_BODY, request.trailers))
    try:
        content = base64.b64decode(raw, validate=True)
    except ValueError as problem:
        raise CheckFailed("S3: %s: %s is not standard base64 (%s): %s" % (what, ERROR_BODY, problem, clip(raw, 80)))
    body = parse_json(content, "S3: %s: decoded %s" % (what, ERROR_BODY))
    expect_error_body(body, error_type, "S3: %s: decoded %s" % (what, ERROR_BODY), message=message if exact else None)


def only_our_trailers(request, what):
    extra = [key for key, _ in request.trailers if key.lower() not in TRAILERS]
    if extra:
        raise CheckFailed("T3: %s: no other trailer may appear, saw %s" % (what, ", ".join(extra)))


def ask(session, event, **options):
    """Serves an event, checks the body, and that the probe asks again."""
    invocation, request = session.stream(dumps(event), timeout=options.pop("timeout", 30), **options)
    if event["op"] == "count":
        parse_json(request.body, "count")
    else:
        check_body(event, request)
        if event.get("fail"):
            check_trailers(event, request)
    session.settle(invocation)
    return request


def expect_count(session, wanted):
    request = ask(session, COUNT)
    expect_equal({"count": wanted}, parse_json(request.body, "count"), "count (S5: same process, every invocation)")


# One event of each shape, for the transport rules.
SHAPES = [
    stream("one", "two"), stream(), stream("text", content_type="text/plain; charset=utf-8"),
    stream("body", http={"status": 200, "headers": {"x-a": "b"}}), stream(http={"status": 204}),
    binary(b"\r\n0\r\n\r\n", b"", b"\0" * 9), big(100, 7), COUNT,
]
FAILING = [stream("one", "two", fail=FAIL), stream("body", http={"status": 200}, fail=FAIL)]


# Transport


@check
def t1_headers(probe):
    with StreamSession(probe) as session:
        for event in SHAPES + FAILING:
            _, request = session.stream(dumps(event))
            for header, wanted in ((MODE_HEADER, "streaming"), ("Transfer-Encoding", "chunked")):
                values = [value for key, value in request.headers if key.lower() == header.lower()]
                same = [value.lower() if header == "Transfer-Encoding" else value for value in values] == [wanted]
                if not same:
                    raise CheckFailed(
                        "T1: %s: expected the header %s: %s, saw %s" % (name(event), header, wanted, values or "no such header")
                    )
            if request.header("Content-Length") is not None:
                raise CheckFailed(
                    "T1: %s: expected no Content-Length, saw %s" % (name(event), request.header("Content-Length"))
                )


@check
def t2_framing(probe):
    """The server reads the framing strictly. Content that looks like framing,
    empty parts and empty bodies are where a writer goes wrong.
    """
    events = SHAPES + FAILING + [
        stream("0\r\n\r\n", "5\r\nhello\r\n", "0\r\n"), stream("a", "", "", "b", ""), stream("", "a"),
        binary(bytes(range(256)), b"\r", b"\n"), stream("x" * 70000), stream("0\r\n\r\n", fail=FAIL),
    ]
    with StreamSession(probe) as session:
        for event in events:
            invocation, request = session.stream(dumps(event))
            if (request.header("Transfer-Encoding") or "").lower() != "chunked":
                raise CheckFailed("T2: %s: the body is not chunked, headers %s" % (name(event), clip(repr(request.headers))))
            if event["op"] != "count":
                check_body(event, request)
            session.settle(invocation)
            session.alive()


@check
def t3_trailer_header(probe):
    with StreamSession(probe) as session:
        for event in FAILING:
            invocation, request = session.stream(dumps(event))
            only_our_trailers(request, name(event))
            if not request.trailers:
                raise CheckFailed("T3: %s: expected the two error trailers, saw none" % name(event))
            missing = sorted(TRAILERS - set(names_in(request, "Trailer")))
            if missing:
                raise CheckFailed(
                    "T3: %s: expected a Trailer header that names %s, saw %s"
                    % (name(event), " and ".join(missing), names_in(request, "Trailer") or "no such header")
                )
            session.settle(invocation)


@check
def t3_no_trailers_on_success(probe):
    with StreamSession(probe) as session:
        for event in SHAPES:
            invocation, request = session.stream(dumps(event))
            if request.trailers:
                raise CheckFailed("T3: %s: did not fail, but ends with trailers %s" % (name(event), request.trailers))
            session.settle(invocation)


@check
def t4_connection(probe):
    with StreamSession(probe) as session:
        for event in SHAPES + FAILING:
            invocation, request = session.stream(dumps(event))
            following = session.settle(invocation)
            if following.connection == request.connection:
                raise CheckFailed(
                    "T4: %s: the next invocation was requested on connection %d, which carried the response"
                    % (name(event), request.connection)
                )
            session.wait_until(
                lambda: request.server_closed or request.closed_at, CLOSE_LIMIT,
                "T4: %s: the probe to close the connection after the reply" % name(event),
            )


@check
def t4_reply_before_next(probe):
    """The server waits a little before each reply. A probe that has read the
    reply cannot have asked for the next invocation before it was sent.
    """
    with StreamSession(probe) as session:
        for event in SHAPES + FAILING:
            invocation, request = session.stream(dumps(event))
            following = session.settle(invocation)
            session.wait_until(lambda: request.replied_at or request.closed_at, 5, "the end of the exchange")
            if request.reply_from is None or following.received_at < request.reply_from:
                raise CheckFailed(
                    "T4: %s: the probe asked for the next invocation before the runtime API replied to its response. "
                    "AWS's emulator may refuse that request" % name(event)
                )
            if request.early_close:
                raise CheckFailed(
                    "T4: %s: the probe closed the connection before the runtime API replied, so it cannot have read "
                    "the reply" % name(event)
                )


# Pacing. README.md, "Timing", explains the numbers.


def retry(attempt):
    """An honest probe on a busy machine may be late once. A probe that
    buffers is wrong every time.
    """
    for number in range(3):
        try:
            return attempt()
        except CheckFailed as failure:
            if number == 2 or INTERRUPTED.is_set():
                raise CheckFailed("%s (in each of %d attempts)" % (failure, number + 1))


def judge_pace(what, gap, served, ended, spans):
    """`spans` holds (first byte, last byte) arrival times, one per part."""
    seen = ", ".join("%.0f" % ((first - served) * 1000) for first, _ in spans)
    context = "%s: parts arrived %s ms after the invocation was served, with a gap of %d ms" % (what, seen, gap)
    pauses = len(spans) - 1
    for number in range(pauses):
        waited = (spans[number + 1][0] - spans[number][1]) * 1000
        if waited < gap * 0.5:
            raise CheckFailed(
                "T5, S6: part %d arrived %.0f ms before part %d, expected at least %d. The probe holds data back. %s"
                % (number + 1, waited, number + 2, gap * 0.5, context)
            )
        if waited > gap + 2000:
            raise CheckFailed("S6: %.0f ms passed between parts %d and %d. %s" % (waited, number + 1, number + 2, context))
    if (spans[0][1] - served) * 1000 >= pauses * gap * 0.5:
        raise CheckFailed(
            "T5, S6: the first part took %.0f ms, expected less than %d. The handler seems to finish first. %s"
            % ((spans[0][1] - served) * 1000, pauses * gap * 0.5, context)
        )
    if (ended - served) * 1000 >= pauses * gap * 1.8:
        raise CheckFailed(
            "S6: the response took %.0f ms, expected about %d. %s" % ((ended - served) * 1000, pauses * gap, context)
        )


def paced(probe, event):
    def attempt():
        with StreamSession(probe) as session:
            invocation, request = session.stream(dumps(event), timeout=60)
            check_body(event, request)
            parts = written(event)
            end = len(request.body) - sum(len(part) for part in parts)
            spans = []
            for index, part in enumerate(parts):
                # With an HTTP head, the first part starts with the head.
                start = 0 if index == 0 else end
                end += len(part)
                spans.append((arrival(request, start + 1), arrival(request, end)))
            judge_pace(name(event), event["gap_ms"], invocation.served_at, request.ended_at, spans)
            if event.get("fail"):
                check_trailers(event, request)

    retry(attempt)


@check
def t5_s6_small_parts(probe):
    paced(probe, stream("a", "b", "c", "d", gap_ms=500))


@check
def t5_s6_64_kib_parts(probe):
    paced(probe, stream(*("%d" % n * 65536 for n in range(4)), gap_ms=500))


@check
def t5_s6_1_mib_parts(probe):
    # A longer gap, because the probe must first read a 3 MiB payload.
    paced(probe, stream(*("%d" % n * MIB for n in range(3)), gap_ms=1500))


@check
def t5_s6_mixed_parts(probe):
    paced(probe, binary(b"\0", b"\r\n" * 3000, b"\xff", b"end", gap_ms=500))


@check
def t5_s6_with_head(probe):
    paced(probe, stream("a", "b", "c", "d", gap_ms=500, http={"status": 200, "headers": {"content-type": "text/plain"}}))


@check
def t5_s6_before_failure(probe):
    paced(probe, stream("a", "b", "c", "d", gap_ms=500, fail=FAIL))


@check
def t5_big_with_gap(probe):
    """The gap comes once, after the write that reaches gap_at bytes."""
    gap = 800
    for total, size, at in ((1000, 1, 500), (300000, 1000, 100), (8 * MIB, 65536, 4 * MIB), (3 * MIB, MIB, MIB)):
        event = big(total, size, gap_ms=gap, gap_at=at)
        edge = min(total, -(-at // size) * size)

        def attempt():
            with StreamSession(probe) as session:
                invocation, request = session.stream(dumps(event), timeout=60)
                check_body(event, request)
                before, after = arrival(request, edge), arrival(request, edge + 1)
                waited = (after - before) * 1000
                if waited < gap * 0.5:
                    raise CheckFailed(
                        "T5: %s: the first %d bytes arrived only %.0f ms before the rest, expected at least %d. "
                        "The probe holds data back" % (name(event), edge, waited, gap * 0.5)
                    )
                took = (before - invocation.served_at) * 1000
                if took >= gap * 0.9:
                    raise CheckFailed(
                        "T5: %s: the bytes before the gap took %.0f ms to arrive, expected less than %d"
                        % (name(event), took, gap * 0.9)
                    )

        retry(attempt)


@check
def t5_last_bytes_before_finish(probe):
    """With gap_at at the end, the handler still sleeps after its last write.
    Those bytes must not wait for the handler to finish.
    """
    gap = 800
    for total, size in ((3, 1), (50000, 50000), (200000, 4096)):
        event = big(total, size, gap_ms=gap, gap_at=total)

        def attempt():
            with StreamSession(probe) as session:
                _, request = session.stream(dumps(event), timeout=60)
                check_body(event, request)
                waited = (request.ended_at - arrival(request, total)) * 1000
                if waited < gap * 0.5:
                    raise CheckFailed(
                        "T5: %s: the last bytes arrived %.0f ms before the end of the response, expected at least %d. "
                        "They waited for the handler to finish" % (name(event), waited, gap * 0.5)
                    )

        retry(attempt)


# Content


def all_of(probe, *events):
    with StreamSession(probe) as session:
        for event in events:
            ask(session, event)
        session.alive()


@check
def s1_text(probe):
    all_of(
        probe, stream("Hello, ", "world", "!"), stream("caf\u00e9 ", "\u65e5\u672c\u8a9e", "\U0001f680"),
        stream('{"a": "\\n"}\n', "\t\"quoted\"\r\n"), stream("one"), stream(*("%d," % n for n in range(500))),
    )


@check
def s1_binary(probe):
    all_of(
        probe, binary(bytes(range(256)), bytes(reversed(range(256)))), binary(b"\xff\xfe\x80", b"\xc3", b"\xa9"),
        binary(b"\r\n", b"0\r\n\r\n", b"ff\r\n", b"\r\n\r\n"), binary(b"\0" * 8, b"after"), binary(b"{}" + b"\0" * 20, b"\0"),
    )


@check
def s1_empty_parts(probe):
    all_of(probe, stream("a", "", "b"), stream("", "", "a"), stream("a", "", ""), stream("", ""), stream(""))


@check
def s1_no_parts(probe):
    all_of(probe, stream(), stream(content_type="text/plain"))


@check
def s1_large_part(probe):
    all_of(probe, stream("0123456789abcdef" * 65536 * 2), binary(os.urandom(300000), os.urandom(5)))


@check
def s1_content_type(probe):
    all_of(
        probe, stream("a", content_type="text/plain"), stream("a", content_type='text/html; charset="utf-8"; x=1'),
        stream("a", content_type="X-Custom/Thing+json"), stream("data: 1\n\n", content_type="text/event-stream"),
    )


@check
def s2_head(probe):
    headers = {"content-type": "text/html", "x-quote": 'a "b" \\ c', "X-Mixed-Case": "", "x-many": "v" * 2000}
    all_of(
        probe, stream("one", "two", http={"status": 200, "headers": headers, "cookies": ["a=1; Path=/", "b=2"]}),
        stream("x", http={"status": 404}), stream("x", http={"status": 500, "headers": {}, "cookies": []}),
        stream("x", http={"status": 201, "cookies": ["only=1"]}), stream("x", http={"status": 302, "headers": {"location": "/"}}),
    )


@check
def s2_delimiter(probe):
    """Exactly 8 null bytes, also when the parts hold null bytes themselves."""
    http = {"status": 200, "headers": {"a": "b"}}
    all_of(
        probe, binary(b"plain", http=http), binary(b"\0", b"\0" * 3, b"x", http=http), binary(b"\0" * 8, b"\0" * 16, http=http),
        binary(b"x" + b"\0" * 8 + b"{}", http=http), binary(b"", b"late", http=http),
    )


@check
def s2a_head_without_parts(probe):
    all_of(probe, stream(http={"status": 204}), stream(http={"status": 301, "headers": {"location": "/x"}, "cookies": ["a=1"]}))


@check
def s2_no_head_type_without_http(probe):
    all_of(probe, stream("a"), stream("a", content_type="application/json"), big(10, 3), stream())


@check
def s3_trailers(probe):
    all_of(
        probe, stream("partial", fail=FAIL), stream("a", "", "b", "", fail=FAIL), binary(b"\0\r\n0\r\n\r\n", fail=FAIL),
        stream("x", fail={"type": "Function.Plain", "message": ""}), stream("x", content_type="text/plain", fail=FAIL),
        stream("x", fail={"type": "With Space: and colon", "message": "m"}), stream("x", fail={"type": "", "message": "no type"}),
    )


@check
def s3_trailers_after_head(probe):
    all_of(
        probe, stream("partial", http={"status": 200, "headers": {"a": "b"}}, fail=FAIL),
        stream("", "late", http={"status": 200}, fail=FAIL),
    )


@check
def s3_types_no_header_can_carry(probe):
    """The type trailer is free, but the framing and the body are not."""
    with StreamSession(probe) as session:
        for error_type in ("a\r\nInjected: yes", "a\r\n\r\nPOST / HTTP/1.1", "caf\u00e9", " lead", "trail ", "nul\0", "\u65e5\u672c", "tab\t"):
            event = stream("x", fail={"type": error_type, "message": "m"})
            _, request = session.stream(dumps(event))
            only_our_trailers(request, name(event))
            check_body(event, request)
            check_trailers(event, request)
            expect_after(session, "a type of %r" % error_type)


@check
def s3_message_sizes(probe):
    """Exact while both trailer lines are under 3,500 bytes, then shortened."""

    def size_of(message):
        # The largest usual form of the body, with an empty stackTrace.
        body = json.dumps({"errorType": "Long.Message", "errorMessage": message, "stackTrace": []})
        return len(ERROR_TYPE + ": Long.Message\r\n") + len(ERROR_BODY + ": \r\n") + 4 * -(-len(body) // 3)

    longest = 2700
    while size_of("m" * longest) >= TRAILER_LIMIT:
        longest -= 1
    with StreamSession(probe) as session:
        for length in (1, 500, longest):
            ask(session, stream("x", fail={"type": "Long.Message", "message": "m" * length}))
        for message in ("m" * 5000, "\u65e5" * 4000, '"\\\n' * 20000):
            event = stream("x", fail={"type": "Long.Message", "message": message})
            _, request = session.stream(dumps(event))
            only_our_trailers(request, name(event))
            check_trailers(event, request, exact=False)
            expect_after(session, "a message of %d characters" % len(message))


@check
def s3_nothing_at_error_endpoint(probe):
    with StreamSession(probe) as session:
        for event in FAILING:
            invocation, request = session.stream(dumps(event))
            session.settle(invocation)
            reports = session.reports(invocation)
            if any(report.target.endswith("/error") for report in reports) or len(reports) != 1:
                raise CheckFailed("S3: %s: expected one report, saw %s" % (name(event), ", ".join(map(str, reports))))


def expect_plain_error(session, event):
    invocation, request = session.invoke(dumps(event))
    if not request.target.endswith("/error"):
        raise CheckFailed(
            "S4: %s: nothing was written, so expected a call to the error endpoint, saw %s with body %s and trailers %s"
            % (name(event), request, clip(repr(request.body)), getattr(request, "trailers", []))
        )
    check_plain_error(session, event, invocation, request)


def check_plain_error(session, event, invocation, request):
    fail = event["fail"]
    body = session.expect("error", invocation, request)
    expect_error_body(body, fail["type"], "S4: %s" % name(event), message=fail["message"])
    if request.header(ERROR_TYPE_HEADER) != fail["type"]:
        raise CheckFailed(
            "S4: %s: expected the header %s: %s, saw %s"
            % (name(event), ERROR_TYPE_HEADER, fail["type"], request.header(ERROR_TYPE_HEADER))
        )
    session.settle(invocation)


@check
def s4_error_endpoint(probe):
    with StreamSession(probe) as session:
        for event in (stream(fail=FAIL), stream(content_type="text/plain", fail=FAIL), stream(gap_ms=10, fail=FAIL)):
            expect_plain_error(session, event)
        ask(session, stream("still here"))


@check
def s4_either_way(probe):
    """With a head only, or with empty parts only, both answers are fine."""
    events = [
        stream(http={"status": 200, "headers": {"a": "b"}}, fail=FAIL), stream("", fail=FAIL), stream("", "", "", fail=FAIL),
        stream("", http={"status": 200}, fail=FAIL),
    ]
    with StreamSession(probe) as session:
        for event in events:
            invocation, request = session.invoke(dumps(event))
            if request.target.endswith("/error"):
                check_plain_error(session, event, invocation, request)
                continue
            session.expect_path(invocation, request)
            if event.get("http") and not request.body:
                raise CheckFailed("S4: %s: expected the head in the streamed response, saw an empty body" % name(event))
            check_body(event, request)
            only_our_trailers(request, name(event))
            check_trailers(event, request)
            session.settle(invocation)


@check
def s5_keeps_serving(probe):
    with StreamSession(probe) as session:
        for number, event in enumerate(SHAPES + FAILING):
            ask(session, event)
            expect_count(session, 2 * number + 2)
        session.alive()


@check
def t4_s5_sequence(probe):
    """A stream, count, a failing stream, count: new connections, one process."""
    with StreamSession(probe) as session:
        used = set()
        for event in (stream("a", "b"), COUNT, stream("a", fail=FAIL), COUNT, stream(fail=FAIL), COUNT):
            invocation, request = session.invoke(dumps(event))
            if request.target.endswith("/response"):
                if request.connection in used:
                    raise CheckFailed("T4: %s came on connection %d, which carried an earlier response" % (name(event), request.connection))
                used.add(request.connection)
            if event is COUNT:
                wanted = {"count": len([r for r in session.api.requests if r.method == "POST"])}
                expect_equal(wanted, parse_json(request.body, "count"), "S5: count after %d invocations" % wanted["count"])
            following = session.settle(invocation)
            if following.connection in used:
                raise CheckFailed("T4: a `next` request came on connection %d, which carried a response" % following.connection)
        session.alive()


# big


def bigs(probe, *sizes):
    with StreamSession(probe) as session:
        for total, size in sizes:
            event = big(total, size)
            _, request = session.stream(dumps(event), timeout=120)
            check_body(event, request)
        ask(session, stream("afterwards"))


@check
def big_small_sizes(probe):
    bigs(probe, (0, 1), (1, 1), (1, MIB), (25, 26), (26, 26), (27, 26), (1000, 7), (65536, 65536), (65537, 4096))


@check
def big_one_byte_writes(probe):
    bigs(probe, (100000, 1))


@check
def big_20_million(probe):
    bigs(probe, (20000000, 65536), (20000000, MIB), (20000000, 200))


@check
def big_memory(probe):
    """AWS: a streamed response need not fit in memory. Only ever a warning."""

    def peak(event):
        with StreamSession(probe) as session:
            _, request = session.stream(dumps(event), timeout=120)
            check_body(event, request)
            session.alive()
            session.process.kill()
            _, _, usage = os.wait4(session.process.pid, 0)
            session.process.returncode = -9  # reaped here, for its peak memory
        return usage.ru_maxrss / (MIB if sys.platform == "darwin" else 1024)

    small, large = peak(big(1000, 65536)), peak(big(20000000, 65536))
    if large - small > 10:
        raise CheckWarned(
            "peak memory grew by %.0f MiB for a 20 MB response (%.0f to %.0f MiB)" % (large - small, small, large)
        )


# count and errors


@check
def count(probe):
    with StreamSession(probe) as session:
        for number in (1, 2):
            expect_count(session, number)
        for payload in ("not json", '{"op":"nope"}', dumps(stream(fail=FAIL))):
            invocation, _ = session.invoke(payload)
            session.settle(invocation)
        expect_count(session, 6)


@check
def invalid_event(probe):
    with StreamSession(probe) as session:
        for payload in ("not json", "", "[]", '"stream"', "{}", '{"op":5}', '{"op":"stream","parts":["a"]'):
            invocation, request = session.invoke(payload)
            rejected(session, invocation, request, "InvalidEvent", payload)
        ask(session, stream("still here"))


@check
def unknown_op(probe):
    with StreamSession(probe) as session:
        for op in ("nope", "Stream", "echo"):
            invocation, request = session.invoke(dumps({"op": op, "parts": ["a"]}))
            body = rejected(session, invocation, request, "UnknownOp", op)
            if op not in body["errorMessage"]:
                raise CheckFailed("op %r: expected errorMessage to name the op, saw %s" % (op, clip(repr(body))))
        ask(session, stream("still here"))


def url_event(body, **changes):
    """AWS's sample of a function URL request, with this body."""
    event = next(iter(load_fixtures("function_url").values()))
    text = dumps(body)
    return dict(event, body=text, isBase64Encoded=False, **changes)


def in_base64(event):
    return dict(event, body=base64.b64encode(event["body"].encode("utf-8")).decode("ascii"), isBase64Encoded=True)


# Through a function URL the input is the event's body. Anything less than an
# object without op, with a requestContext object and a string body, is not that.
URL_BODIES = [
    stream("one", "caf\u00e9"), stream("a", http={"status": 201, "headers": {"x-a": "b"}, "cookies": ["a=1"]}), big(1000, 7),
]
NOT_URL_EVENTS = [
    url_event("not json"), url_event({"no": "op"}), url_event(stream("a"), requestContext=None),
    url_event(stream("a"), requestContext="text"), dict(url_event("x"), body=stream("a")),
]


@check
def url_event_body(probe):
    with StreamSession(probe) as session:
        for inner in URL_BODIES:
            for event in (url_event(inner), in_base64(url_event(inner))):
                invocation, request = session.stream(dumps(event))
                check_body(inner, request)
                session.settle(invocation)
        for event in NOT_URL_EVENTS:
            invocation, request = session.invoke(dumps(event))
            rejected(session, invocation, request, "InvalidEvent", dumps(event))
        invocation, request = session.invoke(dumps(url_event({"op": "nope"})))
        rejected(session, invocation, request, "UnknownOp", "op nope in a URL event")
        # An op of its own comes first, whatever else is in the event.
        both = url_event(stream("from the body"), **stream("from the event"))
        invocation, request = session.stream(dumps(both))
        check_body(stream("from the event"), request)
        session.settle(invocation)


def rejected(session, invocation, request, error_type, payload):
    body = session.expect("error", invocation, request)
    expect_error_body(body, error_type, "payload %s" % clip(payload, 80))
    if request.header(ERROR_TYPE_HEADER) != error_type:
        raise CheckFailed(
            "payload %s: expected the header %s: %s, saw %s"
            % (clip(payload, 80), ERROR_TYPE_HEADER, error_type, request.header(ERROR_TYPE_HEADER))
        )
    session.settle(invocation)
    return body


UNDEFINED = [
    {"op": "stream"}, dict(stream(), parts=None), dict(stream(), parts="text"), dict(stream(), parts=["a", 1]),
    dict(stream("%%%"), b64=True), dict(stream("YQ"), b64=True), dict(stream("YQ==", "%%%"), b64=True), stream("a", b64="yes"),
    stream("a", "b", gap_ms=-5), stream("a", "b", gap_ms="5"), stream("a", "b", gap_ms=1.5),
    stream("a", content_type=5), stream("a", content_type=""), stream("a", content_type="text/plain\r\nX-Injected: 1"),
    stream("a", content_type="caf\u00e9"), stream("a", content_type=HEAD_TYPE),
    stream("a", content_type="text/plain", http={"status": 200}),
    stream("a", http="x"), stream("a", http={}), stream("a", http={"status": "200"}), stream("a", http={"status": 200, "headers": []}),
    stream("a", http={"status": 200, "headers": {"a": 1}}), stream("a", http={"status": 200, "headers": {"a": "x\r\ny\0"}}),
    stream("a", http={"status": 200, "cookies": "a=1"}), stream("a", http={"status": 200, "headers": {"a": "x" * 20000}}),
    stream("a", fail="x"), stream("a", fail={"type": 5}), stream("a", fail={}),
    # The type alone makes the two trailer lines longer than 3,500 bytes.
    stream("a", fail={"type": "T" * 2000, "message": "m"}), stream("a", fail={"type": "T" * 9000, "message": ""}),
    {"op": "big"}, big("10", 5), big(10, 0), big(10, -1), big(-1, 5), big(10, 5, gap_ms=5), big(10, 5, gap_at=5),
]


def expect_after(session, what):
    """After an odd event: exactly one report, and the next event is served."""
    try:
        last = next(r for r in reversed(session.api.requests) if r.method == "POST")
        ask(session, stream("afterwards"))
        session.alive()
        request_id = last.target.split("/")[-2]
        reports = [r for r in session.api.requests if r.method == "POST" and r.target.split("/")[-2] == request_id]
        if len(reports) != 1:
            raise CheckFailed("expected one report for the invocation, saw %s" % ", ".join(map(str, reports)))
    except CheckFailed as failure:
        raise CheckFailed("after %s: %s" % (what, failure))


@check
def undefined_inputs(probe):
    """Any answer is fine, with one report, T2, and the process still there."""
    with StreamSession(probe) as session:
        for event in UNDEFINED:
            try:
                invocation, request = session.invoke(dumps(event))
                session.expect_path(invocation, request, ("response", "error"))
            except CheckFailed as failure:
                raise CheckFailed("undefined input %s: %s" % (name(event), failure))
            expect_after(session, "undefined input %s" % name(event))


# As in phase 1


@check
def init_failure(probe):
    with StreamSession(probe, env={"PROBE_INIT_FAIL": "1"}) as session:
        section_fake.expect_init_error(session)
        section_fake.expect_init_exit(session, "PROBE_INIT_FAIL=1")
        if session.next_count():
            raise CheckFailed("expected no request for an invocation, saw one" + session.explain())


@check
def invocation_id_echoed(probe):
    # runtimes-api.html: optional, but a wrong value is rejected.
    with StreamSession(probe) as session:
        invocation, request = session.stream(dumps(stream("a")))
        seen = request.header(INVOCATION_ID_HEADER)
        if seen is None:
            raise CheckWarned("AWS asks runtimes to send %s back; a streamed response lacks it" % INVOCATION_ID_HEADER)
        if seen != invocation.invocation_id:
            raise CheckFailed("expected %s to be %s or absent, saw %s" % (INVOCATION_ID_HEADER, invocation.invocation_id, seen))
