"""The checks for typed events, shared by `events-fake` and `events-rie`.

A driver sends an event to a probe that was started for one kind. The checks
here decide what the answer must be. "Rule A" to "Rule E" are the rules in the
events probe's contract; README.md repeats them.

Sources for optional fields are named next to them. Page names are under
https://docs.aws.amazon.com/ and the fixtures record full URLs.
"""

import base64
import copy
import json
import os

from common import CheckFailed, CheckWarned, clip, expect_equal, parse_json, run_check
from events_compare import (
    ANY, CHANGED, ELEMENT, INVENTED, LOST, compare, covered, every_path, get, matches, parse_pattern, put,
    remove, show,
)

HERE = os.path.dirname(os.path.abspath(__file__))
KINDS = ("sqs", "sqs_batch", "sns", "s3", "eventbridge", "apigw_rest", "apigw_http", "function_url")
HTTP = ("apigw_rest", "apigw_http", "function_url")
RECORDS = ("sqs", "sqs_batch", "sns", "s3")
V2 = ("apigw_http", "function_url")


def patterns(*texts):
    return [parse_pattern(text) for text in texts]


# Objects whose keys are data, not a fixed set of fields. A key added here is
# ordinary data that must come back. Everywhere else it is an unknown field.
_V2_OPEN = patterns(
    "headers", "queryStringParameters", "pathParameters", "stageVariables", "requestContext.authorizer.jwt.claims",
)
OPEN = {
    "sqs": patterns("Records[].attributes", "Records[].messageAttributes"),
    "sns": patterns("Records[].Sns.MessageAttributes"),
    "s3": patterns("Records[].responseElements"),
    "eventbridge": [],
    "apigw_rest": patterns(
        "headers", "multiValueHeaders", "queryStringParameters", "multiValueQueryStringParameters",
        "pathParameters", "stageVariables", "requestContext.authorizer.claims",
    ),
    "apigw_http": _V2_OPEN,
    "function_url": _V2_OPEN,
}
# API Gateway puts the keys of a custom authorizer straight into this object,
# so the contract requires nothing for an unknown key in it. Claims are data.
EITHER = patterns("requestContext.authorizer")
CLAIMS = patterns("requestContext.authorizer.claims", "requestContext.authorizer.jwt.claims")
# AWS's sample and AWS's event libraries spell two SNS fields differently.
# Contract: either spelling is fine, in the event and in the answer.
SNS_SPELLING = {"SigningCertUrl": "SigningCertURL", "UnsubscribeURL": "UnsubscribeUrl"}
# Contract: the probe must carry `detail` through unchanged.
RAW = {"eventbridge": patterns("detail")}

# Fields that may be null or absent, one per line with where that is said.
_V2_OPTIONAL = patterns(
    # http-api-develop-integrations-lambda.html shows each block with a value.
    # urls-invocation.html says null or absent for most of them. A request
    # without cookies, query string or body has nothing to put there.
    "cookies", "queryStringParameters", "body", "pathParameters", "stageVariables",
    "requestContext.authentication", "requestContext.authorizer",
)
OPTIONAL = {
    # with-sqs.html: only the FIFO sample has these.
    "sqs": patterns(
        "Records[].attributes.SequenceNumber", "Records[].attributes.MessageGroupId",
        "Records[].attributes.MessageDeduplicationId",
    ),
    # sns/latest/api/API_Publish.html: neither parameter is required.
    "sns": patterns("Records[].Sns.Subject", "Records[].Sns.MessageAttributes"),
    # notification-content-structure.html: versionId is "null or not present"
    # without versioning; sequencer comes with PUT and DELETE only.
    "s3": patterns("Records[].s3.object.versionId", "Records[].s3.object.sequencer"),
    "eventbridge": [],
    # set-up-lambda-proxy-integrations.html: null in the sample, except the
    # query strings, the body and the client certificate, which a request may
    # not have.
    "apigw_rest": patterns(
        "pathParameters", "stageVariables", "body", "queryStringParameters", "multiValueQueryStringParameters",
        "requestContext.authorizer", "requestContext.authorizer.claims", "requestContext.authorizer.scopes",
        "requestContext.resourceId", "requestContext.identity.clientCert", "requestContext.identity.user",
        "requestContext.identity.userArn", "requestContext.identity.accountId", "requestContext.identity.caller",
        "requestContext.identity.principalOrgId", "requestContext.identity.accessKey",
        "requestContext.identity.cognitoIdentityId",
    ),
    "apigw_http": _V2_OPTIONAL,
    "function_url": _V2_OPTIONAL + patterns(
        "requestContext.authorizer.iam.cognitoIdentity", "requestContext.authorizer.iam.principalOrgId",
    ),
}

# Text that callers choose freely, for the empty, non-ASCII and escape cases.
_V2_TEXT = patterns(
    "body", "headers.*", "queryStringParameters.*", "stageVariables.*", "pathParameters.*", "cookies[]",
    "requestContext.http.userAgent", "requestContext.authorizer.jwt.claims.*",
)
TEXT = {
    "sqs": patterns("Records[].body", "Records[].messageAttributes.*.stringValue"),
    "sns": patterns("Records[].Sns.Message", "Records[].Sns.Subject", "Records[].Sns.MessageAttributes.*.Value"),
    "s3": patterns("Records[].s3.object.key", "Records[].s3.configurationId"),
    "eventbridge": patterns("detail.*", "detail.*.*", "resources[]"),
    "apigw_rest": patterns(
        "body", "headers.*", "multiValueHeaders.*[]", "queryStringParameters.*",
        "multiValueQueryStringParameters.*[]", "requestContext.identity.userAgent",
    ),
    "apigw_http": _V2_TEXT,
    "function_url": _V2_TEXT,
}

