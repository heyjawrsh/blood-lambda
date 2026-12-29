"""Section `fake`: the macOS probe against a fake runtime API.

Every check starts its own probe process and its own server, so one failure
does not spill into the next check. Checks run side by side.

Comments name the source of each hard assertion: a row of the contract, or one
of these pages under https://docs.aws.amazon.com/lambda/latest/dg/
  runtimes-api.html              Using the Lambda runtime API
  runtimes-custom.html           Building a custom runtime
  configuration-envvars.html     Defined runtime environment variables
  gettingstarted-limits.html     Lambda quotas
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor

from common import (
    CheckFailed,
    CheckWarned,
    check_artifact,
    clip,
    expect_equal,
    expect_error_body,
    expect_size_result,
    is_number,
    parse_json,
    run_check,
)
from fakeapi import (
    ERROR_TYPE_HEADER,
    INIT_ERROR,
    INTERRUPTED,
    INVOCATION_ID_HEADER,
    NEXT,
    Session,
    describe_exit,
)

SECTION = "fake"
COUNT = '{"op":"count"}'
FAIL = '{"op":"fail","type":"CustomError","message":"planned failure"}'
CHECKS = []


def check(function):
    CHECKS.append((function.__name__.replace("_", "-"), function))
    return function


def echo(session, raw_value, **options):
    """Echoes a value written as raw JSON text and compares parsed values."""
    expected = parse_json(raw_value.encode("utf-8"), "the check's own input")
    result = session.success('{"op":"echo","value":%s}' % raw_value, **options)
    # Contract, echo row: the response body is {"value":V}, V equal to the input.
    expect_equal({"value": expected}, result, "echo of %s" % clip(raw_value, 120))


# The artifact


@check
def artifact_format(probe):
    if probe.artifact:
        check_artifact(probe.artifact, "macos")


# Request lines and order


@check
def next_request(probe):
    with Session(probe) as session:
        session.wait_until(lambda: session.api.requests, 10, "a first request")
        request = session.api.requests[0]
        # runtimes-api.html, "Next invocation": GET, no body, this exact path.
        if (request.method, request.target) != ("GET", NEXT):
            raise CheckFailed("expected the first request to be GET %s, saw %s" % (NEXT, request))
        # Contract: "speaks plain HTTP/1.1". HTTP/1.1 requires Host (RFC 9112,
        # section 3.2), and the emulator answers 400 without it.
        if request.version != "HTTP/1.1":
            raise CheckFailed("expected version HTTP/1.1 on the request line, saw %s" % request)
        if request.header("Host") is None:
            raise CheckFailed("expected a Host header on %s, saw none" % request)


@check
def response_path(probe):
    with Session(probe) as session:
        for _ in range(3):
            session.success(COUNT)


@check
def error_path(probe):
    with Session(probe) as session:
        for _ in range(3):
            session.error(FAIL)


def one_report_then_next(probe, payload, kind):
    """runtimes-custom.html, "Processing tasks": next, report, next, in a loop."""
    with Session(probe) as session:
        for served in range(1, 4):
            invocation, request = session.invoke(payload)
            session.expect(kind, invocation, request)
            session.wait_for_next(served + 1, "again after its %s" % kind)
        methods = [request.method for request in session.api.requests]
        if methods != ["GET", "POST"] * 3 + ["GET"]:
            raise CheckFailed(
                "expected one report per invocation and one GET after it, saw %s"
                % ", ".join(str(request) for request in session.api.requests)
            )


@check
def next_after_response(probe):
    one_report_then_next(probe, COUNT, "response")


@check
def next_after_error(probe):
    one_report_then_next(probe, FAIL, "error")


@check
def next_held_open(probe):
    # runtimes-api.html, "Next invocation": "Do not set a timeout on the GET
    # request as the response may be delayed." 32 seconds is longer than the
    # usual 5, 10 and 30 second client defaults.
    hold = 32
    with Session(probe) as session:
        session.wait_for_next(1, "at startup")
        end = time.monotonic() + hold
        while time.monotonic() < end:
            with session.api.changed:
                session.api.changed.wait(min(0.5, max(0, end - time.monotonic())))
                sent = len(session.api.requests)
                abandoned = session.api.abandoned
            if INTERRUPTED.is_set():
                raise CheckFailed("interrupted")
            held = hold - (end - time.monotonic())
            if session.process.poll() is not None:
                raise CheckFailed(
                    "expected the probe to wait %d seconds for an invocation, it %s after %.1f"
                    % (hold, describe_exit(session.process.poll()), held) + session.explain()
                )
            if abandoned or sent != 1:
                raise CheckFailed(
                    "expected one GET next held open for %d seconds, saw %d requests and %d "
                    "abandoned after %.1f seconds" % (hold, sent, abandoned, held)
                )
        # Contract, count row: the wait is not an invocation.
        expect_equal({"count": 1}, session.success(COUNT), "count after the wait")


# echo


@check
def echo_values(probe):
    with Session(probe) as session:
        for raw in (
            '"plain"',
            '""',
            "true",
            "false",
            "null",
            "[]",
            "{}",
            '[1,"two",true,false,null,[],{},[[["deep"]]]]',
            '{"a":{"b":{"c":[{"d":null},{"e":[1,2,{"f":"g"}]}]}},"":"empty key","op":"count"}',
            "[" * 20 + "]" * 20,
        ):
            echo(session, raw)


@check
def echo_text_non_ascii(probe):
    with Session(probe) as session:
        for raw in (
            '"caf\u00e9 \u00fcber \u65e5\u672c\u8a9e \u0440\u0443\u0441\u0441\u043a\u0438\u0439"',
            '"\U0001f680 outside the basic plane \U00010348"',
            '{"cl\u00e9":"valeur \u20ac"}',
        ):
            echo(session, raw)


@check
def echo_text_escapes(probe):
    with Session(probe) as session:
        for raw in (
            r'"quote \" backslash \\ slash \/ done"',
            r'"newline \n return \r tab \t backspace \b formfeed \f"',
            r'"\u00e9 \u65e5 \ud83d\ude80 \u001f"',
            r'"looks escaped: \\n \\u0041 \\\\"',
            r'{"key \"with\" \\ and \n":"v"}',
        ):
            echo(session, raw)


@check
def echo_text_nul(probe):
    # \u0000 is a legal JSON escape, so the contract's "strings with escapes"
    # covers it.
    with Session(probe) as session:
        echo(session, r'"before\u0000after"')


@check
def echo_numbers(probe):
    with Session(probe) as session:
        for raw in (
            "[0,1,-1,42,-273]",
            "[2147483647,2147483648,-2147483649,4294967296]",
            "[9007199254740991,-9007199254740991]",
            "[0.5,-2.25,0.1,3.141592653589793,-0.000001]",
            "[1e3,1E+3,25e-1,1e-7,1e300,-1.7976931348623157e308]",
        ):
            echo(session, raw)


@check
def echo_int64(probe):
    # Contract, echo row: integers from -2^63 to 2^63-1 come back exactly. These
    # do not fit a 64-bit float, so a parser that stores numbers as floats
    # alters them.
    with Session(probe) as session:
        echo(session, "[9007199254740993,9223372036854775807,-9223372036854775808]")


@check
def echo_beyond_int64(probe):
    # The contract asks for exact integers only up to 64 bits. A larger one
    # should come back as the same double, and a difference only warns.
    wanted = [18446744073709551616, 123456789012345678901234567890]
    with Session(probe) as session:
        try:
            result = session.success(json.dumps({"op": "echo", "value": wanted}))
        except CheckFailed as failure:
            raise CheckWarned("integers beyond 64 bits are not echoed: %s" % failure)
        seen = result.get("value") if isinstance(result, dict) else None
        if (
            not isinstance(seen, list)
            or not all(is_number(item) for item in seen)
            or [float(item) for item in seen] != [float(item) for item in wanted]
        ):
            raise CheckWarned(
                "integers beyond 64 bits come back changed: sent %s, saw %s" % (wanted, clip(repr(result)))
            )


@check
def echo_payload_layout(probe):
    # The same JSON value may be written many ways: other keys, other order,
    # white space, an escaped letter in the op.
    with Session(probe) as session:
        payload = '\n{ "extra" : [ {"op":"fail"} ] ,\r\n\t"value" : 7 , "op" : "\\u0065cho" }\n'
        expect_equal({"value": 7}, session.success(payload), "echo with an unusual layout")


@check
def echo_large_payload(probe):
    # gettingstarted-limits.html: a synchronous request payload may be 6 MB.
    # This sends 1 MB.
    text = ("0123456789abcdef" * 65536)[:1000000]
    with Session(probe) as session:
        result = session.success(json.dumps({"op": "echo", "value": text}), timeout=60)
        if result != {"value": text}:
            seen = result.get("value") if isinstance(result, dict) else None
            raise CheckFailed(
                "echo of a 1,000,000 character string: expected the same string, saw %s"
                % ("%d characters" % len(seen) if isinstance(seen, str) else clip(repr(result)))
            )


# context


def context(session, **options):
    invocation, request = session.invoke('{"op":"context"}', **options)
    body = session.expect("response", invocation, request)
    if not isinstance(body, dict):
        raise CheckFailed("context: expected a JSON object, saw %s" % clip(repr(body)))
    return invocation, request, body


def expect_field(body, name, expected):
    if name not in body:
        raise CheckFailed("context: expected the field %s, saw %s" % (name, clip(repr(body))))
    expect_equal(expected, body[name], "context field %s" % name)


@check
def context_fields(probe):
    # Contract, context row. Header names: runtimes-api.html, "Next invocation".
    # Variables: configuration-envvars.html.
    with Session(probe) as session:
        for number in range(2):  # values must follow each invocation
            trace = "Root=1-5bef4de7-ad49b0e87f6ef6c87fc2e70%d;Sampled=0" % number
            invocation, _, body = context(session, trace_id=trace)
            expect_field(body, "request_id", invocation.request_id)
            expect_field(body, "function_arn", invocation.arn)
            expect_field(body, "deadline_ms", invocation.deadline_ms)
            expect_field(body, "trace_id", trace)
            expect_field(body, "function_name", "probe-function")
            expect_field(body, "memory_mb", 512)


@check
def context_remaining_ms(probe):
    with Session(probe) as session:
        for timeout_ms in (30000, 3000, 900000):
            invocation, request, body = context(session, timeout_ms=timeout_ms)
            remaining = body.get("remaining_ms")
            if not is_number(remaining):
                raise CheckFailed(
                    "context: expected a number in remaining_ms, saw %s" % clip(repr(body))
                )
            # Contract: greater than 0, and no more than the deadline minus the
            # time the invocation was served. The handler ran before its report
            # arrived, which gives the lower bound. 2 ms allows for rounding.
            most = invocation.deadline_ms - invocation.served_at * 1000 + 2
            least = invocation.deadline_ms - request.received_at * 1000 - 2
            if remaining <= 0 or not least <= remaining <= most:
                raise CheckFailed(
                    "context: expected remaining_ms from %d to %d and above 0 for a deadline "
                    "%d ms away, saw %s" % (max(least, 0), most, timeout_ms, remaining)
                )


@check
def context_no_trace_id(probe):
    # Contract: trace_id is "" when the header is absent. An earlier value must
    # not leak into a later invocation.
    with Session(probe) as session:
        for trace in (None, "Root=1-00000000-000000000000000000000001", None):
            _, _, body = context(session, trace_id=trace)
            expect_field(body, "trace_id", trace or "")


@check
def context_no_function_env(probe):
    # Contract: "" and 0 when the variables are not set.
    missing = ("AWS_LAMBDA_FUNCTION_NAME", "AWS_LAMBDA_FUNCTION_MEMORY_SIZE")
    with Session(probe, without=missing) as session:
        _, _, body = context(session)
        expect_field(body, "function_name", "")
        expect_field(body, "memory_mb", 0)


# count, sleep, size


@check
def count_successes(probe):
    with Session(probe) as session:
        for number in (1, 2, 3):
            expect_equal({"count": number}, session.success(COUNT), "count")


@check
def count_mixed_outcomes(probe):
    # Contract: every invocation received counts, whatever its op or outcome.
    with Session(probe) as session:
        session.success('{"op":"echo","value":1}')
        session.error(FAIL)
        session.error("not json")
        session.error('{"op":"nope"}')
        expect_equal(
            {"count": 5}, session.success(COUNT), "count after 1 success and 3 errors"
        )
        session.error("[]")
        expect_equal({"count": 7}, session.success(COUNT), "count after 2 successes and 4 errors")


@check
def sleep(probe):
    with Session(probe) as session:
        for wanted in (300, 1200):
            invocation, request = session.invoke('{"op":"sleep","ms":%d}' % wanted)
            body = session.expect("response", invocation, request)
            expect_equal({"slept": wanted}, body, "sleep")
            took = (request.received_at - invocation.served_at) * 1000
            # Contract: "about N milliseconds". 10 percent under, or 2 seconds
            # over on a busy machine, still counts as about.
            if not wanted * 0.9 <= took <= wanted + 2000:
                raise CheckFailed(
                    "sleep: expected the report after about %d ms, it took %d ms" % (wanted, took)
                )


def size(probe, count):
    with Session(probe) as session:
        result = session.success('{"op":"size","bytes":%d}' % count, timeout=60)
        expect_size_result(result, count)


@check
def size_0(probe):
    size(probe, 0)


@check
def size_1(probe):
    size(probe, 1)


@check
def size_70000(probe):
    size(probe, 70000)


@check
def size_5000000(probe):
    size(probe, 5000000)


# Errors


@check
def fail_error_type_header(probe):
    # Contract, fail row. Header name: runtimes-api.html, "Invocation error".
    # An empty type gives a header that is present with an empty value. The
    # contract leaves the header open for types that are not printable ASCII or
    # that start or end with a space, so none is sent here.
    with Session(probe) as session:
        for error_type in ("CustomError", "Function.Broken", ""):
            _, request = session.error(
                json.dumps({"op": "fail", "type": error_type, "message": "planned"})
            )
            seen = request.header(ERROR_TYPE_HEADER)
            if seen != error_type:
                raise CheckFailed(
                    "fail with type %r: expected the header %s with the value %r, saw %s"
                    % (
                        error_type,
                        ERROR_TYPE_HEADER,
                        error_type,
                        "no such header" if seen is None else repr(seen),
                    )
                )


@check
def fail_body(probe):
    # Contract, fail row. Body: runtimes-api.html, "Invocation error".
    with Session(probe) as session:
        for error_type, message in (
            ("CustomError", "planned failure"),
            ("Function.Broken", 'said "no"\n\\ and \u00e9 \u65e5\u672c'),
            ("", "a failure with an empty type"),
        ):
            body, _ = session.error(
                json.dumps({"op": "fail", "type": error_type, "message": message})
            )
            expect_error_body(body, error_type, "fail", message=message)


@check
def fail_keeps_serving(probe):
    with Session(probe) as session:
        for number in range(3):
            session.error(FAIL)
            result = session.success('{"op":"echo","value":%d}' % number)
            expect_equal({"value": number}, result, "echo after a failure")


def invalid_event(probe, payloads):
    """Contract: errorType InvalidEvent, and the process keeps running."""
    with Session(probe) as session:
        for payload in payloads:
            body, _ = session.error(payload)
            expect_error_body(body, "InvalidEvent", "payload %s" % (clip(payload, 80) or "(empty)"))
        expect_equal({"value": 1}, session.success('{"op":"echo","value":1}'), "echo afterwards")


@check
def invalid_json(probe):
    invalid_event(
        probe,
        (
            "this is not json",
            "",
            '{"op":"count"',
            '{"op":"count",}',
            '{"op":"count"} trailing',
            "{'op':'count'}",
            '{"op":"echo","value":01}',
            '{"op":"echo","value":"\\x"}',
        ),
    )


@check
def not_an_object(probe):
    invalid_event(probe, ('["op","count"]', '"count"', "42", "true", "null"))


@check
def missing_op(probe):
    invalid_event(probe, ("{}", '{"value":1}', '{"OP":"count"}'))


@check
def op_not_a_string(probe):
    invalid_event(probe, ('{"op":5}', '{"op":null}', '{"op":["count"]}', '{"op":{"op":"count"}}'))


@check
def unknown_op(probe):
    # Contract: errorType UnknownOp, and errorMessage contains the op's value.
    with Session(probe) as session:
        for op in ("frobnicate", "Echo", "count ", "\u00fcn\u00efcode"):
            body, _ = session.error(json.dumps({"op": op}))
            expect_error_body(body, "UnknownOp", "op %r" % op, contains=op)
        expect_equal({"value": 1}, session.success('{"op":"echo","value":1}'), "echo afterwards")


@check
def rejection_error_type_header(probe):
    # Contract: every invocation error, whatever its cause, carries the header
    # with the same value as the body's errorType. fail-error-type-header
    # covers the `fail` op.
    with Session(probe) as session:
        for payload, error_type in (
            ("not json", "InvalidEvent"),
            ("[1]", "InvalidEvent"),
            ("{}", "InvalidEvent"),
            ('{"op":5}', "InvalidEvent"),
            ('{"op":"nope"}', "UnknownOp"),
        ):
            _, request = session.error(payload)
            seen = request.header(ERROR_TYPE_HEADER)
            if seen != error_type:
                raise CheckFailed(
                    "payload %s: expected the header %s: %s, saw %s"
                    % (payload, ERROR_TYPE_HEADER, error_type, "no such header" if seen is None else seen)
                )


# HTTP. The contract says the probe "speaks plain HTTP/1.1".


@check
def http_header_case(probe):
    # RFC 9110, section 5.1: header names are case-insensitive.
    with Session(probe) as session:
        for change in (str.lower, str.upper):
            invocation, _, body = context(session, header_name=change)
            expect_field(body, "request_id", invocation.request_id)
            expect_field(body, "deadline_ms", invocation.deadline_ms)
            expect_field(body, "trace_id", invocation.trace_id)


@check
def http_header_layout(probe):
    # RFC 9112, section 5: header order is free, and the white space around a
    # value is optional.
    with Session(probe) as session:
        for options in ({"reverse_headers": True}, {"separator": ":"}, {"separator": ":  \t"}):
            invocation, _, body = context(session, **options)
            expect_field(body, "request_id", invocation.request_id)
            expect_field(body, "function_arn", invocation.arn)


@check
def http_split_writes(probe):
    # TCP is a stream: one response may arrive in any number of pieces.
    def between(head, body):
        return [head, body]

    def awkward(head, body):
        cut = body.index("\u65e5".encode("utf-8")) + 1  # inside one character
        return [head[:5], head[5:40], head[40:-3], head[-3:-1], head[-1:] + body[:cut], body[cut:]]

    def every_byte(head, body):
        whole = head + body
        return [whole[i : i + 1] for i in range(len(whole))]

    with Session(probe) as session:
        for split in (between, awkward, every_byte):
            echo(session, '"\u65e5\u672c split"', split=split)


@check
def http_chunked_payload(probe):
    # RFC 9112, section 7.1: an HTTP/1.1 client must decode chunked bodies. The
    # emulator sends payloads above about 2 KB this way.
    with Session(probe) as session:
        echo(session, '"small"', framing="chunked")
        echo(session, '"%s"' % ("chunk " * 3000), framing="chunked")


@check
def http_connection_close(probe):
    # AWS does not say whether the API closes connections, so this only warns.
    with Session(probe) as session:
        try:
            for number in range(3):
                echo(session, str(number), close=True)
        except CheckFailed as failure:
            raise CheckWarned("the probe fails when the server closes after a response: %s" % failure)


@check
def http_body_until_close(probe):
    # Legal in HTTP/1.1, not mentioned by AWS.
    with Session(probe) as session:
        try:
            echo(session, '"no length"', framing="close")
        except CheckFailed as failure:
            raise CheckWarned("the probe needs Content-Length or chunked bodies: %s" % failure)


# Startup failure. Contract, "Startup failure".


def init_failure(probe):
    return Session(probe, env={"PROBE_INIT_FAIL": "1"})


@check
def init_error_request(probe):
    with init_failure(probe) as session:
        request = session.wait_until(
            lambda: next((r for r in session.api.requests if r.method != "GET"), None),
            10,
            "POST %s" % INIT_ERROR,
        )
        # runtimes-api.html, "Initialization error": path, header and body.
        if (request.method, request.target) != ("POST", INIT_ERROR):
            raise CheckFailed("expected POST %s, saw %s" % (INIT_ERROR, request))
        seen = request.header(ERROR_TYPE_HEADER)
        if seen != "InitFailed":
            raise CheckFailed(
                "init error: expected the header %s: InitFailed, saw %s"
                % (ERROR_TYPE_HEADER, "no such header" if seen is None else seen)
            )
        body = parse_json(request.body, "init error body")
        expect_error_body(body, "InitFailed", "init error")
        if not body["errorMessage"]:
            raise CheckFailed(
                "init error: expected a non-empty errorMessage, saw %s" % clip(repr(body))
            )


@check
def init_exit_status(probe):
    # runtimes-custom.html, "Initialization tasks": report the error "and exit
    # immediately". The contract adds the non-zero status.
    with init_failure(probe) as session:
        session.wait_until(
            lambda: session.process.poll() is not None,
            10,
            "the probe to exit after PROBE_INIT_FAIL=1",
            needs_process=False,
        )
        status = session.process.poll()
        if status <= 0:
            raise CheckFailed(
                "expected the probe to exit with a non-zero status, it %s" % describe_exit(status)
            )


@check
def init_no_next(probe):
    with init_failure(probe) as session:
        try:
            session.wait_until(
                lambda: session.next_count() or session.process.poll() is not None,
                10,
                "the probe to exit",
                needs_process=False,
            )
        except CheckFailed:
            pass  # init-exit-status reports a probe that never exits
        if session.next_count():
            raise CheckFailed(
                "expected no GET %s when PROBE_INIT_FAIL=1, saw one" % NEXT + session.explain()
            )


# Things AWS documents as optional. Missing is a warning.


@check
def invocation_id_echoed(probe):
    # runtimes-api.html: "Echo this value back on /response and /error calls.
    # The header is optional", but Lambda "rejects with 400 InvalidInvocationId
    # when the header is present but its value does not match".
    with Session(probe) as session:
        missing = []
        for payload, kind in ((COUNT, "response"), (FAIL, "error")):
            invocation, request = session.invoke(payload)
            session.expect(kind, invocation, request)
            seen = request.header(INVOCATION_ID_HEADER)
            if seen is None:
                missing.append(kind)
            elif seen != invocation.invocation_id:
                raise CheckFailed(
                    "%s: expected %s to be %s or absent, saw %s"
                    % (kind, INVOCATION_ID_HEADER, invocation.invocation_id, seen)
                )
        if missing:
            raise CheckWarned(
                "AWS asks runtimes to send %s back; it is absent from: %s"
                % (INVOCATION_ID_HEADER, ", ".join(missing))
            )


@check
def invalid_utf8(probe):
    # JSON text is UTF-8, so these bytes are not JSON. Lambda is not documented
    # to deliver such a payload, so a different answer only warns.
    with Session(probe) as session:
        try:
            body, _ = session.error(b'{"op":"echo","value":"\xff\xfe"}')
            expect_error_body(body, "InvalidEvent", "payload with invalid UTF-8")
            session.success(COUNT)
        except CheckFailed as failure:
            raise CheckWarned(str(failure))


@check
def exits_on_container_error(probe):
    # runtimes-api.html, response code 500: "Container error. Non-recoverable
    # state. Runtime should exit promptly."
    with Session(probe) as session:
        session.invoke(COUNT, report_status=500)
        try:
            session.wait_until(
                lambda: session.process.poll() is not None, 5, "an exit", needs_process=False
            )
        except CheckFailed:
            raise CheckWarned(
                "AWS says a runtime should exit promptly after a 500 from the runtime API; "
                "the probe was still running 5 seconds later"
            )


def run(probe, report):
    with ThreadPoolExecutor(max_workers=8) as pool:
        # The longest check goes first so it does not add to the total.
        order = sorted(CHECKS, key=lambda item: item[1] is not next_held_open)
        futures = {name: pool.submit(run_check, SECTION, name, function, probe) for name, function in order}
        try:
            for name, _ in CHECKS:
                report(futures[name].result())
        except BaseException:
            INTERRUPTED.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
