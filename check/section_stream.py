"""Sections `stream-fake` and `stream-rie`: response streaming.

`stream-fake` runs stream_checks.py on the raw socket. `stream-rie` runs the
bootstrap under AWS's emulator, in two modes. What the emulator does with a
streamed response is not documented. The answers expected here were measured
with standins/stream_good.py, and `run.sh --prove` fails if they change.
README.md lists the findings.
"""

import http.client
import time
from concurrent.futures import ThreadPoolExecutor

import section_rie
import stream_checks
from common import (
    CannotRun, CheckFailed, CheckWarned, Result, check_artifact, clip, expect_equal, expect_error_body, parse_json, run_check,
)
from fakeapi import INTERRUPTED
from stream_checks import (
    FAIL, HEAD_TYPE, NOT_URL_EVENTS, URL_BODIES, alphabet, big, binary, check_head, dumps, in_base64, name, same_bytes,
    split_head, stream, url_event, written,
)
from streamapi import MODE_HEADER

RIE = "stream-rie"


class Emulator:
    """One container. Counts the invocations it sent."""

    def __init__(self, container):
        self.container = container

    def post(self, event):
        """Posts an event. In Managed Instances mode the emulator refuses one
        while the probe has not asked for it yet, so that is tried again.
        """
        give_up = time.monotonic() + 10
        while True:
            response, body = self.post_once(event)
            if response.status != 400 or b"Runtime.Unavailable" not in body:
                break
            self.container.sent -= 1
            if time.monotonic() > give_up:
                raise CheckFailed("S5: the probe did not ask for another invocation within 10 seconds, says the emulator")
            time.sleep(0.05)  # pause between attempts
        if response.status != 200:
            raise CheckFailed(
                "payload %s: expected HTTP 200 from the emulator, saw %d with body %s%s"
                % (
                    clip(dumps(event), 110), response.status, clip(repr(body)),
                    ". The probe's process exited" if response.status == 502 else "",
                )
            )
        return response, body

    def post_once(self, event):
        container = self.container
        if container.timeouts >= 2:
            raise CheckFailed("skipped, because two earlier invocations timed out")
        container.sent += 1
        payload = dumps(event)
        connection = http.client.HTTPConnection(
            container.host, container.port, timeout=section_rie.TIMEOUT_SECONDS + 15
        )
        try:
            connection.request("POST", section_rie.INVOKE_PATH, payload.encode("utf-8"))
            response = connection.getresponse()
            body = response.read()
        except (OSError, http.client.HTTPException) as error:
            container.timeouts += 1
            raise CheckFailed("payload %s: the emulator gave no answer (%r)" % (clip(payload, 110), error))
        finally:
            connection.close()
        if section_rie.TIMED_OUT.match(body) or b"Sandbox.Timedout" in body:
            container.timeouts += 1
            raise CheckFailed(
                "payload %s: the emulator said %r. It never accepted a complete response" % (clip(payload, 110), clip(repr(body)))
            )
        return response, body

    def error(self, event, error_type, message=None, contains=None):
        response, body = self.post(event)
        what = "payload %s" % clip(dumps(event), 110)
        parsed = parse_json(body, what)
        expect_error_body(parsed, error_type, what, message=message, contains=contains)
        return response

    def count(self):
        _, body = self.post({"op": "count"})
        expect_equal({"count": self.container.sent}, parse_json(body, "count"), "count (S5: the same process)")


def match_body(emulator, event):
    """S1 and S2 for the body that the emulator passes on."""
    response, body = emulator.post(event)
    rule = "S1"
    if event.get("http") is not None:
        rule = "S2"
        head, body = split_head(body, name(event))
        check_head(head, event["http"], name(event))
    same_bytes(b"".join(written(event)), body, "%s: %s: the body" % (rule, name(event)))
    return response


# Default mode: the body is passed on, as one piece.


def text_and_bytes(emulator):
    for event in (
        stream("one", "two", "three"), stream("caf\u00e9 \u65e5\u672c", "", "\U0001f680"), stream(),
        binary(b"\r\n0\r\n\r\n", bytes(range(256)), b"\0" * 9, b"\xff\xfe"), stream("x" * 70000, "y"),
        stream("a", "b", "c", gap_ms=200),
    ):
        match_body(emulator, event)


def http_head(emulator):
    for event in (
        stream("a", "b", http={"status": 201, "headers": {"x-a": "caf"}, "cookies": ["a=1", "b=2"]}),
        stream("a", http={"status": 404}), stream(http={"status": 204}), binary(b"\0\0", http={"status": 200}),
    ):
        match_body(emulator, event)


def failed_stream_body(emulator):
    # This mode drops the trailers. The body shows the parts were delivered.
    match_body(emulator, stream("partial", fail=FAIL))
    match_body(emulator, stream("partial", http={"status": 200}, fail=FAIL))
    emulator.count()


def failure_before_first_byte(emulator):
    emulator.error(stream(fail=FAIL), FAIL["type"], message=FAIL["message"])


def big_bodies(emulator):
    # The emulator accepts at most 6,291,556 bytes.
    for total, size in ((0, 1), (100000, 1), (1000003, 997), (6000000, 65536), (6000000, 1 << 20)):
        match_body(emulator, big(total, size))


def errors(emulator):
    for payload in ("not json", "[]", '{"op":5}'):
        emulator.error(payload, "InvalidEvent")
    emulator.error({"op": "nope"}, "UnknownOp", contains="nope")


def url_event_body(emulator):
    for inner in URL_BODIES:
        for event in (url_event(inner), in_base64(url_event(inner))):
            _, body = emulator.post(event)
            if inner.get("http"):
                head, body = split_head(body, "URL event")
                check_head(head, inner["http"], "URL event")
            same_bytes(b"".join(written(inner)), body, "S1: URL event with %s: the body" % name(inner))
    for event in NOT_URL_EVENTS:
        emulator.error(event, "InvalidEvent")