# Rule D: a field and a value of the wrong JSON type for it.
_BAD_RECORDS = [("Records", "text"), ("Records", {}), ("Records", 5), ("Records", ["text"])]
_BAD_V2 = [
    ("headers", "text"), ("requestContext", "text"), ("requestContext.http", "text"), ("rawPath", 5),
    ("isBase64Encoded", "yes"),
]
WRONG_TYPES = {
    "sqs": _BAD_RECORDS + [
        ("Records.0.messageId", 5), ("Records.0.body", {"a": 1}), ("Records.0.attributes", "text"),
        ("Records.1.messageId", ["x"]),
    ],
    "sns": _BAD_RECORDS + [("Records.0.Sns", "text"), ("Records.0.Sns.Message", 5), ("Records.0.Sns.MessageId", {})],
    "s3": _BAD_RECORDS + [
        ("Records.0.s3", "text"), ("Records.0.s3.bucket", "text"), ("Records.0.s3.object.key", 5),
        ("Records.0.s3.object.size", "large"),
    ],
    "eventbridge": [("detail-type", 5), ("source", {}), ("resources", "text"), ("id", ["x"])],
    "apigw_rest": [
        ("httpMethod", 5), ("headers", "text"), ("requestContext", "text"), ("path", {}), ("isBase64Encoded", "yes"),
    ],
    "apigw_http": _BAD_V2,
    "function_url": _BAD_V2,
}
for table in (OPEN, OPTIONAL, TEXT, WRONG_TYPES):
    table["sqs_batch"] = table["sqs"]


def same_spelling(event, what):
    """An SNS event with the sample's spelling of the two URL fields."""
    if not isinstance(event, dict) or not isinstance(event.get("Records"), list):
        return event
    event = copy.deepcopy(event)
    for index, record in enumerate(event["Records"]):
        message = record.get("Sns") if isinstance(record, dict) else None
        for other, sample in SNS_SPELLING.items():
            if isinstance(message, dict) and message.get(other) is not None:
                if message.get(sample) is not None:
                    raise CheckFailed(
                        "%s: Records[%d].Sns has both %s and %s, expected one of them" % (what, index, other, sample)
                    )
                message[sample] = message.pop(other)
    return event


def load_fixtures(kind):
    """AWS's documented samples for a kind, by file name."""
    folder = os.path.join(HERE, "fixtures", "sqs" if kind == "sqs_batch" else kind)
    samples = {}
    for name in sorted(os.listdir(folder)):
        if name != "source.json":
            with open(os.path.join(folder, name), "rb") as handle:
                samples[name] = parse_json(handle.read(), name)
    return samples


def general(kind, path):
    """The pattern for a path: indexes become [], keys that are data become *."""
    steps = []
    for index, step in enumerate(path):
        if isinstance(step, int):
            steps.append(ELEMENT)
        elif any(matches(pattern, path[:index]) for pattern in OPEN[kind]):
            steps.append(ANY)
        else:
            steps.append(step)
    return tuple(steps)


def load_unmodeled(path):
    """Reads unmodeled.json. Returns {kind: patterns}, or raises CheckFailed."""
    with open(path, "rb") as handle:
        data = parse_json(handle.read(), "unmodeled.json")
    if not isinstance(data, dict):
        raise CheckFailed("unmodeled.json: expected a JSON object, saw %s" % clip(repr(data)))
    result = {}
    for kind in KINDS:
        if not isinstance(data.get(kind), list):
            raise CheckFailed("unmodeled.json: expected an array for the kind %s, saw %r" % (kind, data.get(kind)))
        try:
            result[kind] = [parse_pattern(text) for text in data[kind]]
            if kind == "sns":
                result[kind] = [
                    tuple(SNS_SPELLING.get(step, step) if isinstance(step, str) else step for step in pattern)
                    for pattern in result[kind]
                ]
        except ValueError as error:
            raise CheckFailed("unmodeled.json, kind %s: %s" % (kind, error))
    extra = sorted(set(data) - set(KINDS))
    if extra:
        raise CheckFailed("unmodeled.json: unknown kinds %s" % ", ".join(extra))
    return result


def dumps(event):
    # Decimal comes from reading fixtures; none of them has a fraction.
    return json.dumps(event, ensure_ascii=False)


