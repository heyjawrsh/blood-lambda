"""Section `rie`: the Linux bootstrap under AWS's Runtime Interface Emulator.

The emulator is the one built into public.ecr.aws/lambda/provided:al2023. How
to run it and where to post events comes from its README:
https://github.com/aws/aws-lambda-runtime-interface-emulator

Facts marked "observed" are not documented. They were seen by running the
emulator, and `run.sh --prove` fails if they stop being true.
"""

import http.client
import json
import os
import re
import subprocess
import sys
import time
import uuid

from common import (
    CannotRun,
    CheckFailed,
    check_artifact,
    clip,
    expect_equal,
    expect_error_body,
    expect_size_result,
    is_number,
    parse_json,
    run_check,
)

SECTION = "rie"
IMAGE = "public.ecr.aws/lambda/provided:al2023"
PLATFORM = "linux/arm64"
PREFIX = "blood-lambda-check-"
INVOKE_PATH = "/2015-03-31/functions/function/invocations"
FUNCTION_NAME = "probe-function"
TIMEOUT_SECONDS = 15
DOCKER_TIMEOUT = 300  # for one docker command; a busy machine can be slow
COUNT = '{"op":"count"}'
TIMED_OUT = re.compile(rb"^Task timed out after ")


def docker(*arguments, timeout=DOCKER_TIMEOUT):
    try:
        done = subprocess.run(
            ("docker",) + arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            start_new_session=True,  # Ctrl-C must not cut a cleanup short
        )
    except FileNotFoundError:
        raise CannotRun("docker is not on PATH; the rie section needs it")
    except subprocess.TimeoutExpired:
        raise CannotRun("docker %s did not finish within %d seconds" % (arguments[0], timeout))
    output = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode:
        raise CannotRun("docker %s failed: %s" % (arguments[0], clip(output, 600)))
    return output


