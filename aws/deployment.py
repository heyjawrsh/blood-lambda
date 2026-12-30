"""Behind deploy.sh and teardown.sh. It drives the AWS CLI and never touches a credential itself.

The manifest, aws/out/deployment.json, is what makes teardown safe. Each resource goes into it before the
call that creates it, so a deploy that dies at any point has already written down whatever it may have made.
Teardown deletes those exact names, in the account, region and endpoint the manifest was written for.

A rehearsal against an emulator is asked for with --endpoint-url, never by the environment: some versions of
the CLI ignore AWS_ENDPOINT_URL for some services, and would take the call to AWS instead.
"""

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "aws", "out")
MANIFEST = os.path.join(OUT, "deployment.json")
DIST = os.path.join(ROOT, "dist", "linux-arm64")
PROJECT = "blood-lambda-probe"

# Target: the binary, its environment, and its triggers.
TARGETS = {
    "probe": ("bootstrap", {}, []),
    "rust-probe": ("rust-bootstrap", {}, []),
    "raw": ("rust-bootstrap", {"PROBE_RAW": "1"}, ["sqs", "sns", "s3", "eventbridge", "function-url", "http-api", "rest-api"]),
    "events-sqs": ("events-bootstrap", {"PROBE_EVENT": "sqs"}, []),
    "events-sns": ("events-bootstrap", {"PROBE_EVENT": "sns"}, []),
    "events-s3": ("events-bootstrap", {"PROBE_EVENT": "s3"}, []),
    "events-eventbridge": ("events-bootstrap", {"PROBE_EVENT": "eventbridge"}, []),
    "events-sqs-batch": ("events-bootstrap", {"PROBE_EVENT": "sqs_batch"}, ["sqs"]),
    "events-url": ("events-bootstrap", {"PROBE_EVENT": "function_url"}, ["function-url"]),
    "events-http": ("events-bootstrap", {"PROBE_EVENT": "apigw_http"}, ["http-api"]),
    "events-rest": ("events-bootstrap", {"PROBE_EVENT": "apigw_rest"}, ["rest-api"]),
    "stream": ("stream-bootstrap", {}, ["function-url"]),
}
WIRING = ["sqs", "sns", "s3", "eventbridge", "function-url", "http-api", "rest-api"]
ROUTES = {"raw": "raw", "events-http": "typed", "events-rest": "typed"}
PUBLIC = ["function-url", "http-api", "rest-api"]
# How many copies of a function the internet can keep busy at once.
CAP = 5

# The order teardown works in: what the internet can reach, then what calls the functions, then the rest.
DELETE_ORDER = ["function-url", "http-api", "rest-api", "event-source-mapping", "event-rule", "sns-topic", "s3-bucket",
                "lambda-function", "sqs-queue", "log-group", "iam-role"]


class Stop(Exception):
    """A problem to show the person, without a traceback."""


class AwsError(Exception):
    def __init__(self, call, text):
        super().__init__("%s failed:\n%s" % (call, text.strip()))
        found = re.search(r"\(([\w.]+)\) when calling", text)
        self.code = found.group(1) if found else ""
        self.text = text


class Interrupted(Stop):
    pass


class Unreachable(Stop):
    """The emulator did not answer."""