class Run:
    """One probe, started for one kind."""

    def __init__(self, kind, driver, unmodeled):
        self.kind = kind
        self.driver = driver
        self.unmodeled = unmodeled
        self.samples = load_fixtures(kind)
        self.main = next(
            sample for name, sample in self.samples.items()
            if name not in ("fifo-queue.json", "cloudformation-stack.json", "object-created-versioned.json")
        )
        self.raw = RAW.get(kind, [])
        # Fields some documented sample shows with a value.
        self.shown = {
            general(kind, path) for sample in self.samples.values()
            for path, value in every_path(sample) if value is not None
        }
        self.notes = []

    # Sending

    def send(self, event, what):
        payload = event if isinstance(event, str) else dumps(event)
        try:
            return payload, self.driver.send(payload)
        except CheckFailed as failure:
            raise CheckFailed("%s: %s" % (what, failure))

    def either(self, event, what):
        try:
            return self.driver.either(dumps(event))
        except CheckFailed as failure:
            raise CheckFailed("%s: %s" % (what, failure))

    def typed_echo(self, event, what):
        """Sends an event. Returns the input and the typed echo, both parsed."""
        payload, answer = self.send(event, what)
        if self.kind in HTTP:
            self.check_response(answer, what)
            answer = self.body_json(answer, what)
        return parse_json(payload.encode("utf-8"), "the check's own event"), answer

    def body_json(self, response, what):
        """Contract: `body` is the typed echo as a JSON string."""
        body = response.get("body")
        if not isinstance(body, str):
            raise CheckFailed(
                "%s: expected body to be a string that holds JSON, saw %s" % (what, clip(repr(body)))
            )
        return parse_json(body.encode("utf-8", "surrogatepass"), "%s: response body" % what)

    # Judging a typed echo

    def judge(self, sent, seen, what, documented=False):
        """Applies rule A to a documented sample, rules B and E to every event."""
        if not isinstance(seen, dict):
            raise CheckFailed("%s: expected the typed echo to be a JSON object, saw %s" % (what, clip(repr(seen))))
        if self.kind == "sns":
            sent, seen = same_spelling(sent, "the check's own event"), same_spelling(seen, what)
        wrong = []
        for problem, path, text in compare(sent, seen, self.raw):
            if problem == LOST:
                if covered(self.unmodeled, path):
                    continue
                if not documented and not self.must_return(path):
                    if not covered(EITHER, path) or covered(CLAIMS, path):
                        self.notes.append("%s: %s" % (what, text))
                    continue
            wrong.append("%s (%s)" % (text, problem))
        if wrong:
            more = "; and %d more" % (len(wrong) - 3) if len(wrong) > 3 else ""
            raise CheckFailed("%s: %s%s" % (what, "; ".join(wrong[:3]), more))

    def must_return(self, path):
        """Rule E: a field that a documented sample shows with a value.
        Rule C: a map whose keys are data, and each of its entries.
        Any other lost field is only worth a warning.
        """
        if general(self.kind, path) in self.shown or covered(self.raw, path):
            return True
        data = any(matches(pattern, step) for pattern in OPEN[self.kind] for step in (path, path[:-1]))
        return data and not covered(EITHER, path)

    def echo(self, event, what, documented=False):
        if self.kind == "sqs_batch":
            self.batch(event, what)
            return None
        sent, seen = self.typed_echo(event, what)
        self.judge(sent, seen, what, documented)
        return seen

    # Judging a batch response

    def batch(self, event, what):
        """Contract, "Partial batch response". Format: services-sqs-errorhandling.html."""
        payload, answer = self.send(event, what)
        records = json.loads(payload)["Records"]
        failed = [record["messageId"] for record in records if record.get("body") == "fail"]
        expect_equal(
            {"batchItemFailures": [{"itemIdentifier": item} for item in failed]}, answer,
            "%s: batch response" % what,
        )

    # Judging an HTTP response

    def check_response(self, response, what, status=200, mode=None):
        """The response's shape, for the modes that carry the typed echo.

        Contract, "HTTP response". Field names: the output format in
        set-up-lambda-proxy-integrations.html, and the 2.0 response format in
        http-api-develop-integrations-lambda.html and urls-invocation.html.
        """
        if not isinstance(response, dict):
            raise CheckFailed("%s: expected a response object, saw %s" % (what, clip(repr(response))))
        fields = {"statusCode", "headers", "body", "isBase64Encoded"}
        fields.add("multiValueHeaders" if self.kind == "apigw_rest" else "cookies")
        present = {name: value for name, value in response.items() if value is not None}
        extra = sorted(set(present) - fields)
        if extra:
            raise CheckFailed(
                "%s: this response format has no field %s, saw %s"
                % (what, ", ".join(extra), clip(repr({name: present[name] for name in extra})))
            )
        code = present.get("statusCode")
        if type(code) is not int or code != status:
            raise CheckFailed("%s: expected statusCode to be the integer %d, saw %r" % (what, status, code))
        wanted = {}
        if mode == "cookies":
            wanted["cookies"] = ["a=1", "b=2"]
        if mode == "multi":
            wanted["multiValueHeaders"] = {"set-cookie": ["a=1", "b=2"]}
        for name in ("cookies", "multiValueHeaders"):
            if name in wanted:
                expect_equal(wanted[name], present.get(name), "%s: %s" % (what, name))
            elif name in present:
                raise CheckFailed(
                    "%s: %s has nothing to say, so expected it absent or null, saw %s"
                    % (what, name, clip(repr(present[name])))
                )
        headers = present.get("headers")
        if headers is not None:
            if not isinstance(headers, dict) or not all(isinstance(value, str) for value in headers.values()):
                raise CheckFailed("%s: expected headers to map names to strings, saw %s" % (what, clip(repr(headers))))
            if not headers:
                raise CheckFailed("%s: headers has nothing to say, so expected it absent or null, saw {}" % what)
        if mode is None:
            kinds = [value for name, value in (headers or {}).items() if name.lower() == "content-type"]
            if kinds != ["application/json"]:
                raise CheckFailed(
                    "%s: expected one content-type header, application/json, saw %s" % (what, clip(repr(headers)))
                )
        flag = present.get("isBase64Encoded", False)
        if flag is not (mode == "base64"):
            raise CheckFailed("%s: expected isBase64Encoded %s, saw %r" % (what, mode == "base64", flag))

    def with_query(self, event, **query):
        """The event with these query string parameters added."""
        event = copy.deepcopy(event)
        event["queryStringParameters"] = dict(event.get("queryStringParameters") or {}, **query)
        if self.kind == "apigw_rest":
            many = dict(event.get("multiValueQueryStringParameters") or {})
            many.update({name: [value] for name, value in query.items()})
            event["multiValueQueryStringParameters"] = many
        else:
            old = event.get("rawQueryString")
            new = "&".join("%s=%s" % pair for pair in query.items())
            event["rawQueryString"] = old + "&" + new if old else new
        return event

    # Small helpers

    def at(self, event, wanted):
        """Every path in the event that one of the patterns names."""
        return [path for path, _ in every_path(event) if any(matches(pattern, path) for pattern in wanted)]

    def finish(self):
        notes, self.notes = self.notes, []
        if notes:
            more = "; and %d more" % (len(notes) - 3) if len(notes) > 3 else ""
            raise CheckWarned("not echoed, and not required: %s%s" % ("; ".join(notes[:3]), more))


