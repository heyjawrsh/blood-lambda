"""Deployments with one fault each. prove_aws.py names what must catch them."""

import base64
import json
import re

from aws_good import ACCOUNT, Cloud, EventsProbe, HandlerError, Probe, Refused, StreamProbe, UrlStream


def everywhere(value, change):
    """The value with change(object) applied to every object inside it."""
    if isinstance(value, dict):
        return change({key: everywhere(item, change) for key, item in value.items()})
    return [everywhere(item, change) for item in value] if isinstance(value, list) else value


class ProbeFault(Cloud):
    """A fault in `probe` and `rust-probe`."""

    broken = Probe

    def probe_class(self, key):
        return self.broken if key in ("probe", "rust-probe") else super().probe_class(key)


def probe_fault(title, **methods):
    broken = type("Broken", (Probe,), methods)
    return type(title, (ProbeFault,), {"name": title, "broken": broken})


class EventsFault(Cloud):
    broken = EventsProbe

    def probe_class(self, key):
        return self.broken if key.startswith("events-") else super().probe_class(key)


def events_fault(title, base=EventsFault, **methods):
    broken = type("Broken", (EventsProbe,), methods)
    return type(title, (base,), {"name": title, "broken": broken})


def stream_fault(title, **methods):
    """A fault on the way of a streamed response to the client."""
    broken = type("Broken", (UrlStream,), methods)
    return type(title, (Cloud,), {"name": title, "stream_class": lambda self: broken})


# L1

original = Probe.handle


def floats(self, invocation, body):
    return everywhere_number(original(self, invocation, body))


def everywhere_number(value):
    if isinstance(value, dict):
        return {key: everywhere_number(item) for key, item in value.items()}
    if isinstance(value, list):
        return [everywhere_number(item) for item in value]
    return int(float(value)) if type(value) is int else value


def context_with(**fields):
    def handle(self, invocation, body):
        answer = original(self, invocation, body)
        if "request_id" in answer:
            answer.update({name: change(self, answer[name]) for name, change in fields.items()})
        return answer

    return handle


def first_answer(self, value):
    self.kept = getattr(self, "kept", value)
    return self.kept


def upper(self, invocation, body):
    answer = original(self, invocation, body)
    return {"value": "X"} if answer == {"value": "x"} else answer


def wrong_second_time(self, invocation, body):
    return upper(self, invocation, body) if self.count > 1 else original(self, invocation, body)


def error_as_answer(self, invocation, body):
    try:
        return original(self, invocation, body)
    except HandlerError as error:
        return self.error_body(error.error_type, error.message)


def counts_nothing(self, invocation, body):
    answer = original(self, invocation, body)
    return {"count": 1} if "count" in answer else answer


PROBES = [
    probe_fault("numbers-become-floats", handle=floats),
    probe_fault("stale-request-id", handle=context_with(request_id=first_answer)),
    probe_fault("no-trace-id", handle=context_with(trace_id=lambda self, value: "")),
    probe_fault("remaining-too-long", handle=context_with(remaining_ms=lambda self, value: value + 60000)),
    probe_fault("wrong-memory", handle=context_with(memory_mb=lambda self, value: 0)),
    probe_fault("count-stays-at-1", handle=counts_nothing),
    probe_fault("failure-as-success", handle=error_as_answer),
    probe_fault("wrong-error-message", error_body=lambda self, kind, message: {"errorType": kind, "errorMessage": "failed"}),
    probe_fault("size-truncated", size_data=lambda self, count: "a" * min(count, 4194304)),
    probe_fault("unknown-op-succeeds", unknown_op=lambda self, op: {}),
    probe_fault("wrong-measured-answer", handle=upper),
    probe_fault("wrong-second-answer", handle=wrong_second_time),
]


class WrongConfiguration(Cloud):
    name = "wrong-configuration"

    def lambda_get_function_configuration(self, options, rest):
        return dict(super().lambda_get_function_configuration(options, rest), MemorySize=1024)


