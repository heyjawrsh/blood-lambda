"""The checks of the `aws` section. The rule numbers L1 to L6 are the contract's.

A check gets the live deployment and returns nothing. It raises CheckFailed
when the probe or its deployment is wrong, NotProven when AWS gave no answer in
time, and Skip when there is nothing to check. live.find() records a finding.

Page names in comments are under https://docs.aws.amazon.com/.
"""

import json
import os
import time
import uuid

from aws_cli import COLD_START, AwsError
from aws_http import Unreachable, request
from common import CheckFailed, clip, expect_equal, expect_size_result, parse_json
from events_checks import EITHER, HTTP, Run, general, same_spelling
from events_compare import ANY, ELEMENT, LOST, compare, covered
from stream_checks import alphabet

TIMEOUT_MS = 30000  # contract: every function has a timeout of 30 seconds
MEMORY_MB = 128
COLD, WARM, TRIES = 10, 30, 20
EVENT_LIMIT, EVENT_AGAIN = 300, 60  # seconds to wait for events, and until they are sent again
SETTLE_LIMIT = 180  # seconds for a changed function to be ready
READY_LIMIT = 60  # seconds for a new URL to answer
PARTS, GAP_MS = 5, 1000


class NotProven(Exception):
    """No verdict: something did not happen in time, or AWS refused a call.

    `public` can be published. The exception text can hold anything.
    """

    def __init__(self, public, detail=""):
        self.public = public
        super().__init__(public + (": " + detail if detail else ""))


class Skip(Exception):
    """Nothing to check. The text can be published."""


class Clock:
    now = staticmethod(time.monotonic)
    wall = staticmethod(time.time)
    sleep = staticmethod(time.sleep)


class Live:
    """The deployment, the ways to reach it, and what was seen so far."""

    def __init__(self, manifest, aws, unmodeled, captures, clock=Clock, say=lambda text: None, http=request):
        self.targets = manifest["targets"]
        self.emulator = manifest["endpoint_url"] is not None
        self.aws = aws
        self.unmodeled = unmodeled
        self.folder = captures
        self.clock = clock
        self.say = say
        self.http = http
        self.captured = {}  # kind: list of (case, payload bytes)
        self.sizes = manifest.get("artifacts", {})
        self.samples = {}
        self.dropped = {}
        self.paced = None
        self.observed = {}  # facts for results.json only
        self.findings = []
        self.notes = []
        self.ready = set()

    def target(self, key, *fields):
        found = self.targets.get(key)
        if found is None:
            raise Skip("the target %s is not in the manifest" % key)
        for field in fields:
            if field not in found:
                raise Skip("%s of the target %s is not in the manifest" % (field, key))
        return found

    # Both go into results.md, so they must not hold a value that came from AWS.

    def find(self, text):
        """Something that differs and is not required. The check warns."""
        self.findings.append(text)

    def note(self, text):
        """A fact that nobody promised. The check passes."""
        self.notes.append(text)

    def wait(self, what, limit, every, attempt):
        """Calls attempt() until it gives something. `what` can be published."""
        began = self.clock.now()
        while True:
            answer = attempt()
            if answer:
                return answer
            if self.clock.now() - began >= limit:
                raise NotProven("waited %d seconds for %s" % (limit, what))
            self.clock.sleep(every)

    def invoke(self, key, event):
        payload = event if isinstance(event, bytes) else json.dumps(event, ensure_ascii=False).encode("utf-8")
        return self.aws.invoke(self.target(key)["function"], payload)

    def answer(self, key, event, what):
        """Invokes and returns the parsed answer of a call that must succeed."""
        call = self.invoke(key, event)
        if call.function_error:
            raise CheckFailed("%s: expected an answer, saw a function error: %s" % (what, clip(call.body)))
        return call, parse_json(call.body, what)

    def fetch(self, method, url, headers=(), body=None):
        """One request. Without any answer it is sent again, twice at most."""
        for attempt in (1, 2, 3):
            try:
                return self.http(method, url, headers, body)
            except Unreachable as error:
                problem = str(error)
            self.clock.sleep(2)
        raise NotProven("the URL could not be reached, three times", problem)

    def open_url(self, key, field):
        """A target's URL, once it answers. New URLs and APIs can need a moment."""
        url = self.target(key, field)[field]
        if url not in self.ready:
            self.ready.add(url)
            began = self.clock.now()
            probe = b'{"op":"count"}' if key == "stream" else None
            while self.fetch("POST" if probe else "GET", below(url, "ready"), body=probe).status in (403, 404, 500, 502, 503, 504):
                if self.clock.now() - began >= READY_LIMIT:
                    break  # the checks say what is wrong with it
                self.clock.sleep(3)
        return url