CHECKS = []


def check(*kinds):
    def add(function):
        CHECKS.append((function.__name__.replace("_", "-"), function, kinds or KINDS))
        return function

    return add


# Rule A


@check()
def documented_sample(run):
    for name, sample in run.samples.items():
        run.echo(sample, name, documented=True)


# Rules B and C: fields that may be missing


@check()
def optional_fields(run):
    """Optional fields set to null and left out, one by one and all together."""
    for name, sample in run.samples.items():
        paths = run.at(sample, OPTIONAL[run.kind])
        if run.kind == "eventbridge":
            # events-structure.html: replay-name is there only for a replay,
            # and the service decides whether resources lists anything.
            run.echo(dict(sample, **{"replay-name": None}), "%s with replay-name null" % name)
            run.echo(dict(sample, resources=[]), "%s with no resources" % name)
        for path in paths:
            run.echo(put(sample, path, None), "%s with %s null" % (name, show(path)))
            run.echo(remove(sample, path), "%s without %s" % (name, show(path)))
        nulls = absent = sample
        for path in sorted(paths, key=len, reverse=True):  # inner fields first
            nulls = put(nulls, path, None)
            absent = remove(absent, path)
        run.echo(nulls, "%s with every optional field null" % name)
        run.echo(absent, "%s without any optional field" % name)


@check()
def any_field_missing(run):
    """Any single field set to null or left out. AWS does not say these may be
    missing, so InvalidEvent is a fair answer. A made-up value is not.
    """
    for name, sample in run.samples.items():
        for path, value in every_path(sample):
            if isinstance(path[-1], int) or path == ("Records",) or covered(run.raw, path[:-1]):
                continue
            for event, how in ((put(sample, path, None), "null"), (remove(sample, path), "absent")):
                what = "%s with %s %s" % (name, show(path), how)
                accepted, answer = run.either(event, what)
                if not accepted:
                    continue
                if run.kind == "sqs_batch":  # no body in the samples is `fail`
                    expect_equal({"batchItemFailures": []}, answer, "%s: batch response" % what)
                    continue
                if run.kind in HTTP:
                    run.check_response(answer, what)
                    answer = run.body_json(answer, what)
                run.judge(event, answer, what)


# Rule B: unusual but valid values


def change_text(run, event, change):
    for path in run.at(event, TEXT[run.kind]):
        value = get(event, path)
        if isinstance(value, str):
            event = put(event, path, change(value))
    return event


@check()
def empty_and_zero_values(run):
    for name, sample in run.samples.items():
        run.echo(change_text(run, sample, lambda text: ""), "%s with empty strings" % name)
        zeros = sample
        for path, value in every_path(sample):
            if type(value) is int:
                zeros = put(zeros, path, 0)
        run.echo(zeros, "%s with zeros" % name)
        empty = sample
        for path in run.at(sample, OPEN[run.kind]):
            if path[-1] != "attributes" and get(empty, path) is not None:
                empty = put(empty, path, {})
        for path, value in every_path(empty):
            if isinstance(value, list) and path != ("Records",) and get(empty, path) is not None:
                empty = put(empty, path, [])
        run.echo(empty, "%s with empty arrays and objects" % name)


@check()
def non_ascii_text(run):
    def change(text):
        return "caf\u00e9 \u65e5\u672c\u8a9e \U0001f680 " + text

    for name, sample in run.samples.items():
        event = change_text(run, sample, change)
        run.echo(event, "%s with non-ASCII text" % name)
        run.echo(json.dumps(event), "%s with non-ASCII text written as \\u escapes" % name)