class Containers:
    """Starts containers and removes every one of them at the end."""

    def __init__(self):
        self.run_id = "%d-%s" % (os.getpid(), uuid.uuid4().hex[:6])
        self.names = []
        self.creating = None

    def create(self, *command):
        """Runs `docker create`. If this is cut short, remove_all waits for it,
        because Docker may still finish the container after its client is gone.
        """
        self.creating = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            output, _ = self.creating.communicate(timeout=DOCKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise CannotRun("docker create did not finish within %d seconds" % DOCKER_TIMEOUT)
        if self.creating.returncode:
            raise CannotRun("docker create failed: %s" % clip(output.decode("utf-8", "replace"), 600))

    def start(self, target, env=None):
        name = "%s%s-%d" % (PREFIX, self.run_id, len(self.names) + 1)
        self.names.append(name)
        settings = {
            # The emulator's README, "How to configure".
            "AWS_LAMBDA_FUNCTION_NAME": FUNCTION_NAME,
            "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": "512",
            "AWS_LAMBDA_FUNCTION_TIMEOUT": str(TIMEOUT_SECONDS),
        }
        settings.update(target.env)
        settings.update(env or {})
        flags = [flag for pair in settings.items() for flag in ("-e", "%s=%s" % pair)]
        # Port 8080 inside, a free port chosen by Docker on 127.0.0.1 outside.
        # The last argument is the handler name the image's entry point needs.
        self.create(
            "docker", "create", "--platform", PLATFORM, "--name", name, "-p", "127.0.0.1::8080",
            *flags, target.image, "probe",
        )
        # runtimes-custom.html, "Entrypoint": an executable file named bootstrap
        # at the root of the deployment package, which is /var/task here.
        for source, destination in target.files:
            docker("cp", os.path.realpath(source), "%s:%s" % (name, destination))
        docker("start", name)
        container = Container(name)
        container.wait_ready()
        return container

    def remove_all(self):
        if self.creating and self.creating.poll() is None:
            try:
                self.creating.communicate(timeout=DOCKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.creating.kill()
                print("docker is stuck; remove %s by hand" % self.names[-1], file=sys.stderr)
        for name in self.names:
            subprocess.run(
                ("docker", "rm", "-f", "-v", name),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )


class Container:
    def __init__(self, name):
        self.name = name
        address = docker("port", name, "8080/tcp").splitlines()[0]
        self.host, _, port = address.rpartition(":")
        self.port = int(port)
        self.sent = 0
        self.timeouts = 0

    def request(self, method, path, body=None, timeout=10):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.request(method, path, body=body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def wait_ready(self):
        """Waits for any HTTP answer. A GET outside the invoke path runs nothing."""
        deadline = time.monotonic() + 30
        while True:
            try:
                self.request("GET", "/", timeout=2)
                return
            except (OSError, http.client.HTTPException) as error:
                if time.monotonic() > deadline:
                    raise CannotRun(
                        "the emulator did not answer on port %d within 30 seconds (%s): %s"
                        % (self.port, error, clip(self.logs(20), 1500))
                    )
                time.sleep(0.05)  # pause between attempts

    def logs(self, lines):
        return docker("logs", "--tail", str(lines), self.name)

    def clock_ms(self):
        """The container's clock, which may differ from the host's."""
        return int(docker("exec", self.name, "date", "+%s%3N"))

    def invoke(self, payload):
        """Posts one event and returns the emulator's status and body."""
        if self.timeouts >= 2:
            raise CheckFailed("skipped, because two earlier invocations timed out")
        label = "payload %s" % (clip(payload, 80) or "(empty)")
        self.sent += 1
        try:
            status, body = self.request(
                "POST", INVOKE_PATH, payload.encode("utf-8"), timeout=TIMEOUT_SECONDS + 15
            )
        except (OSError, http.client.HTTPException) as error:
            self.timeouts += 1
            raise CheckFailed("%s: the emulator gave no answer (%r)" % (label, error))
        if TIMED_OUT.match(body):  # observed text
            self.timeouts += 1
            raise CheckFailed(
                "%s: expected an answer, the emulator said %r. It never accepted a response "
                "or an error for this invocation. Common causes: a wrong path or request id, "
                "a missing Host header, or a payload the probe could not read"
                % (label, body.decode("utf-8", "replace"))
            )
        return status, body

    def success(self, payload):
        status, body = self.invoke(payload)
        label = "payload %s" % clip(payload, 80)
        if status != 200:
            raise CheckFailed(
                "%s: expected HTTP 200 from the emulator, saw %d with body %s%s"
                % (
                    label,
                    status,
                    clip(body.decode("utf-8", "replace")),
                    # Observed: 502 is the answer when the process has gone.
                    ". The probe's process exited" if status == 502 else "",
                )
            )
        return parse_json(body, label)

    def error(self, payload, error_type, **expected):
        # Observed: the emulator answers a function error with HTTP 200 and the
        # probe's error body as it was sent. It drops the error type header.
        body = self.success(payload)
        expect_error_body(body, error_type, "payload %s" % (clip(payload, 80) or "(empty)"), **expected)


def wait_for_log(container, text, times):
    """Waits until a line is in the log often enough. Docker may be late."""
    give_up = time.monotonic() + 5
    while container.logs(400).count(text) < times:
        if time.monotonic() > give_up:
            return False
        time.sleep(0.1)  # pause between attempts
    return True


# Checks against one container, in this order.


def first_invocation(container):
    # Contract, count row: the first invocation gives 1.
    expect_equal({"count": 1}, container.success(COUNT), "count on the first invocation")


def echo(container, raw_value):
    expected = parse_json(raw_value.encode("utf-8"), "the check's own input")
    result = container.success('{"op":"echo","value":%s}' % raw_value)
    expect_equal({"value": expected}, result, "echo of %s" % clip(raw_value, 120))


def echo_values(container):
    for raw in (
        '[1,"two",true,false,null,[],{},[[["deep"]]]]',
        '{"a":{"b":[{"c":null},{"d":[1.5,-2,1e300]}]},"":0}',
        "[9007199254740991,9007199254740993,-9223372036854775808]",
    ):
        echo(container, raw)


def echo_text(container):
    echo(container, '"caf\u00e9 \u65e5\u672c\u8a9e \U0001f680"')
    echo(container, r'"quote \" backslash \\ newline \n \u00e9 \ud83d\ude80"')


def echo_large_payload(container):
    # Observed: the emulator sends payloads above about 2 KB to the probe with
    # chunked transfer encoding. Lambda quotas allow 6 MB.
    for length in (5000, 1000000):
        text = ("0123456789abcdef" * (length // 16 + 1))[:length]
        result = container.success(json.dumps({"op": "echo", "value": text}))
        if result != {"value": text}:
            raise CheckFailed(
                "echo of a %d character string: expected the same string, saw %s"
                % (length, clip(repr(result)))
            )


def context(container):
    before = container.clock_ms()
    body = container.success('{"op":"context"}')
    after = container.clock_ms()
    if not isinstance(body, dict):
        raise CheckFailed("context: expected a JSON object, saw %s" % clip(repr(body)))
    shown = clip(repr(body), 600)

    def expect(condition, what):
        if not condition:
            raise CheckFailed("context: expected %s, saw %s" % (what, shown))

    request_id = body.get("request_id")
    expect(isinstance(request_id, str) and request_id, "a request_id string")
    # Observed: the emulator logs the id of every invocation it starts. Docker
    # may deliver that line a moment later.
    give_up = time.monotonic() + 10
    while True:
        started = re.findall(r"START RequestId: (\S+)", container.logs(200))
        if len(started) >= container.sent or time.monotonic() > give_up:
            break
        time.sleep(0.1)  # pause between attempts
    expect(request_id in started[-1:], "request_id %s from the emulator's log" % started[-1:])
    arn = body.get("function_arn")
    # runtimes-api.html: the header holds the ARN of the invoked function.
    expect(
        isinstance(arn, str) and arn.startswith("arn:aws:lambda:") and arn.endswith(FUNCTION_NAME),
        "a function_arn like arn:aws:lambda:...:%s" % FUNCTION_NAME,
    )
    deadline = body.get("deadline_ms")
    limit = TIMEOUT_SECONDS * 1000
    expect(
        is_number(deadline) and before + limit - 1000 <= deadline <= after + limit + 1000,
        "deadline_ms about %d ms after %d" % (limit, before),
    )
    remaining = body.get("remaining_ms")
    # Contract: above 0, at most the deadline minus the time it was served.
    expect(
        is_number(remaining) and 0 < remaining and deadline - after - 2 <= remaining <= deadline - before + 2,
        "remaining_ms above 0, from %s to %s" % (deadline - after, deadline - before),
    )
    # Observed: the emulator does not send a trace header, so the contract
    # asks for "".
    expect(body.get("trace_id") == "", 'trace_id ""')
    expect(body.get("function_name") == FUNCTION_NAME, "function_name %s" % FUNCTION_NAME)
    expect(is_number(body.get("memory_mb")) and body["memory_mb"] == 512, "memory_mb 512")


def sleep(container):
    began = time.monotonic()
    body = container.success('{"op":"sleep","ms":1000}')
    took = (time.monotonic() - began) * 1000
    expect_equal({"slept": 1000}, body, "sleep")
    # The fake section times this closely. Here Docker adds its own delays.
    if not 900 <= took <= 8000:
        raise CheckFailed("sleep: expected about 1000 ms, it took %d ms" % took)


def size(count):
    def check(container):
        expect_size_result(container.success('{"op":"size","bytes":%d}' % count), count)

    return check


def fail(container):
    message = 'said "no" \\ and \u00e9'
    payload = json.dumps({"op": "fail", "type": "CustomError", "message": message})
    container.error(payload, "CustomError", message=message)


def invalid_event(container):
    for payload in ("this is not json", '{"op":"count"', "[1]", '"count"', "null", "{}", '{"op":5}'):
        container.error(payload, "InvalidEvent")


def unknown_op(container):
    container.error('{"op":"frobnicate"}', "UnknownOp", contains="frobnicate")


def keeps_serving(container):
    # Contract: errors do not end the process, and count covers every
    # invocation. The emulator restarts a function that exits, so a count that
    # is too low means the probe stopped along the way.
    container.error('{"op":"fail","type":"CustomError","message":"again"}', "CustomError")
    for _ in range(2):
        body = container.success(COUNT)
        expect_equal({"count": container.sent}, body, "count after errors, in the same process")


CHECKS = [
    ("first-invocation", first_invocation),
    ("echo-values", echo_values),
    ("echo-text", echo_text),
    ("echo-large-payload", echo_large_payload),
    ("context", context),
    ("sleep", sleep),
    ("size-0", size(0)),
    ("size-1", size(1)),
    ("size-70000", size(70000)),
    ("size-5000000", size(5000000)),
    ("fail", fail),
    ("invalid-event", invalid_event),
    ("unknown-op", unknown_op),
    ("keeps-serving", keeps_serving),
]


def init_failure(container):
    # Contract, "Startup failure". Observed: the emulator starts the function on
    # the first invocation, and answers it with HTTP 502 and the init error body.
    status, body = container.invoke(COUNT)
    shown = clip(body.decode("utf-8", "replace"))
    if status != 502:
        raise CheckFailed(
            "expected HTTP 502 for a function that fails to start, saw %d with body %s" % (status, shown)
        )
    parsed = parse_json(body, "init error body")
    expect_error_body(parsed, "InitFailed", "init error")
    if not parsed["errorMessage"]:
        raise CheckFailed("init error: expected a non-empty errorMessage, saw %s" % shown)


def prepare(image):
    docker("version", "--format", "{{.Server.Version}}", timeout=30)
    try:
        docker("image", "inspect", image)
    except CannotRun:
        docker("pull", "--quiet", "--platform", PLATFORM, image, timeout=600)


def run(target, report, print_logs):
    if target.artifact:
        report(run_check(SECTION, "artifact-format", check_artifact, target.artifact, "linux"))
    prepare(target.image)
    containers = Containers()
    try:
        for checks, env in ((CHECKS, None), ([("init-failure", init_failure)], {"PROBE_INIT_FAIL": "1"})):
            container = containers.start(target, env)
            failed = False
            for name, function in checks:
                result = run_check(SECTION, name, function, container)
                failed = failed or result.status == "FAIL"
                report(result)
            if failed:
                print_logs(container.name, container.logs(60))
    finally:
        containers.remove_all()
