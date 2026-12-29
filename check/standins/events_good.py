#!/usr/bin/env python3
"""A correct events probe in Python, used to prove that the check can pass.

It decodes each event into typed fields and encodes those fields again. It
models every field in AWS's documented samples, so its unmodeled list is
empty. events_broken.py subclasses it to plant one bug at a time.
"""

import base64
import http.client
import json
import os
import sys

from good import HandlerError, Probe, reject_constant


class Text:
    def decode(self, value, path):
        if not isinstance(value, str):
            raise HandlerError("InvalidEvent", "%s is not a string" % path)
        return value


class Whole:
    def decode(self, value, path):
        if type(value) is not int:
            raise HandlerError("InvalidEvent", "%s is not an integer" % path)
        return value


class WholeOrText:
    """AWS documents timeEpoch both as a number and as a string."""

    def decode(self, value, path):
        return value if isinstance(value, str) else N.decode(value, path)


class Truth:
    def decode(self, value, path):
        if not isinstance(value, bool):
            raise HandlerError("InvalidEvent", "%s is not a boolean" % path)
        return value


class AnyJson:
    """Arbitrary JSON, kept as it is, nulls included."""

    def decode(self, value, path):
        return value


class ListOf:
    def __init__(self, item):
        self.item = item

    def decode(self, value, path):
        if not isinstance(value, list):
            raise HandlerError("InvalidEvent", "%s is not an array" % path)
        return [None if item is None else self.item.decode(item, "%s[%d]" % (path, i)) for i, item in enumerate(value)]


class MapOf:
    def __init__(self, item):
        self.item = item

    def decode(self, value, path):
        if not isinstance(value, dict):
            raise HandlerError("InvalidEvent", "%s is not an object" % path)
        return {
            key: self.item.decode(item, "%s.%s" % (path, key)) for key, item in value.items() if item is not None
        }


class Struct:
    """A fixed set of fields. Unknown keys are ignored, null means absent."""

    def __init__(self, required=(), **fields):
        self.required = required
        self.fields = {name.replace("__", "-"): field for name, field in fields.items()}

    def decode(self, value, path):
        if not isinstance(value, dict):
            raise HandlerError("InvalidEvent", "%s is not an object" % path)
        for name in self.required:
            if value.get(name) is None:
                raise HandlerError("InvalidEvent", "%s has no %s" % (path, name))
        return {
            name: field.decode(value[name], "%s.%s" % (path, name))
            for name, field in self.fields.items() if value.get(name) is not None
        }


T, N, B, J = Text(), Whole(), Truth(), AnyJson()
TEXTS = MapOf(T)

SQS = Struct(required=("Records",), Records=ListOf(Struct(
    messageId=T, receiptHandle=T, body=T, attributes=TEXTS, md5OfBody=T, eventSource=T, eventSourceARN=T, awsRegion=T,
    messageAttributes=MapOf(Struct(
        stringValue=T, binaryValue=T, stringListValues=ListOf(T), binaryListValues=ListOf(T), dataType=T,
    )),
)))
class SnsMessage(Struct):
    """Reads both spellings of the two URL fields, writes AWS's library names."""

    def decode(self, value, path):
        if isinstance(value, dict):
            value = {{"SigningCertURL": "SigningCertUrl", "UnsubscribeURL": "UnsubscribeUrl"}.get(k, k): v for k, v in value.items()}
        return super().decode(value, path)