class WrongZipSize(Cloud):
    name = "wrong-zip-size"

    def lambda_get_function_configuration(self, options, rest):
        return dict(super().lambda_get_function_configuration(options, rest), CodeSize=4999)


class MovesOnce(Cloud):
    """Lambda starts a new environment now and then, and says so."""

    name = "restarts-now-and-then"
    calls_seen = 0

    def lambda_invoke(self, options, rest):
        self.calls_seen += 1
        if self.calls_seen % 9 == 0:
            self.function(options, "Invoke").environment = None
        return super().lambda_invoke(options, rest)


# L6


class ReportFault(Cloud):
    def report_line(self, line, function):
        return line

    def lambda_invoke(self, options, rest):
        answer = super().lambda_invoke(options, rest)
        log = base64.b64decode(answer["LogResult"]).decode()
        lines = [self.report_line(line, self.function(options, "Invoke")) if line.startswith("REPORT") else line for line in log.splitlines(True)]
        return dict(answer, LogResult=base64.b64encode("".join(lines).encode()).decode())


def without_init(line):
    return re.sub(r"Init Duration: [0-9.]+ ms\t", "", line)


class NoInitDuration(ReportFault):
    name = "no-init-duration"

    def report_line(self, line, function):
        return without_init(line)


class InitDurationSometimes(ReportFault):
    """A new environment that was started early shows no init duration."""

    name = "init-duration-missing-now-and-then"

    def report_line(self, line, function):
        return without_init(line) if function.starts % 3 == 0 else line


class NoReportLine(ReportFault):
    name = "no-report-line"

    def report_line(self, line, function):
        return ""


class SpacesInReport(ReportFault):
    """AWS's pages show the report line with spaces, not tabs."""

    name = "report-line-with-spaces"

    def report_line(self, line, function):
        return line.replace("\t", " ")


class AlwaysCold(Cloud):
    name = "always-cold"

    def lambda_invoke(self, options, rest):
        self.function(options, "Invoke").environment = None
        return super().lambda_invoke(options, rest)


class UpdateNeverFinishes(Cloud):
    name = "update-never-finishes"
    can_restore = False
    update_time = 10**6


class SlowUpdate(Cloud):
    name = "slow-update"
    update_time = 90


# L2


class NothingArrives(Cloud):
    name = "nothing-arrives"

    def deliver(self, kind, event):
        return None


class LosesFirstTry(Cloud):
    """Every source loses an event the first time."""

    name = "loses-the-first-try"

    def deliver(self, kind, event):
        self.lost = getattr(self, "lost", {})
        self.lost[kind] = self.lost.get(kind, 0) + 1
        return event if self.lost[kind] > 3 else None


class SlowAccount(Cloud):
    name = "slow-logs"
    log_delay = 200


class EventsTwice(Cloud):
    """At least once: every event arrives twice, between events of strangers."""

    name = "duplicates-and-strangers"

    def raw(self, kind, event, delay=2):
        super().raw(kind, {"Records": [{"eventSource": "aws:" + kind, "body": "not ours"}]}, delay)
        super().raw(kind, event, delay)
        super().raw(kind, event, delay + 1)


class RawChangesShape(Cloud):
    name = "raw-changes-the-shape"

    def deliver(self, kind, event):
        return {"event": event}


class WrongPayloadFormat(Cloud):
    """An HTTP API set to payload format 1.0."""

    name = "wrong-payload-format"

    def deliver(self, kind, event):
        return {"version": "1.0", "resource": "/x", "httpMethod": "GET", "path": event["rawPath"]} if kind == "apigw_http" else event


class LogsRefused(Cloud):
    name = "logs-refused"

    def logs_filter_log_events(self, options, rest):
        raise Refused("AccessDeniedException", "FilterLogEvents", "User: arn:aws:iam::%s:user/someone is not authorized" % ACCOUNT)


# L3. One documented field per kind that real events hold.

