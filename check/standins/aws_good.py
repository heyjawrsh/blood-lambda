"""AWS with a correct deployment, as far as the `aws` section can see it.

It answers the AWS CLI commands of aws_cli.py and serves the live URLs on a
local port. Time is virtual, so waiting costs nothing, except for the pauses in
a stream. The functions are the correct stand-ins of the other sections.
aws_broken.py plants one fault at a time. Everything private here is made up.
"""

import base64
import heapq
import json
import os
import re
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import RLock, Thread
from urllib.parse import parse_qsl, quote_plus, unquote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from events_good import EventsProbe
from good import HandlerError, Probe
from stream_good import StreamProbe

ACCOUNT = "123456789012"
REGION = "us-east-1"
RUN = "ab12cd34"
API_ID = "a1b2c3d4e5"
URL_ID = "abcdefghijklmnopqrstuvwxyz012345"
CLIENT = "203.0.113.77"
BUCKET = "blp-%s-raw-bucket" % RUN
SOURCE = "blp-%s.probe" % RUN
KINDS = {
    "events-sqs": "sqs", "events-sns": "sns", "events-s3": "s3", "events-eventbridge": "eventbridge",
    "events-sqs-batch": "sqs_batch", "events-url": "function_url", "events-http": "apigw_http", "events-rest": "apigw_rest",
}
READS = {"lambda get-function-configuration", "logs filter-log-events", "sqs get-queue-attributes", "sqs receive-message"}
TRAFFIC = {
    "lambda invoke", "sqs send-message", "sqs send-message-batch", "sns publish", "s3api put-object", "events put-events",
}
CHANGES = {"lambda update-function-configuration"}


class Refused(Exception):
    """An error as the CLI prints it."""

    def __init__(self, code, operation, text):
        super().__init__("An error occurred (%s) when calling the %s operation: %s" % (code, operation, text))


class VirtualClock:
    def __init__(self):
        self.elapsed = 0.0
        self.start = time.time()

    def now(self):
        return self.elapsed

    def wall(self):
        return self.start + self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


class Raw(Probe):
    """The Rust probe in raw mode: it logs the event as it came."""

    def handle(self, invocation, body):
        self.log = "RAW_EVENT " + body.decode("utf-8") + "\n"
        return {"statusCode": 200, "body": "ok"}