class Aws:
    """The one way to the AWS CLI. Every command goes through `run`."""

    def __init__(self, region, endpoint=None, read_only=False, lock=None):
        self.region, self.endpoint, self.read_only, self.lock, self.stopped = region, endpoint, read_only, lock, None
        redirects = sorted(name for name in os.environ if name.startswith("AWS_ENDPOINT_URL") and os.environ[name])
        if not endpoint and redirects:
            raise Stop("%s is set, and a real run must not be sent anywhere else. Unset it. To rehearse against an emulator, "
                       "use deploy.sh --endpoint-url" % " and ".join(redirects))
        self.env = {name: value for name, value in os.environ.items() if not name.startswith("AWS_ENDPOINT_URL")}
        # AwsError reads the plain error format, whatever the person's own settings choose.
        self.env.update(AWS_RETRY_MODE="standard", AWS_MAX_ATTEMPTS="6", AWS_CLI_ERROR_FORMAT="legacy")
        if endpoint:
            # A rehearsal never holds a login, so a call that strayed to AWS would be refused.
            for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_ROLE_ARN",
                         "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI"):
                self.env.pop(name, None)
            self.env.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_CONFIG_FILE=os.devnull,
                            AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true")
        else:
            self.env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
        version = self.run(["--version"])
        if not (version.stdout + version.stderr).startswith("aws-cli/2."):
            raise Stop("this needs version 2 of the AWS CLI, and found %s" % ((version.stdout + version.stderr).strip() or "none that runs"))

    def run(self, arguments):
        """Starts the CLI. Nothing else in these scripts does."""
        command = ["aws"] + arguments + (["--endpoint-url", self.endpoint] if self.endpoint else [])
        # Its own session keeps Ctrl-C away from it. Holding the lock makes teardown wait for it, even if
        # this process is killed.
        return subprocess.run(command, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, start_new_session=True, pass_fds=[self.lock] if self.lock else [])

    def knows(self, service, operation, field):
        """Whether this CLI has an option. This asks the CLI itself and sends nothing."""
        return field in self.run([service, operation, "--generate-cli-skeleton"]).stdout

    def finish_each_call(self):
        """From here a signal waits for the call in progress, so that its result is recorded."""
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            signal.signal(getattr(signal, name), lambda number, _: self.stop(number))

    def stop(self, number):
        self.stopped = signal.Signals(number).name
        print("\n%s: stopping after the call in progress" % self.stopped, file=sys.stderr, flush=True)

    def check_stopped(self):
        if self.stopped:
            raise Interrupted("stopped by %s" % self.stopped)

    def __call__(self, service, operation, *args, **options):
        """`gone` lists error codes that mean there is nothing there: the answer is then None."""
        self.check_stopped()
        gone = options.get("gone", ())
        call = "%s %s" % (service, operation)
        if self.read_only and not operation.startswith(("get-", "list-", "describe-")):
            raise AssertionError("a plan must not call " + call)
        done = self.run([service, operation, "--region", self.region, "--output", "json", "--no-cli-pager", "--no-cli-auto-prompt",
                         "--cli-connect-timeout", "20", "--cli-read-timeout", "90"] + list(args))
        if done.returncode == 0:
            return json.loads(done.stdout) if done.stdout.strip() else {}
        error = AwsError(call, done.stderr)
        if error.code in gone:
            return None
        if self.endpoint and not error.code and re.search(r"[Cc]ould not connect|[Cc]onnection was closed|timeout on endpoint|[Cc]onnection reset", error.text):
            raise Unreachable("the emulator at %s does not answer" % self.endpoint)
        raise error

    def pause(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.check_stopped()
            time.sleep(0.2)

    def patiently(self, message, *args):
        """Repeats a call that AWS refuses with `message` until permissions made moments ago take effect."""
        end = time.time() + 120
        while True:
            try:
                return self(*args)
            except AwsError as error:
                if not re.search(message, error.text) or time.time() > end:
                    raise
            self.pause(3)


def main():
    parser = argparse.ArgumentParser(prog="aws/%s.sh" % (sys.argv[1] if len(sys.argv) > 1 else ""))
    commands = parser.add_subparsers(dest="command")
    commands.required = True
    deploy_parser = commands.add_parser("deploy", prog="aws/deploy.sh", description="Creates the probe functions and their triggers.")
    deploy_parser.add_argument("--plan", action="store_true", help="list what would be created, and change nothing")
    deploy_parser.add_argument("--yes", action="store_true", help="do not ask before creating; only with --endpoint-url")
    deploy_parser.add_argument("--endpoint-url", metavar="URL", type=emulator, help="rehearse against the emulator at this address, with dummy keys")
    deploy_parser.add_argument("--only", metavar="KEYS", help="deploy only these targets: " + ", ".join(TARGETS))
    deploy_parser.add_argument("--skip", metavar="KEYS", help="leave out these targets, or these triggers everywhere: " + ", ".join(WIRING))
    commands.add_parser("teardown", prog="aws/teardown.sh", description="Deletes what aws/deploy.sh created.")
    args = parser.parse_args()
    try:
        deploy(args) if args.command == "deploy" else teardown()
    except (Stop, AwsError) as error:
        again = ". Run it again to finish" if args.command == "teardown" and isinstance(error, Interrupted) else ""
        sys.exit("aws/%s.sh: %s%s" % (args.command, error, again))
    except KeyboardInterrupt:
        sys.exit("\naws/%s.sh: stopped before changing anything" % args.command)


def emulator(url):
    """The address, if it can only be an emulator: this machine, a private network, or a container's name."""
    refusal = argparse.ArgumentTypeError("%r is not the address of an emulator, such as http://127.0.0.1:4566" % url)
    try:
        parts = urllib.parse.urlsplit(url)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        raise refusal
    if parts.scheme not in ("http", "https") or "@" in parts.netloc or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise refusal
    try:
        address = ipaddress.IPv4Address(host)
        local = any(address in ipaddress.IPv4Network(net) for net in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    except ValueError:
        # A name must start with a letter: a bare number is another way to write any address.
        local = re.match(r"^[a-z][a-z0-9_-]*$", host) or re.match(r"^[a-z0-9.-]+\.localhost\.localstack\.cloud$", host)
    if not local:
        raise refusal
    return "%s://%s%s" % (parts.scheme, host, ":%d" % port if port else "")


# ---- Shared ----

def need_tools(*tools):
    for tool in tools:
        if not shutil.which(tool):
            raise Stop("%s is not installed" % tool)


def lock():
    """Held until this process and any AWS call it started have ended."""
    os.makedirs(OUT, exist_ok=True)
    handle = os.open(os.path.join(OUT, ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    end = time.time() + 120
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except OSError:
            if time.time() > end:
                raise Stop("another deploy or teardown is still running")
            time.sleep(0.5)


def save(manifest):
    handle, path = tempfile.mkstemp(dir=OUT)
    with os.fdopen(handle, "w") as out:
        json.dump(manifest, out, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(path, MANIFEST)


def load():
    try:
        with open(MANIFEST) as source:
            return json.load(source)
    except FileNotFoundError:
        return None


def live(manifest):
    return [r for r in manifest["resources"] if r["type"] in DELETE_ORDER and r["state"] in ("creating", "created")]


def emulator_gone():
    """Only for a manifest whose endpoint is an emulator's."""
    return ("If that emulator no longer exists, neither does anything it held, and you can remove %s. That is safe only because "
            "this manifest is for an emulator" % MANIFEST)


def listed(aws, kind, prefix):
    """Every (name, id) of this kind whose name begins with `prefix`. This only reads, and asks the CLI for
    names and ids alone: the full lists hold other functions' environment variables and other policies."""
    if kind == "lambda-function":
        found = [(name, name) for name in aws("lambda", "list-functions", "--query", "Functions[].FunctionName") or []]
    elif kind == "event-source-mapping":
        rows = aws("lambda", "list-event-source-mappings", "--query", "EventSourceMappings[].[FunctionArn,UUID]") or []
        found = [((arn or "").split(":function:")[-1].split(":")[0], uuid) for arn, uuid in rows]
    elif kind == "function-url":
        found = [(name, name) for name, _ in listed(aws, "lambda-function", prefix)
                 if aws("lambda", "list-function-url-configs", "--function-name", name, "--query", "FunctionUrlConfigs[].FunctionUrl",
                        gone=["ResourceNotFoundException"])]
    elif kind == "log-group":
        path = "/aws/lambda/"
        names = aws("logs", "describe-log-groups", "--log-group-name-prefix", path + prefix, "--query", "logGroups[].logGroupName") or []
        return [(name, name) for name in names if name.startswith(path + prefix)]
    elif kind == "sqs-queue":
        found = [(url.rsplit("/", 1)[-1], url) for url in aws("sqs", "list-queues", "--queue-name-prefix", prefix, "--query", "QueueUrls") or []]
    elif kind == "sns-topic":
        found = [(arn.rsplit(":", 1)[-1], arn) for arn in aws("sns", "list-topics", "--query", "Topics[].TopicArn") or []]
    elif kind == "s3-bucket":
        found = [(name, name) for name in aws("s3api", "list-buckets", "--query", "Buckets[].Name") or []]
    elif kind == "event-rule":
        found = [(name, name) for name in aws("events", "list-rules", "--name-prefix", prefix, "--query", "Rules[].Name") or []]
    elif kind == "rest-api":
        found = aws("apigateway", "get-rest-apis", "--query", "items[].[name,id]") or []
    elif kind == "http-api":
        found = aws("apigatewayv2", "get-apis", "--query", "Items[].[Name,ApiId]") or []
    elif kind == "iam-role":
        found = [(name, name) for name in aws("iam", "list-roles", "--query", "Roles[].RoleName") or []]
    return [(name, identity) for name, identity in found if name.startswith(prefix)]


# ---- Deploy ----

class Deployment:
    def __init__(self, aws, caller, keys, skipped):
        self.aws, self.keys = aws, keys
        self.account, self.partition = caller["Account"], caller["Arn"].split(":")[1]
        self.region, self.endpoint = aws.region, aws.endpoint
        self.run = secrets.token_hex(4)
        self.prefix = "blp-" + self.run
        self.wiring = {key: [w for w in TARGETS[key][2] if w not in skipped] for key in keys}
        self.capped = [key for key in keys if any(w in PUBLIC for w in self.wiring[key])]
        self.source = self.prefix + ".probe"
        self.manifest = {"version": 1, "run": self.run, "region": self.region, "endpoint_url": self.endpoint,
                         "targets": {}, "artifacts": {},
                         "resources": [{"type": "deployment", "account": self.account}]}
        self.steps = []
        self.plan()

    def name(self, key):
        return "%s-%s" % (self.prefix, key)

    def arn(self, service, rest):
        return "arn:%s:%s:%s:%s:%s" % (self.partition, service, self.region, self.account, rest)

    def function_arn(self, key):
        return self.arn("lambda", "function:" + self.name(key))

    def using(self, wiring):
        return [key for key in self.keys if wiring in self.wiring[key]]

    def plan(self):
        """The plan and the deploy are the same list, so they can't disagree."""
        self.queues = [self.name(key) for key in self.using("sqs")]
        step = self.steps.append
        reads = " and reads from %s" % " and ".join(self.queues) if self.queues else ""
        step(("iam-role", self.name("role"), "trusted by Lambda only; writes its own logs%s" % reads, self.make_role))
        for key in self.keys:
            step(("log-group", "/aws/lambda/" + self.name(key), "", self.make_log_group))
        for key in self.keys:
            binary, variables, _ = TARGETS[key]
            text = "provided.al2023, arm64, 128 MB, 30 s, %s" % binary
            text += "".join(", %s=%s" % pair for pair in variables.items())
            text += ", at most %d at once" % CAP if key in self.capped else ""
            step(("lambda-function", self.name(key), text, lambda record, key=key: self.make_function(record, key)))
        for key in self.using("sqs"):
            batch = key == "events-sqs-batch"
            if batch:
                step(("sqs-queue", self.name(key) + "-dlq", "dead-letter queue", lambda record: self.make_queue(record, "events-sqs-batch", "dlq_url")))
            text = "visibility timeout 30 s" + (", to the dead-letter queue after 3 receives" if batch else "")
            step(("sqs-queue", self.name(key), text, lambda record, key=key: self.make_queue(record, key, "queue_url")))
            text = "from the queue of the same name" + (", partial batch responses, maximum concurrency 2" if batch else "")
            step(("event-source-mapping", self.name(key), text, lambda record, key=key: self.make_mapping(record, key)))
        for key in self.using("sns"):
            step(("sns-topic", self.name(key), "with a subscription for the function", lambda record, key=key: self.make_topic(record, key)))
        for key in self.using("s3"):
            step(("s3-bucket", self.name(key), "private; object created events go to the function", lambda record, key=key: self.make_bucket(record, key)))
        for key in self.using("eventbridge"):
            step(("event-rule", self.name(key), "on the default bus, for the source %s only" % self.source, lambda record, key=key: self.make_rule(record, key)))
        for key in self.using("function-url"):
            text = "PUBLIC, " + ("streamed" if key == "stream" else "buffered")
            step(("function-url", self.name(key), text, lambda record, key=key: self.make_url(record, key)))
        for wiring, make in (("http-api", self.make_http_api), ("rest-api", self.make_rest_api)):
            if self.using(wiring):
                routes = " and ".join("/%s to %s" % (ROUTES[key], self.name(key)) for key in self.using(wiring))
                step((wiring, self.name(wiring), "PUBLIC, " + routes, make))

    def show(self):
        print("Account   %s\nRegion    %s\nEndpoint  %s\nRun       %s\n" % (self.account, self.region, (self.endpoint + " (rehearsal)") if self.endpoint else "AWS", self.run))
        print("%d resources, each tagged project=%s and run=%s where AWS allows a tag:\n" % (len(self.steps), PROJECT, self.run))
        for kind, name, text, _ in self.steps:
            print("  %-21s %-45s %s" % (kind, name, text))
        if self.capped:
            print("\nPUBLIC endpoints have no login. Until you run aws/teardown.sh, anyone with an address can call it at your cost:\n"
                  "ask for large streamed answers, send large bodies that are written to the log, and keep calling. The limit of\n"
                  "%d running at once for each function bounds what that can cost. To hold it, the functions behind these\n"
                  "endpoints (%s) reserve %d of this account's concurrent executions while deployed.\n"
                  "If the account's limit is too low for that, the deploy says so and carries on without it." % (CAP, ", ".join(self.capped), CAP * len(self.capped)))
        added = []
        if any(TARGETS[key][1] for key in self.keys):
            added.append("the free KMS key aws/lambda, which encrypts function settings")
        if self.using("http-api") or self.using("rest-api"):
            added.append("the role AWSServiceRoleForAPIGateway, which API Gateway makes with the first API")
        if added:
            print("\nAWS itself may add these to an account that lacks them. They are shared by the whole account, so teardown\nleaves them alone:")
            for line in added:
                print("  " + line)
        print(flush=True)

    def tags(self, style):
        pairs = [("project", PROJECT), ("run", self.run)]
        if style == "map":
            return [",".join("%s=%s" % pair for pair in pairs)]
        return ["Key=%s,Value=%s" % pair for pair in pairs]

    def create(self):
        for number, (kind, name, _, make) in enumerate(self.steps, 1):
            self.aws.check_stopped()
            print("[%d/%d] %s %s" % (number, len(self.steps), kind, name), flush=True)
            record = {"type": kind, "name": name, "state": "creating"}
            self.manifest["resources"].append(record)
            save(self.manifest)
            make(record)
            record["state"] = "created"
            save(self.manifest)

    def note(self, record, **details):
        """Writes down an identifier as soon as AWS gives it."""
        record.update(details)
        save(self.manifest)

    def target(self, key, **fields):
        self.manifest["targets"].setdefault(key, {}).update(fields)

    def package(self, folder):
        """Zips each binary once, before anything is created."""
        self.zips = {}
        for key in self.keys:
            binary = TARGETS[key][0]
            path = os.path.join(DIST, binary)
            if binary not in self.zips:
                inside = os.path.join(folder, binary)
                os.mkdir(inside)
                shutil.copyfile(path, os.path.join(inside, "bootstrap"))
                os.chmod(os.path.join(inside, "bootstrap"), 0o755)
                self.zips[binary] = inside + ".zip"
                subprocess.run(["zip", "-q", "-X", self.zips[binary], "bootstrap"], cwd=inside, check=True)
            with open(path, "rb") as source:
                digest = hashlib.sha256(source.read()).hexdigest()
            self.manifest["artifacts"][key] = {"binary_bytes": os.path.getsize(path), "zip_bytes": os.path.getsize(self.zips[binary]), "sha256": digest}

    def allow(self, key, statement, principal, *condition):
        self.aws("lambda", "add-permission", "--function-name", self.name(key), "--statement-id", statement, "--principal", principal, *condition)

    def allow_service(self, key, service, source_arn, *more, statement=None):
        self.allow(key, statement or service, service + ".amazonaws.com", "--action", "lambda:InvokeFunction", "--source-arn", source_arn, *more)

    def make_role(self, record):
        name = record["name"]
        trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]}
        # The log groups are made here, so the role can't bring one back after teardown.
        rules = [{"Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                  "Resource": self.arn("logs", "log-group:/aws/lambda/%s-*" % self.prefix)}]
        if self.queues:
            rules.append({"Effect": "Allow", "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"],
                          "Resource": [self.arn("sqs", queue) for queue in self.queues]})
        made = self.aws("iam", "create-role", "--role-name", name, "--assume-role-policy-document", json.dumps(trust), "--tags", *self.tags("list"))
        self.role_arn = made["Role"]["Arn"]
        self.aws("iam", "put-role-policy", "--role-name", name, "--policy-name", "probe", "--policy-document",
                 json.dumps({"Version": "2012-10-17", "Statement": rules}))

    def make_log_group(self, record):
        self.aws("logs", "create-log-group", "--log-group-name", record["name"], "--tags", *self.tags("map"))

    def make_function(self, record, key):
        binary, variables, _ = TARGETS[key]
        name = record["name"]
        more = ["--environment", json.dumps({"Variables": variables})] if variables else []
        self.aws.patiently(r"cannot be assumed by Lambda|KMS key is invalid for CreateGrant", "lambda", "create-function", "--function-name", name, "--runtime", "provided.al2023",
                           "--architectures", "arm64", "--handler", "bootstrap", "--memory-size", "128", "--timeout", "30", "--role", self.role_arn,
                           "--zip-file", "fileb://" + self.zips[binary], "--tags", *(self.tags("map") + more))
        end = time.time() + 120
        while True:
            state = self.aws("lambda", "get-function-configuration", "--function-name", name, "--query",
                             "{State: State, StateReason: StateReason, LastUpdateStatus: LastUpdateStatus}")
            if state.get("State") == "Active" and state.get("LastUpdateStatus") != "InProgress":
                break
            if state.get("State") == "Failed" or time.time() > end:
                raise Stop("%s did not become active: %s" % (name, state.get("StateReason") or state.get("State")))
            self.aws.pause(1)
        if key in self.capped:
            try:
                self.aws("lambda", "put-function-concurrency", "--function-name", name, "--reserved-concurrent-executions", str(CAP))
            except AwsError as error:
                # An account must keep 100 unreserved, so one with a low limit can't reserve any.
                print("WARNING: %s has no limit on how many copies run at once, because AWS refused to reserve %d (%s). Its public\n"
                      "address is open to as many calls as the account allows." % (name, CAP, error.code or "no reason given"), file=sys.stderr, flush=True)
        self.target(key, function=name)

    def make_queue(self, record, key, field):
        settings = {"VisibilityTimeout": "30"}
        if key == "events-sqs-batch" and field == "queue_url":
            settings["RedrivePolicy"] = json.dumps({"deadLetterTargetArn": self.arn("sqs", record["name"] + "-dlq"), "maxReceiveCount": "3"})
        made = self.aws("sqs", "create-queue", "--queue-name", record["name"], "--attributes", json.dumps(settings), "--tags", *self.tags("map"))
        self.note(record, url=made["QueueUrl"])
        self.target(key, **{field: made["QueueUrl"]})

    def make_mapping(self, record, key):
        more = ["--function-response-types", "ReportBatchItemFailures", "--scaling-config", "MaximumConcurrency=2"] if key == "events-sqs-batch" else []
        made = self.aws.patiently(r"does not have permissions to call", "lambda", "create-event-source-mapping", "--function-name", self.name(key),
                                  "--event-source-arn", self.arn("sqs", self.name(key)), "--tags", *(self.tags("map") + more))
        self.note(record, ids=[made["UUID"]])
        end = time.time() + 180
        while self.aws("lambda", "get-event-source-mapping", "--uuid", made["UUID"]).get("State") != "Enabled":
            if time.time() > end:
                raise Stop("the queue trigger of %s did not become enabled" % self.name(key))
            self.aws.pause(2)

    def make_topic(self, record, key):
        arn = self.aws("sns", "create-topic", "--name", record["name"], "--tags", *self.tags("list"))["TopicArn"]
        self.note(record, arn=arn)
        self.allow_service(key, "sns", arn)
        self.aws("sns", "subscribe", "--topic-arn", arn, "--protocol", "lambda", "--notification-endpoint", self.function_arn(key))
        self.target(key, topic_arn=arn)

    def make_bucket(self, record, key):
        bucket = record["name"]
        # us-east-1 is the one region S3 does not accept as a location.
        place = [] if self.region == "us-east-1" else ["--create-bucket-configuration", "LocationConstraint=" + self.region]
        try:
            self.aws("s3api", "create-bucket", "--bucket", bucket, *place)
        except AwsError as error:
            if error.code == "BucketAlreadyExists":
                # Someone else's bucket. It must not stay on the list of things to delete.
                self.manifest["resources"].remove(record)
                save(self.manifest)
            raise
        owned = ["--bucket", bucket, "--expected-bucket-owner", self.account]
        tags = {"TagSet": [{"Key": "project", "Value": PROJECT}, {"Key": "run", "Value": self.run}]}
        self.aws("s3api", "put-bucket-tagging", *(owned + ["--tagging", json.dumps(tags)]))
        self.allow_service(key, "s3", "arn:%s:s3:::%s" % (self.partition, bucket), "--source-account", self.account)
        events = {"LambdaFunctionConfigurations": [{"Id": self.prefix, "LambdaFunctionArn": self.function_arn(key), "Events": ["s3:ObjectCreated:*"]}]}
        self.aws.patiently(r"Unable to validate the following destination", "s3api", "put-bucket-notification-configuration",
                           *(owned + ["--notification-configuration", json.dumps(events)]))
        self.target(key, bucket=bucket)

    def make_rule(self, record, key):
        name = record["name"]
        rule = self.aws("events", "put-rule", "--name", name, "--event-pattern", json.dumps({"source": [self.source]}), "--tags", *self.tags("list"))
        self.allow_service(key, "events", rule["RuleArn"])
        done = self.aws("events", "put-targets", "--rule", name, "--targets", json.dumps([{"Id": "probe", "Arn": self.function_arn(key)}]))
        if done.get("FailedEntryCount"):
            raise Stop("EventBridge refused the target: %s" % done.get("FailedEntries"))
        self.target(key, event_source=self.source, event_bus="default")

    def make_url(self, record, key):
        name = record["name"]
        made = self.aws("lambda", "create-function-url-config", "--function-name", name, "--auth-type", "NONE",
                        "--invoke-mode", "RESPONSE_STREAM" if key == "stream" else "BUFFERED")
        # A public URL needs both. With only the first, every request gets a 403.
        self.allow(key, "url", "*", "--action", "lambda:InvokeFunctionUrl", "--function-url-auth-type", "NONE")
        self.allow(key, "url-invoke", "*", "--action", "lambda:InvokeFunction", "--invoked-via-function-url")
        self.target(key, function_url=made["FunctionUrl"])

    def make_http_api(self, record):
        api = self.aws("apigatewayv2", "create-api", "--name", record["name"], "--protocol-type", "HTTP", "--tags", *self.tags("map"))
        self.note(record, ids=[api["ApiId"]])
        for key in self.using("http-api"):
            self.allow_service(key, "apigateway", self.arn("execute-api", api["ApiId"] + "/*"), statement="http-api")
            made = self.aws("apigatewayv2", "create-integration", "--api-id", api["ApiId"], "--integration-type", "AWS_PROXY",
                            "--integration-uri", self.function_arn(key), "--payload-format-version", "2.0")
            for path in ("/" + ROUTES[key], "/%s/{proxy+}" % ROUTES[key]):
                self.aws("apigatewayv2", "create-route", "--api-id", api["ApiId"], "--route-key", "ANY " + path,
                         "--target", "integrations/" + made["IntegrationId"])
            self.target(key, http_api_url="%s/%s" % (api["ApiEndpoint"], ROUTES[key]))
        self.aws("apigatewayv2", "create-stage", "--api-id", api["ApiId"], "--stage-name", "$default", "--auto-deploy", "--tags", *self.tags("map"))

    def make_rest_api(self, record):
        api = self.aws("apigateway", "create-rest-api", "--name", record["name"], "--endpoint-configuration", "types=REGIONAL", "--tags", *self.tags("map"))["id"]
        self.note(record, ids=[api])
        on = ["--rest-api-id", api]
        root = self.aws("apigateway", "get-resources", *on)["items"][0]["id"]
        for key in self.using("rest-api"):
            self.allow_service(key, "apigateway", self.arn("execute-api", api + "/*"), statement="rest-api")
            uri = "arn:%s:apigateway:%s:lambda:path/2015-03-31/functions/%s/invocations" % (self.partition, self.region, self.function_arn(key))
            parent = root
            for part in (ROUTES[key], "{proxy+}"):
                parent = self.aws("apigateway", "create-resource", *(on + ["--parent-id", parent, "--path-part", part]))["id"]
                method = on + ["--resource-id", parent, "--http-method", "ANY"]
                self.aws("apigateway", "put-method", *(method + ["--authorization-type", "NONE"]))
                self.aws("apigateway", "put-integration", *(method + ["--type", "AWS_PROXY", "--integration-http-method", "POST", "--uri", uri]))
        deployment = self.aws("apigateway", "create-deployment", *on)["id"]
        self.aws("apigateway", "create-stage", *(on + ["--stage-name", "prod", "--deployment-id", deployment, "--tags"] + self.tags("map")))
        base = "https://%s.execute-api.%s.amazonaws.com/prod" % (api, self.region)
        if self.endpoint:
            base = "%s/restapis/%s/prod/_user_request_" % (self.endpoint, api)
        for key in self.using("rest-api"):
            self.target(key, rest_api_url="%s/%s" % (base, ROUTES[key]))


def chosen(args):
    def split(text):
        return [part.strip() for part in (text or "").split(",") if part.strip()]
    only, skip = split(args.only), split(args.skip)
    for key in only:
        if key not in TARGETS:
            raise Stop("--only: there is no target %r. The targets are %s" % (key, ", ".join(TARGETS)))
    for key in skip:
        if key not in TARGETS and key not in WIRING:
            raise Stop("--skip: %r is neither a target (%s) nor a trigger (%s)" % (key, ", ".join(TARGETS), ", ".join(WIRING)))
    if args.only is not None and not only:
        raise Stop("--only needs at least one target")
    keys = [key for key in TARGETS if (not only or key in only) and key not in skip]
    if not keys:
        raise Stop("nothing is left to deploy")
    return keys, skip


def check_binaries(keys):
    for binary in sorted({TARGETS[key][0] for key in keys}):
        path = os.path.join(DIST, binary)
        try:
            with open(path, "rb") as source:
                head = source.read(20)
        except FileNotFoundError:
            raise Stop("dist/linux-arm64/%s is missing. Build it first; the README says how" % binary)
        if head[:5] != b"\x7fELF\x02" or head[18:20] != b"\xb7\x00":
            raise Stop("dist/linux-arm64/%s is not a Linux arm64 executable" % binary)


def deploy(args):
    keys, skipped = chosen(args)
    if args.yes and not args.endpoint_url:
        raise Stop("--yes is for rehearsals, so it needs --endpoint-url. A real deploy asks first")
    region = os.environ.get("AWS_REGION")
    if not region:
        raise Stop("set AWS_REGION to the region to use, such as us-east-1")
    need_tools("aws", "zip")
    check_binaries(keys)
    if args.plan:
        aws = Aws(region, args.endpoint_url, read_only=True)
        Deployment(aws, aws("sts", "get-caller-identity"), keys, skipped).show()
        print("This was only the plan. Nothing was changed. A real deploy picks a new run id.")
        return

    held = lock()
    old = load()
    if old and live(old):
        raise Stop("run %s is still deployed. Run aws/teardown.sh first%s" % (old["run"], ". " + emulator_gone() if old["endpoint_url"] else ""))
    aws = Aws(region, args.endpoint_url, lock=held)
    # An older CLI does not know the flag that public function URLs have needed since October 2025.
    urls = any("function-url" in TARGETS[key][2] for key in keys) and "function-url" not in skipped
    if urls and not aws.knows("lambda", "add-permission", "InvokedViaFunctionUrl"):
        raise Stop("this AWS CLI is too old to make a public function URL. Install the current version 2")
    plan = Deployment(aws, aws("sts", "get-caller-identity"), keys, skipped)
    plan.show()
    # Teardown will need these lists, so find out now if this login can't read them. They must also be
    # empty: whatever has one of these names later was made by this deploy.
    for kind in DELETE_ORDER:
        if any(kind == step[0] for step in plan.steps) and listed(aws, kind, plan.prefix):
            raise Stop("something named %s already exists. Run this again for a new run id" % plan.prefix)
    if not args.yes:
        try:
            answer = input("Create all of this in account %s? Type yes to go on: " % plan.account)
        except EOFError:
            answer = ""
        if answer != "yes":
            raise Stop("nothing was created")
    folder = tempfile.mkdtemp()
    try:
        plan.package(folder)
        aws.finish_each_call()
        if old:
            os.replace(MANIFEST, os.path.join(OUT, "deployment-%s.json" % old["run"]))
        save(plan.manifest)
        plan.create()
    except BaseException as error:
        if load() == plan.manifest and live(plan.manifest):
            print("\nThe deploy did not finish, and some of it exists. Run aws/teardown.sh to remove it.\n", file=sys.stderr, flush=True)
        if isinstance(error, Unreachable) and plan.manifest["resources"][1:]:
            raise Unreachable("%s. %s" % (error, emulator_gone()))
        if isinstance(error, (Stop, AwsError)):
            raise
        raise Stop("%s: %s" % (type(error).__name__, error))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("\nDone. The manifest is aws/out/deployment.json. It holds account details, so keep it private.")
    print("Run aws/teardown.sh when you have finished.")


# ---- Teardown ----

NO = ["ResourceNotFoundException", "NotFoundException", "NotFound", "NoSuchEntity", "NoSuchBucket", "404",
      "AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"]
# How long something the deploy may have been creating when it stopped must stay absent before that counts.
SETTLE, SETTLE_LISTED = 15, 45


class Teardown:
    """Deletes by exact name or recorded id, and asks for each thing directly whether it is gone. A list is not
    trusted to say so, because lists can lag behind both a create and a delete."""

    def __init__(self, aws, manifest, caller):
        self.aws, self.manifest, self.account = aws, manifest, caller["Account"]
        self.topics = "arn:%s:sns:%s:%s:" % (caller["Arn"].split(":")[1], aws.region, self.account)
        self.prefix = "blp-" + manifest["run"]
        self.records = [r for r in manifest["resources"] if r["type"] != "deployment"]
        self.failures = {}

    def ids(self, record):
        """The recorded id, and any other with the exact name: a create that timed out and was retried makes two.
        They are kept, so that each can be asked for directly after it is deleted."""
        found = [identity for name, identity in listed(self.aws, record["type"], record["name"]) if name == record["name"]]
        ids = sorted(set(found + record.get("ids", [])))
        if ids and ids != record.get("ids"):
            record["ids"] = ids
            save(self.manifest)
        return ids

    def one(self, kind, identity):
        """Whether the thing with this id exists."""
        call = {"http-api": ("apigatewayv2", "get-api", "--api-id", identity, "--query", "ApiId"),
                "rest-api": ("apigateway", "get-rest-api", "--rest-api-id", identity, "--query", "id"),
                "event-source-mapping": ("lambda", "get-event-source-mapping", "--uuid", identity, "--query", "UUID")}[kind]
        return self.aws(*call, gone=NO) is not None

    def exists(self, record):
        """True or False from a direct question. None when there is no id to ask about, and no list shows the name."""
        kind, name, aws = record["type"], record["name"], self.aws
        if kind in ("http-api", "rest-api", "event-source-mapping"):
            ids = self.ids(record)
            return any([self.one(kind, identity) for identity in ids]) if ids else None
        call = {"function-url": ("lambda", "get-function-url-config", "--function-name", name, "--query", "FunctionUrl"),
                "event-rule": ("events", "describe-rule", "--name", name, "--query", "Name"),
                "sns-topic": ("sns", "get-topic-attributes", "--topic-arn", self.topics + name, "--query", "Attributes.TopicArn"),
                "s3-bucket": ("s3api", "head-bucket", "--bucket", name, "--expected-bucket-owner", self.account),
                "lambda-function": ("lambda", "get-function-configuration", "--function-name", name, "--query", "FunctionName"),
                "sqs-queue": ("sqs", "get-queue-url", "--queue-name", name),
                "log-group": ("logs", "describe-log-streams", "--log-group-name", name, "--max-items", "1", "--query", "length(logStreams)"),
                "iam-role": ("iam", "get-role", "--role-name", name, "--query", "Role.RoleName")}[kind]
        return aws(*call, gone=NO) is not None

    def delete(self, record):
        kind, name, aws = record["type"], record["name"], self.aws
        if kind == "function-url":
            aws("lambda", "delete-function-url-config", "--function-name", name, gone=NO)
        elif kind == "http-api":
            for identity in self.ids(record):
                aws("apigatewayv2", "delete-api", "--api-id", identity, gone=NO)
        elif kind == "rest-api":
            for identity in self.ids(record):
                if self.one(kind, identity):
                    # AWS allows one of these every 30 seconds.
                    aws.patiently("TooManyRequests", "apigateway", "delete-rest-api", "--rest-api-id", identity)
        elif kind == "event-source-mapping":
            for identity in self.ids(record):
                if aws("lambda", "get-event-source-mapping", "--uuid", identity, "--query", "State", gone=NO) not in (None, "Deleting"):
                    aws("lambda", "delete-event-source-mapping", "--uuid", identity, gone=NO)
        elif kind == "event-rule":
            # A deploy that stopped here can leave a rule with no target yet.
            targets = aws("events", "list-targets-by-rule", "--rule", name, "--query", "Targets[].Id", gone=NO)
            if targets:
                done = aws("events", "remove-targets", "--rule", name, "--ids", *targets, gone=NO) or {}
                if done.get("FailedEntryCount"):
                    raise Stop("EventBridge kept a target: %s" % done.get("FailedEntries"))
            aws("events", "delete-rule", "--name", name, gone=NO)
        elif kind == "sns-topic":
            aws("sns", "delete-topic", "--topic-arn", self.topics + name, gone=NO)
        elif kind == "s3-bucket":
            self.delete_bucket(name)
        elif kind == "lambda-function":
            aws("lambda", "delete-function", "--function-name", name, gone=NO)
        elif kind == "sqs-queue":
            url = aws("sqs", "get-queue-url", "--queue-name", name, "--query", "QueueUrl", gone=NO)
            if url:
                aws("sqs", "delete-queue", "--queue-url", url, gone=NO)
        elif kind == "log-group":
            aws("logs", "delete-log-group", "--log-group-name", name, gone=NO)
        elif kind == "iam-role":
            aws("iam", "delete-role-policy", "--role-name", name, "--policy-name", "probe", gone=NO)
            aws("iam", "delete-role", "--role-name", name, gone=NO)

    def delete_bucket(self, name):
        owned = ["--bucket", name, "--expected-bucket-owner", self.account]
        while self.aws("s3api", "head-bucket", *owned, gone=NO) is not None:
            page = self.aws("s3api", "list-object-versions", "--no-paginate", *owned, gone=NO) or {}
            objects = [{"Key": o["Key"], "VersionId": o["VersionId"]} for o in (page.get("Versions") or []) + (page.get("DeleteMarkers") or [])]
            if not objects:
                self.aws("s3api", "delete-bucket", *owned, gone=NO)
                return
            done = self.aws("s3api", "delete-objects", *(owned + ["--delete", json.dumps({"Objects": objects, "Quiet": True})]))
            if done.get("Errors"):
                raise Stop("S3 kept some objects: %s" % done["Errors"][:3])

    def remove_all(self, records, limit):
        """Works through the records until each is confirmed gone, or time is up. Returns what is not."""
        waiting = sorted(records, key=lambda record: DELETE_ORDER.index(record["type"]))
        end, wait, absent, seen = time.time() + limit, 1, {}, set()
        while True:
            for record in list(waiting):
                label = "%s %s" % (record["type"], record["name"])
                try:
                    there = self.exists(record)
                    if there:
                        seen.add(label)
                        self.delete(record)
                        there = self.exists(record)
                except (Interrupted, Unreachable):
                    raise
                except (Stop, AwsError) as error:
                    if label not in self.failures:
                        print("  could not delete %s; carrying on" % label, flush=True)
                    self.failures[label] = str(error)
                    continue
                self.failures.pop(label, None)
                if there:
                    absent.pop(label, None)
                    continue
                # What the deploy was creating when it stopped may take a moment to show up at all.
                settle = SETTLE_LISTED if there is None else SETTLE
                if record["state"] == "creating" and label not in seen and time.time() - absent.setdefault(label, time.time()) < settle:
                    continue
                record["state"] = "unconfirmed" if there is None else "deleted"
                save(self.manifest)
                waiting.remove(record)
                print("  %s %s" % ("deleted" if label in seen else "not there:", label), flush=True)
            if not waiting or time.time() > end:
                return waiting
            self.aws.pause(wait)
            wait = min(wait * 2, 10)

    def look(self):
        """What the lists still show under this run's name, and the lists that could not be read."""
        left, unread = {}, {}
        for kind in DELETE_ORDER:
            try:
                left[kind] = sorted({name for name, _ in listed(self.aws, kind, self.prefix)})
            except AwsError as error:
                unread[kind] = error
        return left, unread

    def run(self):
        before = any(r["state"] == "unconfirmed" for r in self.records)
        waiting = self.remove_all([r for r in self.records if r["state"] != "deleted"], 300)
        print("\nLooking for anything left with the name %s" % self.prefix, flush=True)
        made = {(r["type"], r["name"]): r for r in self.records}
        end = time.time() + 150
        while True:
            left, unread = self.look()
            again = [made[kind, name] for kind in left for name in left[kind] if (kind, name) in made]
            if not again or time.time() > end:
                break
            # The list may only be behind. Asking for each thing directly settles it.
            back = [record for record in again if self.exists(record)]
            for record in back:
                record["state"] = "created"
            waiting = [record for record in waiting if record not in back] + self.remove_all(back, 60)
            self.aws.pause(5)
        bad = bool(waiting or self.failures)
        for kind in DELETE_ORDER:
            if kind in unread:
                used = any(r["type"] == kind for r in self.records)
                bad = bad or used
                print("  %-21s could not be listed%s" % (kind, "" if used else ", and this run made none"))
            else:
                print("  %-21s %s" % (kind, ", ".join(left[kind]) or "none"))
                bad = bad or bool(left[kind])
        for record in waiting:
            label = "%s %s" % (record["type"], record["name"])
            print("\nNot confirmed gone: %s\n%s" % (label, self.failures.get(label, "AWS still shows it.")), file=sys.stderr)
        strangers = ["%s %s" % (kind, name) for kind in left for name in left[kind] if (kind, name) not in made]
        if strangers:
            print("\nThe manifest does not list these, so they were left alone: " + ", ".join(strangers), file=sys.stderr)
        if bad:
            raise Stop("not everything is gone. It is safe to run this again")
        unsure = ["%s %s" % (r["type"], r["name"]) for r in self.records if r["state"] != "deleted"]
        if unsure:
            print("\nNothing is left that AWS lists. The deploy stopped before AWS gave an id for %s, so that could only be\n"
                  "checked by its name. %s" % (" and ".join(unsure), "A second look found nothing either, so you are finished." if before
                                               else "Run this once more in a few minutes to be sure."))
        else:
            print("\nAll gone.")


def teardown():
    need_tools("aws")
    held = lock()
    manifest = load()
    if manifest is None:
        raise Stop("there is no aws/out/deployment.json, so there is nothing recorded to delete")
    if not re.match(r"^[0-9a-f]{8}$", manifest["run"]):
        raise Stop("the run id in the manifest is not one that deploy makes")
    for record in manifest["resources"]:
        if record["type"] != "deployment" and (record["type"] not in DELETE_ORDER or not re.match(
                r"^(/aws/lambda/)?blp-%s-[a-z0-9-]+$" % manifest["run"], record["name"])):
            raise Stop("the manifest lists something deploy never makes: %s" % record)
    try:
        endpoint = emulator(manifest["endpoint_url"]) if manifest["endpoint_url"] is not None else None
    except argparse.ArgumentTypeError as error:
        raise Stop("in the manifest, %s" % error)
    aws = Aws(manifest["region"], endpoint, lock=held)
    try:
        caller = aws("sts", "get-caller-identity")
        expected = [r["account"] for r in manifest["resources"] if r["type"] == "deployment"]
        if expected != [caller["Account"]]:
            raise Stop("the manifest is for account %s, but this login is for %s" % (", ".join(expected) or "(none)", caller["Account"]))
        aws.finish_each_call()
        print("Deleting run %s from account %s in %s%s" % (manifest["run"], caller["Account"], aws.region,
                                                           ", rehearsing at " + endpoint if endpoint else ""), flush=True)
        Teardown(aws, manifest, caller).run()
    except Unreachable as error:
        raise Stop("%s. %s" % (error, emulator_gone()))


if __name__ == "__main__":
    main()