SNS = Struct(required=("Records",), Records=ListOf(Struct(
    EventVersion=T, EventSubscriptionArn=T, EventSource=T,
    Sns=SnsMessage(
        SignatureVersion=T, Timestamp=T, Signature=T, SigningCertUrl=T, MessageId=T, Message=T, Type=T,
        UnsubscribeUrl=T, TopicArn=T, Subject=T, MessageAttributes=MapOf(Struct(Type=T, Value=T)),
    ),
)))
S3 = Struct(required=("Records",), Records=ListOf(Struct(
    eventVersion=T, eventSource=T, awsRegion=T, eventTime=T, eventName=T, userIdentity=Struct(principalId=T),
    requestParameters=Struct(sourceIPAddress=T), responseElements=TEXTS,
    s3=Struct(
        s3SchemaVersion=T, configurationId=T, bucket=Struct(name=T, ownerIdentity=Struct(principalId=T), arn=T),
        object=Struct(key=T, size=N, eTag=T, versionId=T, sequencer=T),
    ),
)))
EVENTBRIDGE = Struct(
    version=T, id=T, detail__type=T, source=T, account=T, time=T, region=T, resources=ListOf(T), replay__name=T,
    detail=J,
)
CERTIFICATE = Struct(
    clientCertPem=T, subjectDN=T, issuerDN=T, serialNumber=T, validity=Struct(notBefore=T, notAfter=T)
)
REST = Struct(
    resource=T, path=T, httpMethod=T, headers=TEXTS, multiValueHeaders=MapOf(ListOf(T)), queryStringParameters=TEXTS,
    multiValueQueryStringParameters=MapOf(ListOf(T)), pathParameters=TEXTS, stageVariables=TEXTS, body=T,
    isBase64Encoded=B,
    requestContext=Struct(
        accountId=T, apiId=T, authorizer=MapOf(J), domainName=T, domainPrefix=T, extendedRequestId=T, httpMethod=T,
        path=T, protocol=T, requestId=T, requestTime=T, requestTimeEpoch=N, resourceId=T, resourcePath=T, stage=T,
        identity=Struct(
            accessKey=T, accountId=T, caller=T, cognitoAuthenticationProvider=T, cognitoAuthenticationType=T,
            cognitoIdentityId=T, cognitoIdentityPoolId=T, principalOrgId=T, sourceIp=T, user=T, userAgent=T,
            userArn=T, clientCert=CERTIFICATE,
        ),
    ),
)
HTTP2 = Struct(
    version=T, routeKey=T, rawPath=T, rawQueryString=T, cookies=ListOf(T), headers=TEXTS, queryStringParameters=TEXTS,
    body=T, pathParameters=TEXTS, isBase64Encoded=B, stageVariables=TEXTS,
    requestContext=Struct(
        accountId=T, apiId=T, authentication=Struct(clientCert=CERTIFICATE), domainName=T, domainPrefix=T,
        requestId=T, routeKey=T, stage=T, time=T, timeEpoch=WholeOrText(),
        http=Struct(method=T, path=T, protocol=T, sourceIp=T, userAgent=T),
        authorizer=Struct(**{
            "jwt": Struct(claims=TEXTS, scopes=ListOf(T)),
            "iam": Struct(
                accessKey=T, accountId=T, callerId=T, cognitoIdentity=J, principalOrgId=T, userArn=T, userId=T
            ),
            "lambda": J,
        }),
    ),
)
TYPES = {
    "sqs": SQS, "sqs_batch": SQS, "sns": SNS, "s3": S3, "eventbridge": EVENTBRIDGE, "apigw_rest": REST,
    "apigw_http": HTTP2, "function_url": HTTP2,
}


class EventsProbe(Probe):
    kind = None

    connection = None

    def call(self, method, path, body=None, headers=None, timeout=None):
        """One connection for all calls. The events checks make thousands, and
        a new connection for each would use up the host's local ports.
        """
        if self.connection is None:
            self.connection = http.client.HTTPConnection(self.address)
        self.connection.request(method, path, body=body, headers=headers or {})
        response = self.connection.getresponse()
        return response.status, response.headers, response.read()

    def handle(self, invocation, body):
        return self.answer(self.decode(self.parse(body)))

    def parse(self, body):
        try:
            return json.loads(body.decode("utf-8"), parse_constant=reject_constant)
        except ValueError as error:
            raise HandlerError("InvalidEvent", "payload is not valid JSON: %s" % error)

    def decode(self, value):
        return TYPES[self.kind].decode(value, "event")

    def echo(self, event):
        """The typed value under AWS's field names. Absent fields stay out."""
        return event

    def echo_text(self, event):
        return json.dumps(self.echo(event), ensure_ascii=False)

    def answer(self, event):
        if self.kind == "sqs_batch":
            return self.batch(event)
        if self.kind in ("apigw_rest", "apigw_http", "function_url"):
            return self.respond(event)
        return self.echo(event)

    def fails(self, body):
        return body == "fail"

    def batch(self, event):
        failed = [record["messageId"] for record in event["Records"] if self.fails(record.get("body"))]
        return {"batchItemFailures": [{"itemIdentifier": name} for name in failed]}

    def respond(self, event):
        query = event.get("queryStringParameters") or {}
        mode = query.get("mode")
        if mode == "base64":
            return {"statusCode": 200, "body": self.encode_body(event), "isBase64Encoded": True}
        response = {
            "statusCode": 200, "headers": {"content-type": "application/json"}, "body": self.echo_text(event),
            "isBase64Encoded": False,
        }
        if mode == "status":
            response["statusCode"] = self.status(query.get("code"))
        if mode == "cookies" and self.has_cookies():
            response["cookies"] = ["a=1", "b=2"]
        if mode == "multi" and self.has_multi():
            response["multiValueHeaders"] = {"set-cookie": ["a=1", "b=2"]}
        return response

    def status(self, code):
        try:
            return int(code)
        except (TypeError, ValueError):
            raise HandlerError("BadRequest", "code is not an integer")

    def has_cookies(self):
        return self.kind != "apigw_rest"

    def has_multi(self):
        return self.kind == "apigw_rest"

    def encode_body(self, event):
        body = event.get("body") or ""
        content = self.decode_body(body) if event.get("isBase64Encoded") else body.encode("utf-8")
        return base64.b64encode(content).decode("ascii")

    def decode_body(self, body):
        try:
            return base64.b64decode(body, validate=True)
        except ValueError:
            raise HandlerError("BadRequest", "body is not valid base64")

    def init_failure(self):
        self.call(
            "POST", "/2018-06-01/runtime/init/error",
            self.encode(self.error_body("InitFailed", "PROBE_EVENT is not a known event kind")),
            self.error_headers("InitFailed"),
        )
        sys.exit(1)

    def run(self):
        self.kind = os.environ.get("PROBE_EVENT")
        if self.kind not in TYPES:
            self.init_failure()
        super().run()


if __name__ == "__main__":
    EventsProbe().run()