def sequence(emulator):
    for event in (stream("a", "b"), stream("a", fail=FAIL), stream(fail=FAIL), "not json", big(10, 3)):
        emulator.post(event)
        emulator.count()


DEFAULT = [
    ("text-and-bytes", text_and_bytes), ("http-head", http_head), ("failed-stream-body", failed_stream_body),
    ("failure-before-first-byte", failure_before_first_byte), ("big", big_bodies), ("errors", errors),
    ("url-event-body", url_event_body),
    ("sequence", sequence),
]


# Managed Instances mode: also the content type, the mode and the trailers.


def headers_passed_on(emulator):
    for event, wanted in (
        (stream("a", content_type="text/x-probe"), "text/x-probe"), (stream("a", http={"status": 200}), HEAD_TYPE),
        (stream(content_type="text/event-stream"), "text/event-stream"),
    ):
        response = match_body(emulator, event)
        if response.getheader("Content-Type") != wanted:
            raise CheckFailed("S1, S2: %s: expected Content-Type %s, saw %s" % (name(event), wanted, response.getheader("Content-Type")))
        if response.getheader(MODE_HEADER) != "streaming":
            raise CheckFailed("T1: %s: expected %s: streaming, saw %s" % (name(event), MODE_HEADER, response.getheader(MODE_HEADER)))


def error_trailers(emulator):
    """The emulator answers a failed stream with the decoded error body and
    logs that the runtime sent trailers.
    """
    fail = dict(FAIL, type="Function.Broken")
    for number, event in enumerate((stream("partial", fail=fail), stream("a", http={"status": 200}, fail=fail))):
        response = emulator.error(event, fail["type"], message=fail["message"])
        if response.getheader("Error-Type") != fail["type"]:
            raise CheckFailed("S3: %s: expected Error-Type %s, saw %s" % (name(event), fail["type"], response.getheader("Error-Type")))
        logged = section_rie.wait_for_log(emulator.container, "Runtime sent error trailers after response body", number + 1)
        if not logged:
            raise CheckFailed("S3: %s: the emulator did not log error trailers, so the error came another way" % name(event))
    emulator.count()


def managed_sequence(emulator):
    match_body(emulator, stream("a", "b"))
    emulator.count()
    emulator.error(stream("a", fail=FAIL), FAIL["type"], message=FAIL["message"])
    emulator.count()
    emulator.error(stream(fail=FAIL), FAIL["type"], message=FAIL["message"])
    emulator.count()


def long_error_message(emulator):
    # The contract lets a runtime shorten a long message but does not say what
    # happens when AWS's side refuses the trailers. So this only warns.
    emulator.error(stream("a", fail={"type": "Function.Broken", "message": "short"}), "Function.Broken", message="short")
    event = stream("a", fail={"type": "Function.Broken", "message": "m" * 20000})
    try:
        emulator.error(event, "Function.Broken")
        emulator.count()
    except CheckFailed as failure:
        raise CheckWarned("a long error message does not get through AWS's emulator: %s" % failure)


MANAGED = [
    ("managed-headers", headers_passed_on), ("managed-error-trailers", error_trailers),
    ("managed-sequence", managed_sequence), ("managed-long-error", long_error_message),
]
RIE_NAMES = [check for check, _ in DEFAULT + MANAGED] + ["init-failure", "artifact-format"]


def run_fake(probe, report):
    if probe.artifact:
        report(run_check(stream_checks.SECTION, "artifact-format", check_artifact, probe.artifact, "macos"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [pool.submit(run_check, stream_checks.SECTION, check, function, probe) for check, function in stream_checks.CHECKS]
        try:
            for job in jobs:
                report(job.result())
        except BaseException:
            INTERRUPTED.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise


def run_rie(probe, report, print_logs):
    if probe.artifact:
        report(run_check(RIE, "artifact-format", check_artifact, probe.artifact, "linux"))
    section_rie.prepare(probe.image)
    logs = []

    def with_container(checks, env):
        containers = section_rie.Containers()
        try:
            try:
                container = containers.start(probe, env)
            except CannotRun:
                # In Managed Instances mode the emulator starts the probe at
                # once and exits with it. That is the probe's failure.
                name = containers.names[-1]
                if section_rie.docker("inspect", "--format", "{{.State.Status}}", name) != "exited":
                    raise
                logs.append((name, section_rie.docker("logs", "--tail", "40", name)))
                gone = "the probe's process ended at startup, and the emulator with it"
                return [Result(RIE, check, "FAIL", gone) for check, _ in checks]
            results = []
            for check, function in checks:
                if INTERRUPTED.is_set():
                    break
                subject = container if function is section_rie.init_failure else Emulator(container)
                results.append(run_check(RIE, check, function, subject))
            if any(result.status == "FAIL" for result in results):
                logs.append((container.name, container.logs(40)))
            return results
        finally:
            containers.remove_all()

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [
            pool.submit(with_container, DEFAULT, None),
            # configuration-envvars.html: set on Lambda Managed Instances. The
            # emulator takes its Managed Instances path when it is there.
            pool.submit(with_container, MANAGED, {"AWS_LAMBDA_MAX_CONCURRENCY": "1"}),
            pool.submit(with_container, [("init-failure", section_rie.init_failure)], {"PROBE_INIT_FAIL": "1"}),
        ]
        try:
            for job in jobs:
                for result in job.result():
                    report(result)
        except BaseException:
            INTERRUPTED.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
    for container, text in logs:
        print_logs(container, text)