DOCUMENTED = {
    "sqs": "awsRegion", "sns": "Signature", "s3": "eTag", "eventbridge": "account", "function_url": "domainPrefix",
    "apigw_http": "domainPrefix", "apigw_rest": "resourcePath",
}


def drop(self, event):
    return everywhere(event, lambda item: {key: value for key, value in item.items() if key != DOCUMENTED.get(self.kind)})


def invent(self, event):
    """An absent field comes back with a default."""
    changed = json.loads(json.dumps(event))
    first = changed["Records"][0] if "Records" in changed else changed
    first["eventVersionTwo"] = ""
    return changed


def change(self, event):
    changed = json.loads(json.dumps(event))
    first = changed["Records"][0] if "Records" in changed else changed
    name = next(name for name in first if isinstance(first[name], str))
    first[name] += " "
    return changed


def refuse(self, value):
    raise HandlerError("InvalidEvent", "a field is unknown")


class NewFields(Cloud):
    """Real events hold a field that no page shows. The type drops it."""

    name = "drops-undocumented-field"

    def deliver(self, kind, event):
        if "Records" in event:
            return {"Records": [dict(event["Records"][0], brandNewField="value")]}
        return dict(event, brandNewField="value")


class Unmodeled(EventsFault):
    """Drops documented fields, and unmodeled.json says so."""

    def unmodeled(self):
        where = {
            "sqs": "Records[].awsRegion", "sns": "Records[].Sns.Signature", "s3": "Records[].s3.object.eTag", "eventbridge": "account",
            "function_url": "requestContext.domainPrefix", "apigw_http": "requestContext.domainPrefix",
            "apigw_rest": "requestContext.resourcePath",
        }
        return dict(super().unmodeled(), **{kind: [path] for kind, path in where.items()})


# L4


def respond_with(**changes):
    def respond(self, event):
        response = EventsProbe.respond(self, event)
        return {name: changes[name](self, value) if name in changes else value for name, value in response.items()}

    return respond


def reports(which):
    def batch(self, event):
        return {"batchItemFailures": [{"itemIdentifier": record["messageId"]} for record in event["Records"] if which(record["body"])]}

    return batch


EVENTS = [
    events_fault("drops-documented-field", echo=drop),
    events_fault("drops-unmodeled-field", base=Unmodeled, echo=drop),
    events_fault("invents-default", echo=invent),
    events_fault("changes-a-value", echo=change),
    events_fault("refuses-real-events", decode=refuse),
    events_fault("status-ignored", status=lambda self, code: 200),
    events_fault("no-cookies", has_cookies=lambda self: False, has_multi=lambda self: False),
    events_fault("base64-twice", encode_body=lambda self, event: base64.b64encode(EventsProbe.encode_body(self, event).encode()).decode()),
    events_fault("base64-not-flagged", respond=respond_with(isBase64Encoded=lambda self, value: False)),
    events_fault("wrong-content-type", respond=respond_with(headers=lambda self, value: {"content-type": "text/plain"})),
    events_fault("answers-with-first-request", echo=lambda self, event: first_answer(self, event)),
    events_fault("batch-reports-nothing", batch=reports(lambda body: False)),
    events_fault("batch-reports-everything", batch=reports(lambda body: True)),
    events_fault("batch-reports-lookalikes", batch=reports(lambda body: "fail" in body.lower())),
    events_fault("batch-reports-one-short", batch=lambda self, event: {"batchItemFailures": EventsProbe.batch(self, event)["batchItemFailures"][1:]}),
    events_fault("batch-refuses-event", batch=refuse),
]


class Forbidden(Cloud):
    """Function URLs without the second permission."""

    name = "url-forbidden"

    def request(self, handler, method, body):
        if handler.path.startswith("/url/"):
            return handler.answer(403, [("Content-Type", "application/json")], b'{"Message":"Forbidden"}')
        return super().request(handler, method, body)


class SlowApi(Cloud):
    """New APIs answer 404 for a while."""

    name = "slow-api"

    def request(self, handler, method, body):
        with self.lock:
            self.asked = getattr(self, "asked", {})
            key = handler.path.split("/")[2]
            self.asked[key] = self.asked.get(key, 0) + 1
            if key != "raw" and self.asked[key] <= 5:
                return handler.answer(404, [], b"")
        return super().request(handler, method, body)