# L6: measurements. They run first, on environments that did nothing else.


def settled(live, key):
    """Waits until a function is ready for a change or a call. Returns its configuration."""
    function = live.target(key)["function"]

    def look():
        now = live.aws.configuration(function)
        if now.get("LastUpdateStatus") == "Failed" or now.get("State") == "Failed":
            raise CheckFailed("the function of %s is in a failed state: %s" % (
                key, clip(str(now.get("LastUpdateStatusReason") or now.get("StateReason")))
            ))
        # Emulators and old functions may leave the fields out.
        ready = now.get("LastUpdateStatus", "Successful") == "Successful" and now.get("State", "Active") != "Pending"
        return now if ready else None

    return live.wait("the function of the target %s to be ready" % key, SETTLE_LIMIT, 1, look)


def variables_of(configuration):
    return dict((configuration.get("Environment") or {}).get("Variables") or {})


class Measuring:
    """L6 for both probes, one call each in turn."""

    def __init__(self, live):
        self.live = live
        self.keys = [key for key in ("probe", "rust-probe") if key in live.targets]
        self.changed = []
        self.turn = 0
        self.cold, self.warm = (1, 2) if live.emulator else (COLD, WARM)
        for key in self.keys:
            live.samples[key] = {"cold": [], "warm": []}
            live.dropped[key] = {"cold": 0, "warm": 0}

    def renew(self, key):
        """Forces new environments: lambda-runtime-environment.html, a change of
        the configuration makes Lambda use new ones.
        """
        variables = variables_of(settled(self.live, key))
        self.turn += 1
        variables[COLD_START] = "%d-%s" % (self.turn, uuid.uuid4().hex[:8])
        if key not in self.changed:
            self.changed.append(key)
        self.live.aws.set_variables(self.live.target(key)["function"], variables)
        settled(self.live, key)

    def sample(self, key, kind):
        live = self.live
        call, answer = live.answer(key, {"op": "echo", "value": "x"}, "%s, measured call" % key)
        expect_equal({"value": "x"}, answer, "%s, measured call" % key)
        if live.emulator:
            live.samples[key][kind].append({})  # never a measurement
        elif call.report and call.cold == (kind == "cold"):
            live.samples[key][kind].append(call.report)
        else:
            live.dropped[key][kind] += 1

    def collect(self, kind, wanted, tries):
        live = self.live
        if not self.keys:
            raise Skip("the targets probe and rust-probe are not in the manifest")
        for _ in range(tries):
            short = [key for key in self.keys if len(live.samples[key][kind]) < wanted]
            for key in short:
                if kind == "cold":
                    self.renew(key)
                self.sample(key, kind)
            if not short:
                break
        few = ["%s %d of %d" % (key, len(live.samples[key][kind]), wanted) for key in self.keys
               if len(live.samples[key][kind]) < wanted]
        if few:
            raise NotProven("too few %s samples after %d tries: %s" % (kind, tries, ", ".join(few)))
        if live.emulator:
            live.note("rehearsed on an emulator, nothing was measured")

    def cold_starts(self, live):
        self.collect("cold", self.cold, TRIES)

    def warm_calls(self, live):
        self.collect("warm", self.warm, 2 * self.warm)

    def restore(self):
        """Removes the variable. Returns the targets where that did not work."""
        left = []
        for key in self.changed:
            try:
                variables = variables_of(settled(self.live, key))
                variables.pop(COLD_START, None)
                self.live.aws.set_variables(self.live.target(key)["function"], variables)
                if variables_of(settled(self.live, key)) != variables:
                    left.append(key)
            except (AwsError, NotProven, CheckFailed):
                left.append(key)
        self.changed = []
        return left


# L1: the first probe's contract, through Invoke


