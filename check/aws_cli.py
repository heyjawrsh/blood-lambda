"""Every call the `aws` section makes to AWS, through the AWS CLI.

Nothing here creates, deletes or lists resources. Three kinds of calls exist:

  reads     aws --version, lambda get-function-configuration, logs
            filter-log-events, sqs get-queue-attributes, sqs receive-message
  traffic   lambda invoke, sqs send-message, sqs send-message-batch, sns
            publish, s3api put-object, events put-events
  changes   lambda update-function-configuration, for one variable

The CLI finds its own credentials. This file never looks at them.
"""

import base64
import json
import os
import re
import subprocess

from common import CannotRun

COLD_START = "BLP_COLD_START"  # the one variable the contract lets the check change
CALL_LIMIT = 120  # seconds for one CLI call; no function runs longer than 30


class AwsError(Exception):
    """AWS or the CLI refused a call. It says nothing about the probe."""

    def __init__(self, call, text):
        found = re.search(r"\((\w+)\) when calling", text)
        self.code = found.group(1) if found else ""
        super().__init__("aws %s failed: %s" % (call, " ".join(text.split())[:500] or "no message"))


def run_command(command, environment):
    """Runs one command. Returns (exit status, output, errors) as text."""
    try:
        done = subprocess.run(
            command, env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=CALL_LIMIT
        )
    except FileNotFoundError:
        raise CannotRun("the AWS CLI (aws) is not on PATH")
    except subprocess.TimeoutExpired:
        return 255, "", "no answer within %d seconds" % CALL_LIMIT
    return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")


def check_environment(endpoint):
    """Real AWS in the manifest and an emulator in the environment do not mix."""
    names = sorted(name for name in os.environ if name.startswith("AWS_ENDPOINT_URL") and os.environ[name])
    if endpoint is None and names:
        raise CannotRun(
            "the manifest is for real AWS (endpoint_url is null), but %s is set. Unset it, or use the "
            "manifest of the emulator" % " and ".join(names)
        )


# The report line: configuration-logging and nodejs-logging pages, "REPORT log
# line data fields". Real lines separate fields with tabs, the pages show spaces.
_FIELD = re.compile(r"([A-Z][A-Za-z ]*?): ([0-9]+(?:\.[0-9]+)?) (?:ms|MB)\b")


def read_report(log):
    """The last report line of a log as {field: number}, or None."""
    lines = [line for line in log.splitlines() if line.startswith("REPORT RequestId: ")]
    if not lines:
        return None
    parts = lines[-1].split(None, 3)
    fields = {name: float(value) for name, value in _FIELD.findall(parts[3] if len(parts) > 3 else "")}
    fields["RequestId"] = parts[2]
    return fields


class Invocation:
    """What `lambda invoke --log-type Tail` gave back."""

    def __init__(self, answer, body):
        self.status = answer.get("StatusCode")
        self.function_error = answer.get("FunctionError")
        self.body = body
        self.log = base64.b64decode(answer.get("LogResult") or "").decode("utf-8", "replace")
        self.report = read_report(self.log)

    @property
    def cold(self):
        """True if Lambda says that this call started a new environment."""
        return bool(self.report) and "Init Duration" in self.report