@check()
def escaped_text(run):
    def change(text):
        return 'quote " backslash \\ slash / newline \n return \r tab \t text \\n \\u0041 ' + text

    for name, sample in run.samples.items():
        run.echo(change_text(run, sample, change), "%s with escapes" % name)


@check()
def long_text(run):
    path = {
        "sqs": ("Records", 0, "body"), "sqs_batch": ("Records", 0, "body"), "sns": ("Records", 0, "Sns", "Message"),
        "s3": ("Records", 0, "s3", "object", "key"), "eventbridge": ("detail", "state"),
    }.get(run.kind, ("body",))
    # An S3 key holds at most 1,024 bytes. The other texts may be longer.
    length = 1000 if run.kind == "s3" else 200000
    text = ("0123456789 " * (length // 11 + 1))[:length]
    run.echo(put(run.main, path, text), "%s of %d characters" % (show(path), length))


# Rule C: unknown keys, many records

UNKNOWN = {
    "zzFutureText": "new",
    "zzFutureNumber": 12.5,
    "zzFutureNull": None,
    "zzFutureList": [1, "two", {"three": [None]}],
    "zzFutureObject": {
        "Records": "not the real one", "messageId": "wrong", "body": "wrong", "headers": {"a": 1}, "key": {"size": []},
    },
}


def fixed_objects(run, event):
    """Paths of the objects that have a fixed set of fields. () is the root."""
    yield ()
    for path, value in every_path(event):
        if isinstance(value, dict) and not covered(run.raw, path):
            if not any(matches(pattern, path) for pattern in OPEN[run.kind]):
                yield path


def add_unknown(event, path):
    event = copy.deepcopy(event)
    # Only text inside an authorizer, where values may have to be strings.
    text_only = covered(EITHER, path)
    get(event, path).update({k: v for k, v in UNKNOWN.items() if not text_only or v is None or isinstance(v, str)})
    return event


@check()
def unknown_keys(run):
    for name, sample in run.samples.items():
        everywhere = sample
        for path in fixed_objects(run, sample):
            event = add_unknown(sample, path)
            everywhere = add_unknown(everywhere, path)
            what = "%s with unknown keys in %s" % (name, show(path))
            if run.kind == "sqs_batch":
                run.batch(event, what)
                continue
            sent, seen = run.typed_echo(event, what)
            if not covered(EITHER, path):
                back = [key for key in UNKNOWN if UNKNOWN[key] is not None and get(seen, path + (key,)) is not None]
                if back:
                    raise CheckFailed(
                        "%s: unknown keys must not be echoed, saw %s. The answer must come from the typed value"
                        % (what, ", ".join(back))
                    )
            elif isinstance(get(seen, path), dict):
                for key in UNKNOWN:  # no judgement here, see EITHER
                    get(seen, path).pop(key, None)
            run.judge(sample, seen, what)
        what = "%s with unknown keys everywhere" % name
        if run.kind == "sqs_batch":
            run.batch(everywhere, what)
        else:
            run.typed_echo(everywhere, what)


def entry_types(pattern, kind):
    """An entry with the value type of a map, and entries of other types."""
    name = pattern[-1]
    if name.startswith("multiValue"):
        return ["a", "caf\u00e9"], ["text", 5, [5]]
    if name == "messageAttributes":
        return {"stringValue": "a", "stringListValues": [], "binaryListValues": [], "dataType": "String"}, ["text", 5]
    if name == "MessageAttributes":
        return {"Type": "String", "Value": "a"}, ["text", 5]
    return "caf\u00e9", [5, {"a": "b"}, ["a"], True]


@check("sqs", "sqs_batch", "sns", "s3", *HTTP)
def added_map_entries(run):
    """Rule C: a new entry of the map's value type comes back. An entry of
    another type may be an InvalidEvent or may be echoed.
    """
    for name, sample in run.samples.items():
        for pattern in OPEN[run.kind]:
            for path in run.at(sample, [pattern]):
                if not isinstance(get(sample, path), dict):
                    continue
                good, others = entry_types(pattern, run.kind)
                entry = path + ("added-entry",)
                run.echo(put(sample, entry, good), "%s with an entry added to %s" % (name, show(path)))
                for value in others:
                    event = put(sample, entry, value)
                    what = "%s with %s set to %s" % (name, show(entry), json.dumps(value))
                    accepted, answer = run.either(event, what)
                    if not accepted:
                        continue
                    if run.kind == "sqs_batch":
                        expect_equal({"batchItemFailures": []}, answer, "%s: batch response" % what)
                        continue
                    if run.kind in HTTP:
                        run.check_response(answer, what)
                        answer = run.body_json(answer, what)
                    if get(answer, entry) is None:
                        run.notes.append("%s: accepted, but the entry is missing" % what)
                        event = remove(event, entry)
                    run.judge(event, answer, what)
        run.echo(sample, "%s after entries of other types" % name)
    run.driver.same_process()


def many(run, count):
    """An event with up to ten records that all differ."""
    records = []
    for index in range(count):
        record = copy.deepcopy(run.main["Records"][index % len(run.main["Records"])])
        number = index * 7 % 10  # not in sorted order
        if run.kind in ("sqs", "sqs_batch"):
            record.update(messageId="id-%d" % number, body="body %d" % number)
        elif run.kind == "sns":
            record["Sns"].update(MessageId="id-%d" % number, Message="message %d" % number)
        else:
            record["s3"]["object"].update(key="key-%d" % number, size=number)
        records.append(record)
    return {"Records": records}


@check(*RECORDS)
def many_records(run):
    for count in (1, 2, 10):
        run.echo(many(run, count), "%d records" % count)


# Rule D


@check()
def not_json(run):
    sample = dumps(run.main)
    for payload in ("this is not json", "", sample[:-1], sample + " trailing", sample.replace(":", ": ,", 1)):
        run.driver.reject(payload)


@check()
def wrong_top_level_type(run):
    for payload in ("[]", '"text"', "5", "true", "null", "[%s]" % dumps(run.main)):
        run.driver.reject(payload)


@check()
def wrong_field_type(run):
    for field, value in WRONG_TYPES[run.kind]:
        path = tuple(int(step) if step.isdigit() else step for step in field.split("."))
        if not covered(run.unmodeled, path):  # an unmodeled field is not read
            run.driver.reject(dumps(put(run.main, path, value)), "%s set to %s" % (field, json.dumps(value)))


@check(*RECORDS)
def missing_records(run):
    run.driver.reject("{}", "an event without Records")
    run.driver.reject(dumps({"zzFutureText": "new"}), "an event with only an unknown key")
    run.driver.reject(dumps({"records": run.main["Records"]}), "an event with records instead of Records")


@check()
def keeps_serving(run):
    for number, bad in enumerate(("not json", "[]", "{", '"x"')):
        run.driver.reject(bad)
        run.echo(run.main, "the documented sample after %d rejected events" % (number + 1))
    run.driver.same_process()


# Particular events


@check("sqs")
def message_attributes(run):
    # AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-message-metadata.html:
    # String, Number and Binary, with optional custom labels.
    event = copy.deepcopy(run.main)
    empty = {"stringListValues": [], "binaryListValues": []}
    event["Records"][0]["messageAttributes"] = {
        "text": dict(empty, stringValue="caf\u00e9", dataType="String"),
        "number": dict(empty, stringValue="-0012.50", dataType="Number"),
        "large number": dict(empty, stringValue="12345678901234567890.123456789", dataType="Number.custom"),
        "binary": dict(empty, binaryValue="//79AAE=", dataType="Binary"),
    }
    run.echo(event, "SQS message attributes")


@check("sns")
def message_attributes_sns(run):
    # sns/latest/dg/sns-message-attributes.html
    event = copy.deepcopy(run.main)
    event["Records"][0]["Sns"]["MessageAttributes"] = {
        "text": {"Type": "String", "Value": "caf\u00e9"},
        "number": {"Type": "Number", "Value": "-0012.50"},
        "list": {"Type": "String.Array", "Value": '["a",1,true,null]'},
        "binary": {"Type": "Binary", "Value": "//79AAE="},
    }
    run.echo(event, "SNS message attributes")


@check("sns")
def url_field_spellings(run):
    # Contract, "SNS spelling": all four combinations are valid events.
    for certificate in ("SigningCertURL", "SigningCertUrl"):
        for unsubscribe in ("UnsubscribeURL", "UnsubscribeUrl"):
            event = copy.deepcopy(run.main)
            fields = event["Records"][0]["Sns"]
            fields[certificate] = fields.pop("SigningCertURL")
            fields[unsubscribe] = fields.pop("UnsubscribeUrl")
            run.echo(event, "%s and %s" % (certificate, unsubscribe), documented=True)


@check("s3")
def url_encoded_key(run):
    # notification-content-structure.html: "The object key name value is URL encoded".
    for key in ("red+flower.jpg", "a%2Fb+%C3%A9t%C3%A9%2B1%25.txt", "folder/plain%20name/%E6%97%A5"):
        run.echo(put(run.main, ("Records", 0, "s3", "object", "key"), key), "key %s" % key)


@check("s3")
def delete_marker(run):
    # notification-how-to-event-types-and-destinations.html lists the event. A
    # delete marker has no content, so no size and no eTag to report.
    event = put(run.main, ("Records", 0, "eventName"), "ObjectRemoved:DeleteMarkerCreated")
    event["Records"][0]["s3"]["object"] = {"key": "gone.txt", "versionId": "v2", "sequencer": "0055AED6DCD90281E5"}
    run.echo(event, "a delete marker")


@check("s3")
def situational_blocks(run):
    # notification-content-structure.html: blocks that come with some events.
    # They must not cause an error. Whether they come back is not judged.
    event = copy.deepcopy(run.main)
    event["Records"][0].update(
        glacierEventData={
            "restoreEventData": {
                "lifecycleRestorationExpiryTime": "1970-01-01T00:00:00.000Z", "lifecycleRestoreStorageClass": "GLACIER",
            }
        },
        multipartUploadEventData={"uploadId": "u", "partNumber": 3, "partSize": 5242880, "partETag": "e"},
    )
    event["Records"][0]["s3"]["bucket"]["awsGeneratedTags"] = {"aws:tag": "v"}
    run.send(event, "a record with glacierEventData, multipartUploadEventData and awsGeneratedTags")


DETAIL = {
    "string": "caf\u00e9 \U0001f680 \" \\ \n", "empty": "", "zero": 0, "negative": -5, "fraction": 0.1, "tiny": 1e-7,
    "huge": 1e300, "yes": True, "no": False, "nothing": None, "list": [1, "two", None, [], {}, [[3]]], "none": [],
    "object": {}, "deep": {"a": {"b": {"c": [{"d": {"e": [None, False]}}]}}, "nothing": None},
    "most": 9223372036854775807, "least": -9223372036854775808, "exact": 9007199254740993,
    "a.key": 1, "a key": 2, "\u00e9": 3, "": 4, "Records": [{"body": "x"}], "detail": {"detail-type": "inner"},
}


@check("eventbridge")
def detail_unchanged(run):
    for detail in (DETAIL, {}, {"only": None}, {"items": [DETAIL, DETAIL]}):
        run.echo(dict(run.main, detail=detail), "detail %s" % clip(dumps(detail), 60))


@check("eventbridge")
def detail_beyond_int64(run):
    # events-structure.html limits integers to 64 bits, so this only warns.
    sent = {"n": 18446744073709551616}
    try:
        _, seen = run.typed_echo(dict(run.main, detail=sent), "an integer beyond 64 bits in detail")
    except CheckFailed as failure:
        raise CheckWarned(str(failure))
    back = get(seen, ("detail", "n"))
    if back is None or isinstance(back, (str, bool)) or float(back) != float(sent["n"]):
        raise CheckWarned("an integer beyond 64 bits in detail came back as %r" % (back,))


@check("apigw_rest")
def repeated_values(run):
    event = dict(
        run.main, headers={"accept": "b", "x-empty": ""},
        multiValueHeaders={"accept": ["a", "b", "b"], "x-empty": [""], "x-\u00e9": ["\u65e5"]},
        queryStringParameters={"q": "2", "name": ""},
        multiValueQueryStringParameters={"q": ["1", "2", "1"], "name": [""], "none": []},
    )
    run.echo(event, "repeated headers and query strings")


@check(*HTTP)
def request_bodies(run):
    for body, encoded in ((None, False), ("", False), ('{"a": "\\u00e9"}', False), ("//79gACA", True), ("", True)):
        run.echo(dict(run.main, body=body, isBase64Encoded=encoded), "body %r, isBase64Encoded %s" % (body, encoded))


@check("apigw_rest", "apigw_http")
def path_and_stage_variables(run):
    event = dict(
        run.main, pathParameters={"proxy": "a/b", "id": "7", "empty": ""}, stageVariables={"table": "caf\u00e9", "n": "1"}
    )
    run.echo(event, "path parameters and stage variables")


@check(*HTTP)
def authorizers(run):
    where = ("requestContext", "authorizer")
    claims = {"sub": "abc", "email": "a@example.com", "cognito:groups": "[one two]", "iat": "1700000000"}
    if run.kind == "apigw_rest":
        # api-gateway-mapping-template-reference.html ($context.authorizer) and
        # api-gateway-lambda-authorizer-output.html.
        blocks = [
            {"claims": claims, "scopes": ["read", "write"]}, {"claims": claims},
            {"principalId": "user", "stringKey": "value", "numberKey": "1"},
        ]
    elif run.kind == "function_url":
        # urls-invocation.html: only `iam`, with two fields that may be null.
        caller = dict(get(run.main, where + ("iam",)), userId="AIDA2", accessKey="AKIA2")
        blocks = [
            {"iam": caller}, {"iam": dict(caller, cognitoIdentity=None, principalOrgId="o-1")},
            {"iam": {key: value for key, value in caller.items() if value is not None}},
        ]
    else:
        # http-api-lambda-authorizer.html: context keys may hold any JSON.
        blocks = [
            {"jwt": {"claims": claims, "scopes": ["read"]}}, {"jwt": {"claims": claims, "scopes": None}},
            {"lambda": {"text": "v", "number": 1, "yes": True, "list": ["a"], "map": {"a": {"b": "c"}}, "none": None}},
        ]
    for block in blocks:
        run.echo(put(run.main, where, block), "authorizer %s" % clip(dumps(block), 60))


@check("function_url")
def time_epoch_as_string(run):
    # The table in urls-invocation.html shows timeEpoch as a string, while its
    # sample shows a number, so refusing the string only warns.
    event = put(run.main, ("requestContext", "timeEpoch"), "1631055022677")
    accepted, answer = run.driver.either(dumps(event))
    if not accepted:
        raise CheckWarned("timeEpoch as a string, as in the table on AWS's page, is refused: %s" % clip(repr(answer)))
    run.judge(event, run.body_json(answer, "timeEpoch as a string"), "timeEpoch as a string")


# Partial batch response


def bodies(run, texts):
    event = many(run, len(texts))
    for record, text in zip(event["Records"], texts):
        record["body"] = text
    return event


@check("sqs_batch")
def no_failures(run):
    run.batch(bodies(run, ["ok", "fine"]), "no failing record")
    run.batch({"Records": []}, "no records")


@check("sqs_batch")
def some_failures(run):
    run.batch(bodies(run, ["ok", "fail", "ok", "fail", "ok"]), "records 1 and 3 fail")
    run.batch(bodies(run, ["fail", "ok"]), "the first record fails")
    run.batch(bodies(run, ["ok", "fail"]), "the last record fails")


@check("sqs_batch")
def all_failures(run):
    run.batch(bodies(run, ["fail"]), "one failing record")
    run.batch(bodies(run, ["fail"] * 10), "ten failing records")


@check("sqs_batch")
def failure_order(run):
    event = bodies(run, ["fail"] * 4)
    for record, name in zip(event["Records"], ("z", "a", "m", "\u00e9")):
        record["messageId"] = name
    run.batch(event, "ids that are not sorted")


@check("sqs_batch")
def lookalike_bodies(run):
    texts = ["Fail", "FAIL", " fail", "fail ", "failure", "fai", "", "fail\n", '"fail"', "f\u0430il", '{"body":"fail"}']
    run.batch(bodies(run, texts), "bodies that only resemble fail")
    run.batch(bodies(run, texts + ["fail"] + texts), "one failing record among lookalikes")
    escaped = dumps(bodies(run, ["ok", "fail"])).replace('"fail"', '"\\u0066ail"')
    run.batch(escaped, "fail written with an escape")


# HTTP responses


@check(*HTTP)
def response_default(run):
    ask = [("no mode", run.main), ("mode other", run.with_query(run.main, mode="other"))]
    ask.append(("an empty mode", run.with_query(run.main, mode="")))
    ask.append(("mode Status", run.with_query(run.main, mode="Status", code="404")))
    # Contract: a mode of the other payload format is "any other value" here.
    foreign = "cookies" if run.kind == "apigw_rest" else "multi"
    ask.append(("mode %s, which this kind does not have" % foreign, run.with_query(run.main, mode=foreign)))
    ask.append(("no query string at all", dict(run.main, queryStringParameters=None)))
    for what, event in ask:
        run.echo(event, what)


@check(*HTTP)
def response_status(run):
    for code in (200, 201, 204, 302, 404, 500, 599, 100):
        event = run.with_query(run.main, mode="status", code=str(code))
        what = "mode status, code %d" % code
        _, answer = run.send(event, what)
        run.check_response(answer, what, status=code)
        run.judge(event, run.body_json(answer, what), what)


@check(*HTTP)
def response_base64(run):
    raw = b"\xff\xfe\xfd\x80\x00 caf\xc3\xa9"
    cases = [
        ("a text body", "Hello caf\u00e9 \U0001f680", False, "Hello caf\u00e9 \U0001f680".encode("utf-8")),
        ("a body that looks like base64", "aGk=", False, b"aGk="),
        ("a base64 body that is not UTF-8", base64.b64encode(raw).decode(), True, raw),
        ("an empty body", "", False, b""),
        ("a null body", None, False, b""),
        ("a null body, isBase64Encoded true", None, True, b""),
        ("no body", KeyError, False, b""),
    ]
    for name, body, encoded, content in cases:
        event = run.with_query(run.main, mode="base64")
        event.update(body=body, isBase64Encoded=encoded)
        if body is KeyError:
            del event["body"]
        what = "mode base64, %s" % name
        _, answer = run.send(event, what)
        run.check_response(answer, what, mode="base64")
        wanted = base64.b64encode(content).decode()
        if answer.get("body") != wanted:
            raise CheckFailed("%s: expected body %r, saw %s" % (what, wanted, clip(repr(answer.get("body")))))


@check(*HTTP)
def undefined_inputs(run):
    """Contract: any answer or error is fine here, but the process must not
    exit and must serve the next invocation.
    """
    cases = [("mode status without code", run.with_query(run.main, mode="status"))]
    for code in ("", "abc", "4.5", "0x1F4", "2 0 0", "caf\u00e9"):
        cases.append(("mode status, code %r" % code, run.with_query(run.main, mode="status", code=code)))
    for body in ("%%%", "abc", "a", "a===", "caf\u00e9"):
        event = dict(run.with_query(run.main, mode="base64"), body=body, isBase64Encoded=True)
        cases.append(("mode base64, body %r flagged as base64" % body, event))
    for what, event in cases:
        try:
            run.driver.anything(dumps(event))
            run.echo(run.main, "the documented sample afterwards")
            run.driver.same_process()
        except CheckFailed as failure:
            raise CheckFailed("%s: %s" % (what, failure))


def list_mode(run, mode):
    event = run.with_query(run.main, mode=mode)
    what = "mode %s" % mode
    _, answer = run.send(event, what)
    run.check_response(answer, what, mode=mode)
    run.judge(event, run.body_json(answer, what), what)


@check(*V2)
def response_cookies(run):
    list_mode(run, "cookies")


@check("apigw_rest")
def response_multi(run):
    list_mode(run, "multi")


# Running

NAMES = {"message-attributes-sns": "message-attributes"}


def check_names(kinds=KINDS):
    names = []
    for kind in kinds:
        names += ["%s-%s" % (kind, NAMES.get(name, name)) for name, _, applies in CHECKS if kind in applies]
    return names


def run_kind(section, kind, driver, unmodeled, interrupted):
    """Runs every check for one kind. Returns a list of results."""
    results = []
    run = Run(kind, driver, unmodeled)
    for name, function, applies in CHECKS:
        if kind in applies and not interrupted.is_set():

            def body():
                run.notes = []
                driver.begin()
                function(run)
                run.finish()

            results.append(run_check(section, "%s-%s" % (kind, NAMES.get(name, name)), body))
    return results