class NoDeadLetterQueue(Cloud):
    name = "no-dead-letter-queue"

    def sqs_get_queue_attributes(self, options, rest):
        answer = super().sqs_get_queue_attributes(options, rest)
        answer["Attributes"].pop("RedrivePolicy", None)
        return answer


class NothingPolls(Cloud):
    name = "queue-never-empties"

    def poll(self, queue):
        pass


# L5


def hold(self, data):
    self.held = getattr(self, "held", b"") + data


def release(self):
    if getattr(self, "held", b""):
        UrlStream.send(self, self.held)
    UrlStream.end(self)


def one_late(self, data):
    held, self.held = getattr(self, "held", b""), data
    if held:
        UrlStream.send(self, held)


def head_in_body(self, head):
    self.write(json.dumps(head).encode() + bytes(8))


def quiet_failure(self, error):
    self.end()


def cut(self, data):
    self.sent = getattr(self, "sent", 0) + len(data)
    if self.sent <= 10000000:
        UrlStream.send(self, data)


def swap(self, data):
    self.sent = getattr(self, "sent", 0) + len(data)
    UrlStream.send(self, data.replace(b"a", b"b") if self.sent > 19000000 else data)


STREAMS = [
    stream_fault("parts-arrive-together", send=hold, end=release),
    stream_fault("one-part-late", send=one_late, end=release),
    stream_fault("head-stays-in-body", set_head=head_in_body),
    stream_fault("head-loses-cookies", set_head=lambda self, head: UrlStream.set_head(self, {k: v for k, v in head.items() if k != "cookies"})),
    stream_fault("big-stops-early", send=cut),
    stream_fault("big-wrong-content", send=swap),
    stream_fault("early-failure-as-200", fail=quiet_failure),
    stream_fault("late-failure-looks-fine", fail=lambda self, error: self.end() if self.started else UrlStream.fail(self, error)),
]


class StreamIgnoresUrl(Cloud):
    name = "stream-ignores-url-body"

    def probe_class(self, key):
        if key == "stream":
            return type("Broken", (StreamProbe,), {"from_url": lambda self, event: False})
        return super().probe_class(key)


class StreamUrlDown(Cloud):
    name = "stream-url-unreachable"

    def __init__(self, folder):
        super().__init__(folder)
        self.manifest["targets"]["stream"]["function_url"] = "http://127.0.0.1:1/"


# All of it


class AwsRefuses(Cloud):
    """The login ends after the first calls."""

    name = "login-expires"
    can_restore = False

    def run(self, command, environment):
        if len(self.calls) > 20:
            return 254, "", "An error occurred (ExpiredTokenException) when calling the Invoke operation: arn:aws:sts::%s:x expired" % ACCOUNT
        return super().run(command, environment)


class PartOnly(Cloud):
    """Only some targets were deployed."""

    name = "partial-deployment"

    def __init__(self, folder):
        super().__init__(folder)
        targets = self.manifest["targets"]
        for key in ("rust-probe", "events-http", "events-sns", "events-sqs-batch", "stream"):
            del targets[key]
        for field in ("topic_arn", "http_api_url"):
            del targets["raw"][field]


class Emulated(ReportFault):
    """An emulator: no init duration, no streaming, no HTTP API."""

    name = "emulator"
    endpoint_url = "http://127.0.0.1:4566"

    def __init__(self, folder):
        super().__init__(folder)
        del self.manifest["targets"]["raw"]["http_api_url"]
        del self.manifest["targets"]["events-http"]["http_api_url"]

    def report_line(self, line, function):
        return without_init(line)


def named(base):
    for variant in base.__subclasses__():
        if "name" in vars(variant):
            yield variant.name, variant
        yield from named(variant)


def variants():
    return dict(named(Cloud), good=Cloud)