class Aws:
    def __init__(self, region, endpoint, folder, run=run_command):
        self.region = region
        self.endpoint = endpoint
        self.folder = folder  # for payloads and answers, removed by the caller
        self.run = run
        self.environment = dict(os.environ, AWS_PAGER="", AWS_CLI_AUTO_PROMPT="off")
        if endpoint is None:
            # An endpoint_url in the user's AWS config file must not count either.
            self.environment["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"

    def call(self, service, operation, *arguments):
        command = ["aws", service, operation, "--region", self.region, "--output", "json"]
        if self.endpoint:
            # Always as an option. CLI v1 ignores AWS_ENDPOINT_URL for SQS.
            command += ["--endpoint-url", self.endpoint]
        status, output, errors = self.run(command + list(arguments), self.environment)
        if status:
            raise AwsError("%s %s" % (service, operation), errors or output)
        if not output.strip():
            return {}
        try:
            return json.loads(output)
        except ValueError:
            raise AwsError("%s %s" % (service, operation), "the answer is not JSON")

    def path(self, name, content=None):
        path = os.path.join(self.folder, name)
        if content is not None:
            with open(path, "wb") as handle:
                handle.write(content)
        return path

    def json_file(self, name, value):
        return "file://" + self.path(name, json.dumps(value).encode("ascii"))

    # Reads

    def version(self):
        status, output, errors = self.run(["aws", "--version"], self.environment)
        if status:
            raise CannotRun("aws --version failed: %s" % errors.strip()[:200])
        return (output or errors).split(" ")[0].strip()

    def configuration(self, function):
        return self.call("lambda", "get-function-configuration", "--function-name", function)

    def log_events(self, group, since_ms):
        """Log events that hold a raw event. The CLI follows the pages itself."""
        try:
            answer = self.call(
                "logs", "filter-log-events", "--log-group-name", group, "--start-time", str(since_ms),
                "--filter-pattern", '"RAW_EVENT"',
            )
        except AwsError as error:
            if error.code == "ResourceNotFoundException":
                return []  # Lambda makes the group with the first log line
            raise
        return [event.get("message", "") for event in answer.get("events", [])]

    def queue(self, url):
        names = (
            "VisibilityTimeout", "RedrivePolicy", "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible", "ApproximateNumberOfMessagesDelayed",
        )
        return self.call("sqs", "get-queue-attributes", "--queue-url", url, "--attribute-names", *names).get(
            "Attributes", {}
        )

    def receive(self, url):
        """Reads up to 10 messages and leaves them there. SQS hides them for a while."""
        return self.call(
            "sqs", "receive-message", "--queue-url", url, "--max-number-of-messages", "10",
            "--wait-time-seconds", "5", "--message-attribute-names", "All",
        ).get("Messages", [])

    # Traffic

    def invoke(self, function, payload):
        given, taken = self.path("payload.json", payload), self.path("answer.json", b"")
        answer = self.call(
            "lambda", "invoke", "--function-name", function, "--log-type", "Tail",
            "--payload", "fileb://" + given, taken,
        )
        with open(taken, "rb") as handle:
            return Invocation(answer, handle.read())

    def send_message(self, url, body, attributes):
        self.call(
            "sqs", "send-message", "--queue-url", url, "--message-body", body,
            "--message-attributes", self.json_file("attributes.json", attributes),
        )

    def send_batch(self, url, entries):
        answer = self.call(
            "sqs", "send-message-batch", "--queue-url", url, "--entries", self.json_file("entries.json", entries)
        )
        if answer.get("Failed"):
            raise AwsError("sqs send-message-batch", "%d of %d messages refused" % (len(answer["Failed"]), len(entries)))

    def publish(self, topic, subject, message, attributes):
        self.call(
            "sns", "publish", "--topic-arn", topic, "--subject", subject, "--message", message,
            "--message-attributes", self.json_file("attributes.json", attributes),
        )

    def put_object(self, bucket, key, content):
        self.call("s3api", "put-object", "--bucket", bucket, "--key", key, "--body", self.path("object.txt", content))

    def put_event(self, bus, source, kind, detail):
        entry = {"EventBusName": bus, "Source": source, "DetailType": kind, "Detail": detail}
        answer = self.call("events", "put-events", "--entries", self.json_file("events.json", [entry]))
        if answer.get("FailedEntryCount"):
            raise AwsError("events put-events", "the event was refused: %s" % answer.get("Entries"))

    # Changes

    def set_variables(self, function, variables):
        """Replaces the variables. The caller changes COLD_START and nothing else."""
        self.call(
            "lambda", "update-function-configuration", "--function-name", function,
            "--environment", self.json_file("environment.json", {"Variables": variables}),
        )