class Function:
    def __init__(self, cloud, key):
        self.cloud = cloud
        self.key = key
        self.name = "blp-%s-%s" % (RUN, key)
        self.variables = {"PROBE_RAW": "1"} if key == "raw" else {"PROBE_EVENT": KINDS[key]} if key in KINDS else {}
        self.ready_at = 0
        self.environment = None  # the probe of the running environment
        self.served = 0  # calls in this environment
        self.starts = 0
        self.lock = RLock()

    def make(self):
        kind = self.cloud.probe_class(self.key)
        probe = kind.__new__(kind)  # their constructors look for a runtime API
        probe.count = 0
        probe.kind = KINDS.get(self.key)
        probe.log = ""
        probe.remaining_ms = lambda deadline: deadline - int(self.cloud.clock.wall() * 1000)
        return probe

    def enter(self):
        """Lambda's side of a call. Returns the headers and whether it is a cold start."""
        cold = self.environment is None
        if cold:
            self.environment = self.make()
            self.served = 0
            self.starts += 1
        self.served += 1
        self.environment.count += 1
        now = int(self.cloud.clock.wall() * 1000)
        os.environ["AWS_LAMBDA_FUNCTION_NAME"] = self.name
        os.environ["AWS_LAMBDA_FUNCTION_MEMORY_SIZE"] = "128"
        return {
            "Lambda-Runtime-Aws-Request-Id": str(uuid.uuid4()),
            "Lambda-Runtime-Deadline-Ms": str(now + 30000),
            "Lambda-Runtime-Invoked-Function-Arn": "arn:aws:lambda:%s:%s:function:%s" % (REGION, ACCOUNT, self.name),
            "Lambda-Runtime-Trace-Id": "Root=1-%08x-%s;Parent=53995c3f42cd8ad8;Sampled=0" % (now // 1000, uuid.uuid4().hex[:24]),
        }, cold

    def invoke(self, payload):
        """Returns (failed, answer, log tail)."""
        with self.lock:
            headers, cold = self.enter()
            probe = self.environment
            try:
                answer, failed = probe.handle(headers, payload), False
            except HandlerError as error:
                answer, failed = probe.error_body(error.error_type, error.message), True
            log = self.finish(headers, cold, probe.log)
            return failed, probe.encode(answer), log

    def finish(self, headers, cold, printed=""):
        """Writes the log of one call, as CloudWatch and the log tail show it."""
        request = headers["Lambda-Runtime-Aws-Request-Id"]
        lines = ["START RequestId: %s Version: $LATEST\n" % request]
        lines += [printed] if printed else []
        lines += ["END RequestId: %s\n" % request, self.report(request, cold)]
        self.cloud.write_log(self, lines)
        return "".join(lines)

    def report(self, request, cold):
        spent = 1.25 + (self.served * 7 % 5) / 10
        started = 18.5 + self.starts % 7 if cold else 0
        line = "REPORT RequestId: %s\tDuration: %.2f ms\tBilled Duration: %d ms\tMemory Size: 128 MB\tMax Memory Used: %d MB\t" % (
            request, spent, int(spent + started) + 1, 14 + min(self.served, 3)
        )
        return line + ("Init Duration: %.2f ms\t\n" % started if cold else "\n")

    def configuration(self):
        ready = self.cloud.clock.now() >= self.ready_at
        return {
            "FunctionName": self.name, "FunctionArn": "arn:aws:lambda:%s:%s:function:%s" % (REGION, ACCOUNT, self.name),
            "Runtime": "provided.al2023", "Architectures": ["arm64"], "MemorySize": 128, "Timeout": 30, "CodeSize": 5000,
            "Role": "arn:aws:iam::%s:role/blp-%s-role" % (ACCOUNT, RUN), "State": "Active",
            "LastUpdateStatus": "Successful" if ready else "InProgress",
            "Environment": {"Variables": dict(self.variables)}, "LoggingConfig": {"LogFormat": "Text", "LogGroup": "/aws/lambda/" + self.name},
        }


class Queue:
    def __init__(self, visibility=30, tries=None):
        self.visibility = visibility
        self.tries = tries
        self.messages = []  # each has id, body, attributes, received, visible_at


class UrlStream:
    """A streamed response on its way through a function URL to a client."""

    def __init__(self, handler):
        self.handler = handler
        self.content_type = "application/octet-stream"
        self.head = {"statusCode": 200}
        self.started = False

    def set_head(self, head):
        self.head = head

    def write(self, data):
        if data:
            self.start()
            self.send(data)

    def send(self, data):
        self.handler.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    def start(self):
        if self.started:
            return
        self.started = True
        headers = dict({"content-type": self.content_type}, **(self.head.get("headers") or {}))
        self.handler.answer_head(
            self.head["statusCode"], list(headers.items()) + [("Set-Cookie", text) for text in self.head.get("cookies") or []]
            + [("Transfer-Encoding", "chunked")],
        )

    def end(self):
        self.start()
        self.handler.wfile.write(b"0\r\n\r\n")

    def fail(self, error):
        if self.started:
            self.handler.close_connection = True  # the response stops in the middle
        else:
            self.handler.answer(502, [("Content-Type", "application/json")], b"Internal Server Error")


class Cloud:
    name = "good"
    endpoint_url = None
    can_restore = True  # False if AWS stops answering before the end
    log_delay = 8  # seconds until a log line can be read
    update_time = 3  # seconds until a changed function is ready

    def __init__(self, folder):
        self.folder = folder
        self.clock = VirtualClock()
        self.lock = RLock()
        self.calls = []
        self.changes = []  # (function, variables before, variables after)
        self.logs = {}
        self.due = []  # things that happen later: (when, number, function)
        self.functions = {key: Function(self, key) for key in ["probe", "rust-probe", "raw", "stream"] + list(KINDS)}
        self.by_name = {function.name: function for function in self.functions.values()}
        host = "https://sqs.%s.amazonaws.com/%s/blp-%s-" % (REGION, ACCOUNT, RUN)
        self.queues = {host + "raw": Queue(), host + "batch": Queue(tries=3), host + "dead": Queue()}
        self.queues[host + "dead"].messages.append(self.message("fail", {}))  # from an earlier run
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (Handler,), {"cloud": self}))
        self.server.daemon_threads = True
        Thread(target=self.server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d/" % self.server.server_address[1]
        self.manifest = {
            "version": 1, "run": RUN, "region": REGION, "endpoint_url": self.endpoint_url,
            "targets": {key: {"function": function.name} for key, function in self.functions.items()},
            "artifacts": {key: {"binary_bytes": 12000, "zip_bytes": 5000, "sha256": "0" * 64} for key in ("probe", "rust-probe")},
            "resources": [],
        }
        targets = self.manifest["targets"]
        targets["raw"].update(
            queue_url=host + "raw", topic_arn="arn:aws:sns:%s:%s:blp-%s-raw" % (REGION, ACCOUNT, RUN), bucket=BUCKET,
            event_source=SOURCE, event_bus="default", function_url=base + "url/raw/", http_api_url=base + "http/raw",
            rest_api_url=base + "rest/raw",
        )
        targets["events-sqs-batch"].update(queue_url=host + "batch", dlq_url=host + "dead")
        targets["events-url"]["function_url"] = base + "url/events-url/"
        targets["events-http"]["http_api_url"] = base + "http/events-http"
        targets["events-rest"]["rest_api_url"] = base + "rest/events-rest"
        targets["stream"]["function_url"] = base + "url/stream/"

    # What the broken ones change

    def probe_class(self, key):
        if key in KINDS:
            return EventsProbe
        return {"raw": Raw, "stream": StreamProbe}.get(key, Probe)

    def unmodeled(self):
        return {kind: [] for kind in KINDS.values()}

    def stream_class(self):
        return UrlStream

    def deliver(self, kind, event):
        """An event on its way from a source to `raw`, or nothing if it gets lost."""
        return event

    def http_response(self, kind, response):
        """What API Gateway or a function URL makes of a proxy response."""
        headers = [(name, str(value)) for name, value in (response.get("headers") or {}).items()]
        headers += [(name, value) for name, values in (response.get("multiValueHeaders") or {}).items() for value in values]
        headers += [("Set-Cookie", value) for value in response.get("cookies") or []]
        if not any(name.lower() == "content-type" for name, _ in headers):
            headers.append(("Content-Type", "application/json"))
        body = (response.get("body") or "").encode("utf-8")
        if response.get("isBase64Encoded") and kind != "apigw_rest":  # no binary media types there
            body = base64.b64decode(body)
        return response.get("statusCode", 200), headers, body

    # The CLI

    def run(self, command, environment):
        """Stands in for aws_cli.run_command."""
        with self.lock:
            self.advance()
            if command == ["aws", "--version"]:
                return 0, "aws-cli/2.0.0 stand-in\n", ""
            operation = " ".join(command[1:3])
            options, rest = {}, []
            words = iter(command[3:])
            for word in words:
                if word == "--attribute-names":
                    options[word] = [text for text in words]
                elif word.startswith("--"):
                    options[word] = next(words)
                else:
                    rest.append(word)
            self.calls.append((operation, options))
            if operation not in READS | TRAFFIC | CHANGES:
                return 252, "", "aws: [ERROR]: the stand-in does not know %s" % operation
            try:
                answer = getattr(self, operation.replace(" ", "_").replace("-", "_"))(options, rest)
            except Refused as refusal:
                return 254, "", "\naws: [ERROR]: %s\n" % refusal
            return 0, "" if answer is None else json.dumps(answer), ""

    def advance(self):
        while self.due and self.due[0][0] <= self.clock.now():
            heapq.heappop(self.due)[2]()

    def later(self, seconds, function):
        heapq.heappush(self.due, (self.clock.now() + seconds, uuid.uuid4().hex, function))

    @staticmethod
    def load(option):
        kind, _, path = option.partition("://")
        with open(path, "rb") as handle:
            return json.loads(handle.read()) if kind == "file" else handle.read()

    def function(self, options, operation):
        try:
            return self.by_name[options["--function-name"]]
        except KeyError:
            raise Refused("ResourceNotFoundException", operation, "Function not found: arn:aws:lambda:%s:%s:function:%s" % (
                REGION, ACCOUNT, options["--function-name"]
            ))

    def lambda_get_function_configuration(self, options, rest):
        return self.function(options, "GetFunctionConfiguration").configuration()

    def lambda_update_function_configuration(self, options, rest):
        function = self.function(options, "UpdateFunctionConfiguration")
        after = self.load(options["--environment"])["Variables"]
        self.changes.append((function.key, dict(function.variables), after))
        function.variables = after
        function.environment = None
        function.ready_at = self.clock.now() + self.update_time
        return function.configuration()

    def lambda_invoke(self, options, rest):
        failed, answer, log = self.function(options, "Invoke").invoke(self.load(options["--payload"]))
        with open(rest[0], "wb") as handle:
            handle.write(answer)
        result = {"StatusCode": 200, "ExecutedVersion": "$LATEST", "LogResult": base64.b64encode(log.encode()[-4096:]).decode()}
        return dict(result, FunctionError="Unhandled") if failed else result

    def write_log(self, function, lines):
        group = self.logs.setdefault("/aws/lambda/" + function.name, [])
        group.extend((self.clock.now() + self.log_delay, line) for line in lines)

    def logs_filter_log_events(self, options, rest):
        if options["--log-group-name"] not in self.logs:
            raise Refused("ResourceNotFoundException", "FilterLogEvents", "The specified log group does not exist.")
        word = options["--filter-pattern"].strip('"')
        return {"events": [
            {"message": line, "logStreamName": "s"} for when, line in self.logs[options["--log-group-name"]]
            if when <= self.clock.now() and word in line
        ]}

    # Sources. Each one ends in raw(), some seconds later.

    def raw(self, kind, event, delay=2):
        event = self.deliver(kind, event)
        if event is not None:
            data = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.later(delay, lambda: self.functions["raw"].invoke(data))

    def message(self, body, attributes):
        return {"id": str(uuid.uuid4()), "body": body, "attributes": attributes, "received": 0, "visible_at": 0}

    def sqs_event(self, messages):
        def attribute(given):
            shown = {"stringListValues": [], "binaryListValues": [], "dataType": given["DataType"]}
            if "BinaryValue" in given:
                return dict(shown, binaryValue=given["BinaryValue"])
            return dict(shown, stringValue=given["StringValue"])

        now = str(int(self.clock.wall() * 1000))
        return {"Records": [{
            "messageId": message["id"], "receiptHandle": "AQEBwJnKyrHigUMZj6rYigCgxlaS3SLy0a", "body": message["body"],
            "attributes": {
                "ApproximateReceiveCount": str(message["received"]), "SentTimestamp": now, "SenderId": "AIDAIENQZJOLO23YVJ4VO",
                "ApproximateFirstReceiveTimestamp": now,
            },
            "messageAttributes": {name: attribute(value) for name, value in message["attributes"].items()},
            "md5OfBody": "e4e68fb7bd0e697a0ae8f1bb342846b3", "eventSource": "aws:sqs",
            "eventSourceARN": "arn:aws:sqs:%s:%s:blp-%s-raw" % (REGION, ACCOUNT, RUN), "awsRegion": REGION,
        } for message in messages]}

    def sqs_send_message(self, options, rest):
        message = self.message(options["--message-body"], self.load(options["--message-attributes"]))
        self.raw("sqs", self.sqs_event([dict(message, received=1)]))
        return {"MessageId": message["id"]}

    def sqs_send_message_batch(self, options, rest):
        queue = self.queues[options["--queue-url"]]
        messages = [self.message(entry["MessageBody"], entry["MessageAttributes"]) for entry in self.load(options["--entries"])]
        queue.messages += messages
        self.later(1, lambda: self.poll(queue))
        return {"Successful": [{"MessageId": message["id"]} for message in messages], "Failed": []}

    def poll(self, queue):
        """What the event source mapping does, until the queue is empty."""
        dead = next(other for url, other in self.queues.items() if url.endswith("dead"))
        now = self.clock.now()
        for message in [message for message in queue.messages if message["received"] >= queue.tries and message["visible_at"] <= now]:
            queue.messages.remove(message)
            dead.messages.append(dict(message, visible_at=0))
        batch = [message for message in queue.messages if message["visible_at"] <= now]
        for message in batch:
            message["received"] += 1
            message["visible_at"] = now + queue.visibility
        if batch:
            failed, answer, _ = self.functions["events-sqs-batch"].invoke(json.dumps(self.sqs_event(batch)).encode("utf-8"))
            again = None if failed else {item["itemIdentifier"] for item in json.loads(answer)["batchItemFailures"]}
            for message in batch:
                if not failed and message["id"] not in again:
                    queue.messages.remove(message)
        if queue.messages:
            self.later(queue.visibility / 2, lambda: self.poll(queue))

    def sqs_get_queue_attributes(self, options, rest):
        queue = self.queues[options["--queue-url"]]
        hidden = sum(message["visible_at"] > self.clock.now() for message in queue.messages)
        shown = {
            "VisibilityTimeout": str(queue.visibility), "ApproximateNumberOfMessages": str(len(queue.messages) - hidden),
            "ApproximateNumberOfMessagesNotVisible": str(hidden), "ApproximateNumberOfMessagesDelayed": "0",
        }
        if queue.tries:
            shown["RedrivePolicy"] = json.dumps({
                "deadLetterTargetArn": "arn:aws:sqs:%s:%s:blp-%s-dead" % (REGION, ACCOUNT, RUN), "maxReceiveCount": queue.tries,
            })
        return {"Attributes": shown}

    def sqs_receive_message(self, options, rest):
        queue = self.queues[options["--queue-url"]]
        found = [message for message in queue.messages if message["visible_at"] <= self.clock.now()][:3]
        for message in found:
            message["visible_at"] = self.clock.now() + queue.visibility
        if not found:
            self.clock.sleep(int(options["--wait-time-seconds"]))
            return None
        return {"Messages": [
            {"MessageId": message["id"], "Body": message["body"], "MessageAttributes": message["attributes"]} for message in found
        ]}

    def sns_publish(self, options, rest):
        topic = options["--topic-arn"]
        given = self.load(options["--message-attributes"])
        self.raw("sns", {"Records": [{
            "EventVersion": "1.0", "EventSource": "aws:sns", "EventSubscriptionArn": topic + ":21be56ed-a058-49f5-8c98-aedd2564c486",
            "Sns": {
                "Type": "Notification", "MessageId": str(uuid.uuid4()), "TopicArn": topic, "Subject": options["--subject"],
                "Message": options["--message"], "Timestamp": "2026-01-02T12:45:07.000Z", "SignatureVersion": "1",
                "Signature": "tcc6faL2yUC6dgZdmrwh1Y4cGa", "SigningCertUrl": "https://sns.%s.amazonaws.com/cert.pem" % REGION,
                "UnsubscribeUrl": "https://sns.%s.amazonaws.com/?Action=Unsubscribe" % REGION,
                "MessageAttributes": {
                    name: {"Type": value["DataType"], "Value": value.get("StringValue", value.get("BinaryValue"))}
                    for name, value in given.items()
                },
            },
        }]})
        return {"MessageId": str(uuid.uuid4())}

    def s3api_put_object(self, options, rest):
        self.raw("s3", {"Records": [{
            "eventVersion": "2.1", "eventSource": "aws:s3", "awsRegion": REGION, "eventTime": "2026-01-02T12:45:07.000Z",
            "eventName": "ObjectCreated:Put", "userIdentity": {"principalId": "AWS:AIDAINPONIXQXHT3IKHL2"},
            "requestParameters": {"sourceIPAddress": CLIENT},
            "responseElements": {"x-amz-request-id": "D82B88E5F771F645", "x-amz-id-2": "vlR7PnpV2Ce81l0PRw6jlUpck7Jo5ZsQjryTjKlc5aLWGVHPZLj5NeC6qMa0emYBDXOo6QBU0Wo="},
            "s3": {
                "s3SchemaVersion": "1.0", "configurationId": "828aa6fc-f7b5-4305-8584-487c791949c1",
                "bucket": {"name": options["--bucket"], "ownerIdentity": {"principalId": "A3I5XTEXAMAI3E"}, "arn": "arn:aws:s3:::" + options["--bucket"]},
                "object": {
                    "key": quote_plus(options["--key"], safe="/"), "size": os.path.getsize(options["--body"]),
                    "eTag": "b21b84d653bb07b05b1e6b33684dc11b", "sequencer": "0C0F6F405D6ED209E1",
                },
            },
        }]}, delay=20)
        return {"ETag": '"b21b84d653bb07b05b1e6b33684dc11b"'}

    def events_put_events(self, options, rest):
        entry = self.load(options["--entries"])[0]
        self.raw("eventbridge", {
            "version": "0", "id": str(uuid.uuid4()), "detail-type": entry["DetailType"], "source": entry["Source"], "account": ACCOUNT,
            "time": "2026-01-02T12:45:07Z", "region": REGION, "resources": [], "detail": json.loads(entry["Detail"]),
        })
        return {"FailedEntryCount": 0, "Entries": [{"EventId": str(uuid.uuid4())}]}

    # HTTP

    def http_event(self, kind, method, target, headers, body):
        """The event for a request. `headers` is a list of pairs."""
        parts = urlsplit(target)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        lower = {}
        for name, value in headers:
            lower.setdefault(name.lower(), []).append(value)
        text = lower.get("content-type", [""])[0].startswith(("text/", "application/json"))
        content = body.decode("utf-8", "replace") if text or kind == "apigw_rest" else base64.b64encode(body).decode("ascii")
        encoded = bool(body) and not text and kind != "apigw_rest"
        stamp = {"requestId": str(uuid.uuid4()), "accountId": ACCOUNT}
        path = "/typed" + unquote(parts.path) if kind != "function_url" else unquote(parts.path)
        if kind == "apigw_rest":
            many = {name: [v for n, v in pairs if n == name] for name, _ in pairs}
            several = {}
            for name, value in headers + [("X-Forwarded-For", CLIENT)]:
                several.setdefault(name, []).append(value)
            return {
                "resource": "/typed/{proxy+}", "path": path, "httpMethod": method, "headers": {n: v[-1] for n, v in several.items()},
                "multiValueHeaders": several, "queryStringParameters": {n: v[-1] for n, v in many.items()} or None,
                "multiValueQueryStringParameters": many or None, "pathParameters": {"proxy": path[7:]}, "stageVariables": None,
                "body": content or None, "isBase64Encoded": False,
                "requestContext": dict(
                    stamp, apiId=API_ID, domainName=API_ID + ".execute-api.us-east-1.amazonaws.com", domainPrefix=API_ID,
                    extendedRequestId="JKJaXmPLvHcESHA=", httpMethod=method, path="/prod" + path, protocol="HTTP/1.1",
                    requestTime="02/Jan/2026:19:03:58 +0000", requestTimeEpoch=1767380638390, resourceId="123abc",
                    resourcePath="/typed/{proxy+}", stage="prod", identity={
                        "accessKey": None, "accountId": None, "caller": None, "cognitoAuthenticationProvider": None,
                        "cognitoAuthenticationType": None, "cognitoIdentityId": None, "cognitoIdentityPoolId": None,
                        "principalOrgId": None, "sourceIp": CLIENT, "user": None, "userAgent": "agent", "userArn": None,
                    },
                ),
            }
        url = kind == "function_url"
        prefix = URL_ID if url else API_ID
        host = prefix + (".lambda-url.us-east-1.on.aws" if url else ".execute-api.us-east-1.amazonaws.com")
        route = "$default" if url else "ANY /typed/{proxy+}"
        cookies = [text for line in lower.pop("cookie", []) for text in line.split("; ")]
        event = {
            "version": "2.0", "routeKey": route, "rawPath": path, "rawQueryString": parts.query,
            "headers": dict({name: ",".join(values) for name, values in lower.items()}, **{"x-forwarded-for": CLIENT}),
            "requestContext": dict(
                stamp, apiId=prefix, domainName=host, domainPrefix=prefix, routeKey=route, stage="$default",
                time="02/Jan/2026:19:03:58 +0000", timeEpoch=1767380638390,
                http={"method": method, "path": path, "protocol": "HTTP/1.1", "sourceIp": CLIENT, "userAgent": "agent"},
            ),
            "isBase64Encoded": encoded,
        }
        if cookies:
            event["cookies"] = cookies
        if pairs:
            event["queryStringParameters"] = {name: ",".join(v for n, v in pairs if n == name) for name, _ in pairs}
        if content:
            event["body"] = content
        if not url:
            event["pathParameters"] = {"proxy": path[7:]}
        return event

    def request(self, handler, method, body):
        """One HTTP request at a live URL: /url|http|rest/TARGET/path?query."""
        how, key, rest = re.match(r"/(\w+)/([\w-]+)/?(.*)", handler.path).groups()
        kind = {"url": "function_url", "http": "apigw_http", "rest": "apigw_rest"}[how]
        event = self.http_event(kind, method, "/" + rest, list(handler.headers.items()), body)
        if key == "stream":
            return self.stream(handler, event)
        if key == "raw":
            with self.lock:
                event = self.deliver(kind, event)
                if event is not None:
                    self.functions["raw"].invoke(json.dumps(event, ensure_ascii=False).encode("utf-8"))
            return handler.answer(200, [("Content-Type", "application/json")], b"ok")
        failed, answer, _ = self.functions[key].invoke(json.dumps(event).encode("utf-8"))
        response = json.loads(answer)
        if failed or not isinstance(response, dict) or "statusCode" not in response:
            return handler.answer(502, [("Content-Type", "application/json")], b'{"message":"Internal Server Error"}')
        status, headers, content = self.http_response(kind, response)
        return handler.answer(status, headers, content)

    def stream(self, handler, event):
        function = self.functions["stream"]
        with function.lock:
            headers, cold = function.enter()
            stream = self.stream_class()(handler)
            try:
                function.environment.handler(function.environment.parse(json.dumps(event).encode("utf-8")), stream)
            except HandlerError as error:
                stream.fail(error)
            else:
                stream.end()
            function.finish(headers, cold)

    def problems(self, results):
        """What the section did wrong besides its verdicts. Empty is good."""
        found = []
        for key, before, after in self.changes:
            changed = {name for name in set(before) | set(after) if before.get(name) != after.get(name)}
            if key not in ("probe", "rust-probe") or changed - {"BLP_COLD_START"}:
                found.append("changed %s of %s" % (sorted(changed), key))
        for key in ("probe", "rust-probe"):
            if self.functions[key].variables != {} and self.can_restore:
                found.append("left variables on %s" % key)
        used = {operation for operation, _ in self.calls}
        if used - READS - TRAFFIC - CHANGES:
            found.append("used %s" % sorted(used - READS - TRAFFIC - CHANGES))
        if any(options.get("--endpoint-url") != self.endpoint_url for _, options in self.calls):
            found.append("a call without the manifest's endpoint")
        for secret in (ACCOUNT, API_ID, URL_ID, CLIENT, BUCKET, RUN, "arn:", "amazonaws", "on.aws", "://"):
            if secret in results:
                found.append("results.md holds %s" % secret)
        return found


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    cloud = None

    def log_message(self, *_):
        pass

    def serve(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            self.cloud.request(self, self.command, body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    do_GET = do_POST = do_PUT = serve

    def answer_head(self, status, headers):
        self.send_response_only(status)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()

    def answer(self, status, headers, body):
        self.answer_head(status, headers + [("Content-Length", str(len(body)))])
        self.wfile.write(body)