def configuration(live, key):
    """Contract: provided.al2023, arm64, 128 MB, 30 seconds. The comparison needs both alike."""
    now = settled(live, key)
    seen = [now.get("Runtime"), now.get("Architectures"), now.get("MemorySize"), now.get("Timeout")]
    if seen != ["provided.al2023", ["arm64"], MEMORY_MB, TIMEOUT_MS // 1000]:
        raise CheckFailed("%s: expected provided.al2023, arm64, 128 MB and 30 seconds, saw %s" % (key, clip(str(seen))))
    size = live.sizes.get(key, {}).get("zip_bytes")
    if size is not None and size != now.get("CodeSize"):
        live.find("the zip size in the manifest is not the size of the code that Lambda runs")


def echo(live, key):
    for value in ("caf\u00e9 \U0001f600 \"\\\n", 9007199254740993, -9223372036854775808, [None, True, {"a": []}], ""):
        _, answer = live.answer(key, {"op": "echo", "value": value}, "%s echo" % key)
        expect_equal({"value": value}, answer, "%s echo" % key)


def context(live, key):
    function = live.target(key)["function"]
    for _ in range(2):  # a stale context shows in the second call
        before = live.clock.wall() * 1000
        call, seen = live.answer(key, {"op": "context"}, "%s context" % key)
        if not isinstance(seen, dict):
            raise CheckFailed("%s context: expected a JSON object, saw %s" % (key, clip(repr(seen))))

        def expect(right, field, wanted):
            if not right:
                raise CheckFailed("%s context: expected %s, saw %s %s" % (key, wanted, field, clip(repr(seen.get(field)))))

        if call.report is None:
            raise NotProven("Lambda gave no report line to compare the request id with")
        expect(seen.get("request_id") == call.report["RequestId"], "request_id", "the request id in Lambda's own log")
        # lambda-api-permissions: ...:function:NAME, with a version or alias after it.
        arn = str(seen.get("function_arn")).split(":")
        expect(arn[:3:2] == ["arn", "lambda"] and arn[5:7] == ["function", function], "function_arn", "an ARN that names the function")
        expect(seen.get("function_name") == function, "function_name", "the function's name")
        expect(type(seen.get("memory_mb")) is int and seen["memory_mb"] == MEMORY_MB, "memory_mb", "128")
        left = seen.get("remaining_ms")
        expect(type(left) is int and 0 < left <= TIMEOUT_MS, "remaining_ms", "1 to 30000 ms, the function's timeout")
        deadline = seen.get("deadline_ms")
        # The clocks here and there may differ, but not by a quarter of an hour.
        expect(type(deadline) is int and abs(deadline - before) < TIMEOUT_MS + 900000, "deadline_ms", "a time close to now")
        if not live.emulator:
            # runtimes-api.html, Lambda-Runtime-Trace-Id: Root=1-...;Parent=...;Sampled=...
            expect(isinstance(seen.get("trace_id"), str) and "Root=1-" in seen["trace_id"], "trace_id", "an X-Ray trace id")


def count(live, key):
    """The count goes up by one, unless Lambda says that it started a new environment."""
    for attempt in (1, 2):  # Lambda may move calls to another environment once
        last, problem = None, None
        for _ in range(5):
            call, seen = live.answer(key, {"op": "count"}, "%s count" % key)
            now = seen.get("count") if isinstance(seen, dict) else None
            if type(now) is not int or now < 1:
                raise CheckFailed("%s count: expected a count of 1 or more, saw %s" % (key, clip(repr(seen))))
            if last is not None and now != last + 1 and not (call.cold and now == 1):
                problem = "%s count: expected %d after %d in a warm environment, saw %d" % (key, last + 1, last, now)
            last = now
        if not problem:
            return
    raise CheckFailed(problem)


def function_error(call, kind, what, message=None, contains=None):
    """API_Invoke.html: FunctionError is set, and the payload is the error object."""
    if not call.function_error:
        raise CheckFailed("%s: expected Lambda to report a function error, saw the answer %s" % (what, clip(call.body)))
    seen = parse_json(call.body, what)
    if not isinstance(seen, dict) or seen.get("errorType") != kind:
        raise CheckFailed("%s: expected errorType %r, saw %s" % (what, kind, clip(repr(seen))))
    text = seen.get("errorMessage")
    if not isinstance(text, str) or (message is not None and text != message) or (contains and contains not in text):
        raise CheckFailed("%s: expected errorMessage %r, saw %s" % (what, message or contains, clip(repr(text))))


def fail(live, key):
    message = "it broke: caf\u00e9 \"x\"\n"
    call = live.invoke(key, {"op": "fail", "type": "Probe.Failed", "message": message})
    function_error(call, "Probe.Failed", "%s fail" % key, message=message)
    _, answer = live.answer(key, {"op": "echo", "value": 1}, "%s, the call after a failure" % key)
    expect_equal({"value": 1}, answer, "%s, the call after a failure" % key)


def size(live, key):
    _, answer = live.answer(key, {"op": "size", "bytes": 5000000}, "%s size" % key)
    expect_size_result(answer, 5000000)


def rejections(live, key):
    function_error(live.invoke(key, {"op": "no-such-op"}), "UnknownOp", "%s, unknown op" % key, contains="no-such-op")
    function_error(live.invoke(key, {"value": 1}), "InvalidEvent", "%s, no op" % key)


L1 = [
    ("configuration", configuration, "runtime, processor, memory and timeout of the function"),
    ("echo", echo, "text, large integers, null and nesting come back"),
    ("context", context, "request id, ARN, memory, deadline and trace id"),
    ("count", count, "one process serves many calls"),
    ("fail", fail, "a function error with its type and message"),
    ("size", size, "a response of 5,000,000 letters"),
    ("rejections", rejections, "UnknownOp and InvalidEvent"),
]


# L2: real events

BINARY = b"\x00\xff\xfe blood \x80"
JSON_TYPE = ("Content-Type", "application/json")


def below(url, path):
    """Contract: each URL accepts any path below it."""
    return url.rstrip("/") + "/" + path


def attributes(marker):
    return {
        "marker": {"DataType": "String", "StringValue": marker},
        "number": {"DataType": "Number", "StringValue": "12.50"},
        "bytes": {"DataType": "Binary", "BinaryValue": "AAECAw=="},
    }


def http_events(field):
    def plain(live, raw, marker):
        return live.fetch("GET", below(raw[field], marker))

    def full(live, raw, marker):
        body = json.dumps({"marker": marker, "text": "caf\u00e9"}, ensure_ascii=False).encode("utf-8")
        query = "?a=1&a=2&empty=&text=caf%C3%A9%20%26&marker=" + marker
        headers = [JSON_TYPE, ("Cookie", "first=1; second=two"), ("X-Probe-Text", "one, two"),
                   ("X-Probe-Twice", "1"), ("X-Probe-Twice", "2")]
        return live.fetch("POST", below(raw[field], marker + "/a%20b") + query, headers, body)

    def binary(live, raw, marker):
        return live.fetch("POST", below(raw[field], marker), [("Content-Type", "application/octet-stream")], BINARY)

    return [("plain", plain), ("full", full), ("binary", binary)]


def sqs_text(live, raw, marker):
    live.aws.send_message(raw["queue_url"], "text caf\u00e9 \"quoted\" " + marker, {})


def sqs_attributes(live, raw, marker):
    live.aws.send_message(raw["queue_url"], json.dumps({"marker": marker}), attributes(marker))


def sns_message(live, raw, marker):
    live.aws.publish(raw["topic_arn"], "a subject", "text caf\u00e9 " + marker, attributes(marker))


def s3_object(live, raw, marker):
    # Sent again under the same key, so there is one object per run.
    live.aws.put_object(raw["bucket"], "blood-lambda-check/%s caf\u00e9+1.txt" % marker, b"one small object\n")


def eventbridge_event(live, raw, marker):
    detail = '{"marker":"%s","text":"caf\\u00e9","none":null,"list":[1,2.50,{"deep":true}],"large":9007199254740993}'
    live.aws.put_event(raw["event_bus"], raw["event_source"], "Probe Event", detail % marker)


# Kind, the fields of `raw` it needs, the target that decodes it, the events.
SOURCES = [
    ("sqs", ("queue_url",), "events-sqs", [("text", sqs_text), ("attributes", sqs_attributes)]),
    ("sns", ("topic_arn",), "events-sns", [("message", sns_message)]),
    ("s3", ("bucket",), "events-s3", [("object", s3_object)]),
    ("eventbridge", ("event_source", "event_bus"), "events-eventbridge", [("event", eventbridge_event)]),
    ("function_url", ("function_url",), "events-url", http_events("function_url")),
    ("apigw_http", ("http_api_url",), "events-http", http_events("http_api_url")),
    ("apigw_rest", ("rest_api_url",), "events-rest", http_events("rest_api_url")),
]


def looks_right(kind, event):
    """True if the envelope is the one that this source sends."""
    if not isinstance(event, dict):
        return False
    if kind in ("sqs", "sns", "s3"):
        records = event.get("Records")
        first = records[0] if isinstance(records, list) and records and isinstance(records[0], dict) else {}
        return (first.get("eventSource") or first.get("EventSource")) == "aws:" + kind
    if kind == "eventbridge":
        return "detail-type" in event and "detail" in event
    if kind == "apigw_rest":  # payload format 1.0 of an HTTP API says so in `version`
        return "httpMethod" in event and "resource" in event and "version" not in event
    return event.get("version") == "2.0" and "http" in (event.get("requestContext") or {})


class Capture:
    """Causes every event, then waits for all of them together."""

    def __init__(self, live):
        self.live = live
        self.waiting = {}  # marker: (kind, case, function that sends it)
        self.problems = {}  # kind: what sending it said
        self.log_problem = None
        self.done = False

    def send(self, markers):
        raw = self.live.targets["raw"]
        for marker in markers:
            kind, _, cause = self.waiting[marker]
            try:
                answer = cause(self.live, raw, marker)
                if answer is not None:  # not judged, but it helps to explain a missing event
                    self.problems[kind] = "the last request got HTTP status %d" % answer.status
            except (AwsError, NotProven) as error:
                self.problems[kind] = str(error)

    def collect(self):
        """Runs once, before the first check that needs an event."""
        if self.done:
            return
        self.done = True
        live = self.live
        raw = live.target("raw")
        for kind, fields, _, cases in SOURCES:
            if all(field in raw for field in fields):
                for case, cause in cases:
                    self.waiting["blpcheck" + uuid.uuid4().hex[:16]] = (kind, case, cause)
        if not self.waiting:
            return
        try:
            logging = settled(live, "raw").get("LoggingConfig") or {}
        except (AwsError, NotProven, CheckFailed):
            logging = {}  # the events below tell what is wrong
        group = logging.get("LogGroup") or "/aws/lambda/" + raw["function"]
        since = int((live.clock.wall() - 60) * 1000)
        began = sent = live.clock.now()
        self.send(list(self.waiting))
        while self.waiting:
            try:
                for line in live.aws.log_events(group, since):
                    self.look(line)
                self.log_problem = None
            except AwsError as error:  # one refused read must not lose the other events
                self.log_problem = str(error)
            now = live.clock.now()
            if not self.waiting or now - began >= EVENT_LIMIT:
                break
            if now - sent >= EVENT_AGAIN:
                sent = now
                live.say("still waiting for events from %s, sending them again" % ", ".join(self.kinds()))
                self.send(list(self.waiting))
            live.clock.sleep(5)

    def kinds(self):
        return sorted({kind for kind, _, _ in self.waiting.values()})

    def look(self, line):
        """Takes a raw event that holds one of the markers. Others are not ours."""
        _, found, payload = line.partition("RAW_EVENT ")
        if not found:
            return
        for marker in [marker for marker in self.waiting if marker in payload]:
            kind, case, _ = self.waiting.pop(marker)
            data = payload.strip().encode("utf-8")
            self.live.captured.setdefault(kind, []).append((case, data))
            os.makedirs(self.live.folder, exist_ok=True)
            with open(os.path.join(self.live.folder, "%s-%s.json" % (kind, case)), "wb") as handle:
                handle.write(data)

    def check(self, kind):
        def run(live):
            fields = next(fields for name, fields, _, _ in SOURCES if name == kind)
            live.target("raw", *fields)
            self.collect()
            for case, data in live.captured.get(kind, []):
                event = parse_json(data, "the raw %s event" % kind)
                if not looks_right(kind, event):
                    raise CheckFailed("the %s event does not have the shape of its source, saw %s" % (kind, clip(data)))
            missing = sorted(case for name, case, _ in self.waiting.values() if name == kind)
            if missing:
                raise NotProven(
                    "waited %d seconds for these events: %s" % (EVENT_LIMIT, ", ".join(missing)),
                    "; ".join(filter(None, (self.problems.get(kind), self.log_problem))) or "they were sent without an error",
                )

        return run


# L3: real events decode


def pattern_text(kind, path):
    """A path without its data: indexes become [], and keys that are data become *."""
    text = ""
    for step in general(kind, path):
        text += "[]" if step is ELEMENT else ("." if text else "") + ("*" if step is ANY else str(step))
    return text or "the whole event"


def judge_echo(run, sent, seen):
    """Rules B and E. Returns (failures, findings) as {path: private text}."""
    if not isinstance(seen, dict):
        return {"the whole event": "expected an object, saw %s" % clip(repr(seen))}, {}
    if run.kind == "sns":
        sent, seen = same_spelling(sent, "the raw event"), same_spelling(seen, "the typed echo")
    failures, findings = {}, {}
    for problem, path, text in compare(sent, seen, run.raw):
        where = pattern_text(run.kind, path)
        if problem != LOST:
            failures[where] = "%s (%s)" % (text, problem)
        elif covered(run.unmodeled, path):
            continue
        elif run.must_return(path):
            failures[where] = "%s (lost)" % text
        elif not covered(EITHER, path):
            findings[where] = text
    return failures, findings


def decode(kind, target):
    def check(live):
        live.target(target)
        events = live.captured.get(kind)
        if not events:
            raise Skip("there is no real %s event to send it" % kind)
        run = Run(kind, None, live.unmodeled[kind])
        failures, findings = {}, {}
        for case, data in events:
            what = "%s with the real %s event" % (target, case)
            _, answer = live.answer(target, data, what)
            if kind in HTTP:
                run.check_response(answer, what)
                answer = run.body_json(answer, what)
            wrong, noted = judge_echo(run, parse_json(data, what), answer)
            failures.update(wrong)
            findings.update(noted)
        if findings:
            live.find("real events have fields that the type drops: %s" % ", ".join("`%s`" % path for path in sorted(findings)))
            live.observed.setdefault("dropped fields", {})[kind] = findings
        if failures:
            live.find("wrong or lost in the typed echo: %s" % ", ".join("`%s`" % path for path in sorted(failures)))
            raise CheckFailed("; ".join(list(failures.values())[:5]) + ("; and %d more" % (len(failures) - 5) if len(failures) > 5 else ""))

    return check


# L4: responses honoured


def expect_status(response, status, what):
    if response.status != status:
        hint = ""
        if response.status == 403:
            hint = ". A function URL needs two permissions, see urls-auth.html"
        raise CheckFailed("%s: expected HTTP status %d, saw %d%s: %s" % (what, status, response.status, hint, clip(response.body)))
    if response.problem:
        raise CheckFailed("%s: %s" % (what, response.problem))


def expect_cookies(response, wanted, what):
    # http.cookies travel in one Set-Cookie header each. Their order is free.
    seen = sorted(response.all("Set-Cookie"))
    if seen != sorted(wanted):
        raise CheckFailed("%s: expected the Set-Cookie headers %s, saw %s" % (what, sorted(wanted), clip(repr(seen))))


def http_modes(key, field, kind):
    """The rows of phase 2's `mode` table, as an HTTP client sees them."""

    def ask(live, query, method="GET", headers=(), body=None):
        marker = "blpcheck" + uuid.uuid4().hex[:8]
        url = below(live.open_url(key, field), marker) + "?marker=" + marker + query
        return marker, live.fetch(method, url, [("X-Probe-Text", marker)] + list(headers), body)

    def typed_echo(response, marker, status, what):
        expect_status(response, status, what)
        kinds = [value.split(";")[0].strip().lower() for value in response.all("Content-Type")]
        if kinds != ["application/json"]:
            raise CheckFailed("%s: expected the content type application/json, saw %s" % (what, clip(repr(kinds))))
        event = parse_json(response.body, what)
        if not isinstance(event, dict):
            raise CheckFailed("%s: expected the typed echo as the body, saw %s" % (what, clip(response.body)))
        path = event.get("path" if kind == "apigw_rest" else "rawPath")
        names = {name.lower(): value for name, value in (event.get("headers") or {}).items()}
        query = event.get("queryStringParameters") or {}
        if marker not in str(path) or names.get("x-probe-text") != marker or query.get("marker") != marker:
            raise CheckFailed("%s: expected this request's path, header and query in the typed echo, saw %s" % (what, clip(response.body)))

    def default(live):
        marker, response = ask(live, "")
        typed_echo(response, marker, 200, "%s without a mode" % key)
        expect_cookies(response, [], "%s without a mode" % key)

    def status(live):
        for code in (201, 418):
            marker, response = ask(live, "&mode=status&code=%d" % code)
            typed_echo(response, marker, code, "%s with mode=status" % key)

    def base64_body(live):
        what = "%s with mode=base64" % key
        if kind == "apigw_rest":
            # The API sets no binary media types, so the text form is right.
            sent, text = b"plain text", b"cGxhaW4gdGV4dA=="
            _, response = ask(live, "&mode=base64", "POST", [("Content-Type", "text/plain")], sent)
            expect_status(response, 200, what)
            if response.body not in (sent, text):
                raise CheckFailed("%s: expected the base64 text of the body, saw %s" % (what, clip(response.body)))
            live.note("the REST API gave the client %s" % (
                "the base64 text, not the bytes, because it has no binary media types" if response.body == text else "the decoded bytes"
            ))
            return
        _, response = ask(live, "&mode=base64", "POST", [("Content-Type", "application/octet-stream")], BINARY)
        expect_status(response, 200, what)
        if response.body != BINARY:
            raise CheckFailed("%s: expected the %d bytes that were sent, saw %s" % (what, len(BINARY), clip(response.body)))

    def two_cookies(live):
        mode = "multi" if kind == "apigw_rest" else "cookies"
        what = "%s with mode=%s" % (key, mode)
        marker, response = ask(live, "&mode=" + mode)
        typed_echo(response, marker, 200, what)
        expect_cookies(response, ["a=1", "b=2"], what)

    short = {"function_url": "url", "apigw_http": "http", "apigw_rest": "rest"}[kind]
    return [
        ("l4-%s-default" % short, default, "status 200, JSON content type, the typed echo of the request"),
        ("l4-%s-status" % short, status, "statusCode becomes the HTTP status"),
        ("l4-%s-base64" % short, base64_body, "a base64 body"),
        ("l4-%s-cookies" % short, two_cookies, "two cookies arrive as two Set-Cookie headers"),
    ]


def sqs_batch(live):
    """services-sqs-errorhandling.html: only the reported messages are tried again."""
    target = live.target("events-sqs-batch", "queue_url", "dlq_url")
    source = live.aws.queue(target["queue_url"])
    redrive = parse_json((source.get("RedrivePolicy") or "{}").encode("utf-8"), "the redrive policy")
    tries = redrive.get("maxReceiveCount")
    if tries is None:
        raise CheckFailed("the queue of events-sqs-batch has no dead-letter queue")
    # A failed message comes back after the visibility timeout, that many times.
    limit = int(source.get("VisibilityTimeout", 30)) * int(tries) + 250
    run = "blpcheck" + uuid.uuid4().hex[:16]
    bodies = ["fail", "good " + run, "fail", "failure", "Fail", "fail ", "fail"]
    live.aws.send_batch(target["queue_url"], [
        {"Id": str(index), "MessageBody": body, "MessageAttributes": {
            "run": {"DataType": "String", "StringValue": run},
            "index": {"DataType": "String", "StringValue": str(index)},
        }} for index, body in enumerate(bodies)
    ])
    failing = {index for index, body in enumerate(bodies) if body == "fail"}
    dead = set()
    live.say("waiting for failed messages to reach the dead-letter queue, up to %d seconds" % limit)

    def drain():
        found = live.aws.receive(target["dlq_url"])
        for message in found:
            given = message.get("MessageAttributes") or {}
            if (given.get("run") or {}).get("StringValue") == run:
                dead.add(int(given["index"]["StringValue"]))
        return found

    def waiting():
        now = live.aws.queue(target["queue_url"])
        return sum(int(now.get(name, 0)) for name in now if name.startswith("Approximate"))

    began = live.clock.now()
    empty_since = None
    while True:
        for _ in range(20):  # until the dead-letter queue has nothing more to show
            if not drain():
                break
        now = live.clock.now()
        if waiting():
            empty_since = None
        elif empty_since is None:
            empty_since = now
        # API_GetQueueAttributes.html: the counts can be about a minute behind.
        if empty_since is not None and now - empty_since >= 70:
            break
        if now - began >= limit:
            raise NotProven("waited %d seconds for the queue to be empty" % (limit))
        live.clock.sleep(5)
    good = sorted(dead - failing)
    if good:
        raise CheckFailed(
            "good messages are in the dead-letter queue: %s. The batch response was not honoured, or Lambda "
            "was throttled until SQS gave up on them" % ", ".join(repr(bodies[index].replace(run, "...")) for index in good)
        )
    if dead != failing:
        raise CheckFailed(
            "expected %d failed messages in the dead-letter queue, saw %d, and the queue itself is empty"
            % (len(failing), len(dead))
        )


# L5: streaming through the URL


def ask_stream(live, event):
    """The op travels as the request body. The probe finds it in the event's `body`."""
    url = live.open_url("stream", "function_url")
    return live.fetch("POST", url, [JSON_TYPE], json.dumps(event).encode("utf-8"))


def paced(live):
    """T5 and S6 at the client. Three attempts, because a network can stall once."""
    parts = ["part %d;" % index for index in range(PARTS)]
    problem = None
    for _ in range(3):
        response = ask_stream(live, {"op": "stream", "parts": parts, "gap_ms": GAP_MS})
        expect_status(response, 200, "paced stream")
        if response.body != "".join(parts).encode():
            raise CheckFailed("paced stream: expected the %d parts joined, saw %s" % (PARTS, clip(response.body)))
        times = [response.arrival(len("".join(parts[: index + 1]))) * 1000 for index in range(PARTS)]
        gaps = [after - before for before, after in zip(times, times[1:])]
        live.observed.setdefault("paced arrivals ms", []).append([round(value) for value in times])
        if min(gaps) >= GAP_MS / 2:
            if not live.emulator:
                live.paced = {"parts": PARTS, "gap_ms": GAP_MS, "first_ms": round(times[0]), "total_ms": round(response.total * 1000)}
            return
        problem = "paced stream: expected %d ms or more between parts sent %d ms apart, saw %s ms" % (
            GAP_MS // 2, GAP_MS, ", ".join("%d" % gap for gap in gaps)
        )
    raise CheckFailed(problem)


def stream_head(live):
    """response-streaming-tutorial and urls-invocation pages: the head becomes the HTTP response."""
    head = {"status": 203, "headers": {"content-type": "text/x-probe", "x-probe": "from the head"}, "cookies": ["a=1", "b=2; Path=/"]}
    response = ask_stream(live, {"op": "stream", "parts": ["one ", "two"], "http": head})
    expect_status(response, 203, "stream with a head")
    for name, value in head["headers"].items():
        if response.all(name) != [value]:
            raise CheckFailed("stream with a head: expected the header %s: %s, saw %s" % (name, value, clip(repr(response.all(name)))))
    expect_cookies(response, head["cookies"], "stream with a head")
    if response.body != b"one two":
        raise CheckFailed("stream with a head: expected the parts alone as the body, saw %s" % clip(response.body))


def stream_big(live):
    response = ask_stream(live, {"op": "big", "bytes": 20000000, "chunk": 65536})
    expect_status(response, 200, "big stream")
    if response.body != alphabet(20000000):
        raise CheckFailed("big stream: expected 20000000 bytes of the pattern, saw %d bytes%s" % (
            len(response.body), "" if len(response.body) != 20000000 else " with other content"
        ))


def early_failure(live):
    response = ask_stream(live, {"op": "stream", "parts": [], "fail": {"type": "Probe.Early", "message": "nothing was sent"}})
    live.observed["early failure"] = {"status": response.status, "headers": response.headers, "body": response.body.decode("utf-8", "replace")}
    if not 500 <= response.status <= 599:
        raise CheckFailed("failure before the first byte: expected a 5xx status, saw %d: %s" % (response.status, clip(response.body)))
    live.note("a failure before the first byte gives the client HTTP status %d and %s" % (
        response.status, "shows the error type" if b"Probe.Early" in response.body else "does not show the error type"
    ))


def late_failure(live):
    """Recorded, not judged: AWS does not say what a plain client sees."""
    parts = "first,second"
    response = ask_stream(live, {
        "op": "stream", "parts": parts.split(","), "gap_ms": 200, "fail": {"type": "Probe.Late", "message": "after two parts"},
    })
    sent = parts.replace(",", "").encode()
    live.observed["late failure"] = {
        "status": response.status, "headers": response.headers, "body": response.body.decode("utf-8", "replace"), "problem": response.problem,
    }
    live.note("a failure after the first byte: the client saw HTTP status %d, %s, and %s. The error type was %s" % (
        response.status,
        "exactly the bytes that were sent" if response.body == sent
        else "the bytes that were sent and %d more" % (len(response.body) - len(sent)) if response.body.startswith(sent)
        else "%d bytes that are not what was sent" % len(response.body),
        "a connection that broke off" if response.problem else "a normal end of the response",
        "visible" if b"Probe.Late" in response.body else "not visible",
    ))


def streaming_invoke(live):
    raise Skip(
        "InvokeWithResponseStream needs a signed request, because AWS CLI v2 leaves that command out. "
        "So it is not proven on AWS that a late failure is reported with its type and message"
    )


L5 = [
    ("l5-paced", paced, "parts sent one second apart arrive one second apart"),
    ("l5-head", stream_head, "the HTTP head becomes the status, headers and cookies"),
    ("l5-big", stream_big, "20,000,000 bytes arrive intact"),
    ("l5-early-failure", early_failure, "a failure before the first byte is a 5xx"),
    ("l5-late-failure", late_failure, "recorded only: what a plain client sees of a late failure"),
    ("l5-streaming-invoke", streaming_invoke, "InvokeWithResponseStream"),
]


def every_check(live):
    """All checks after L6, in order: (name, function, what it looks at)."""
    checks = []
    for key in ("probe", "rust-probe"):
        for name, function, about in L1:
            checks.append(("l1-%s-%s" % (key, name), lambda live, function=function, key=key: function(live, live.target(key) and key), about))
    capture = Capture(live)
    for kind, _, _, _ in SOURCES:
        checks.append(("l2-" + kind, capture.check(kind), "a real event arrived and was captured"))
    for kind, _, target, _ in SOURCES:
        checks.append(("l3-" + kind, decode(kind, target), "the real event comes back complete through its type"))
    for key, field, kind in (
        ("events-url", "function_url", "function_url"), ("events-http", "http_api_url", "apigw_http"),
        ("events-rest", "rest_api_url", "apigw_rest"),
    ):
        checks += http_modes(key, field, kind)
    checks.append(("l4-sqs-batch", sqs_batch, "only the failed messages reach the dead-letter queue"))
    return checks + L5
