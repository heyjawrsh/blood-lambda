#!/usr/bin/env python3
"""Broken events probes. Each class plants one bug in events_good.py.

The environment variable STANDIN_BREAK picks the class by its `name`.
"""

import base64
import copy
import json
import os

from events_good import EventsProbe, HandlerError


def records(event):
    return event.get("Records") or []


class Echo(EventsProbe):
    """Base for bugs that change the typed echo."""

    def echo(self, event):
        event = copy.deepcopy(event)
        self.change(event)
        return event

    def change(self, event):
        raise NotImplementedError


# Correct in another way


class WritesNulls(Echo):
    """Allowed: absent optional fields come back as null."""

    name = "writes-nulls"

    def change(self, event):
        for record in records(event):
            record.setdefault("awsRegion", None)
            if "attributes" in record:
                record["attributes"].setdefault("MessageGroupId", None)
        if "requestContext" in event:
            for name in ("pathParameters", "stageVariables", "body"):
                event.setdefault(name, None)

    def respond(self, event):
        response = super().respond(event)
        for name in ("headers", "multiValueHeaders" if self.has_multi() else "cookies"):
            response.setdefault(name, None)
        return response


class Partial(Echo):
    """Allowed only with unmodeled-some.json: leaves out the paths it lists."""

    name = "partial"

    def change(self, event):
        for record in records(event):
            for attribute in (record.get("messageAttributes") or {}).values():
                attribute.pop("binaryListValues", None)
                attribute.pop("stringListValues", None)
            record.get("Sns", {}).pop("SignatureVersion", None)
            record.get("s3", {}).get("bucket", {}).pop("ownerIdentity", None)
        context = event.get("requestContext") or {}
        if self.kind == "eventbridge":
            event.pop("version", None)
        elif self.kind == "apigw_rest":
            ((context.get("identity") or {}).get("clientCert") or {}).pop("validity", None)
            for name in event.get("multiValueHeaders") or {}:
                event["multiValueHeaders"][name] = []
        elif self.kind == "apigw_http":
            context.pop("authentication", None)
        elif self.kind == "function_url" and "iam" in (context.get("authorizer") or {}):
            context["authorizer"]["iam"] = {}


class PartialDropsMore(Partial):
    """One lost field next to the listed ones, in the same objects."""

    name = "partial-drops-more"

    def change(self, event):
        super().change(event)
        for record in records(event):
            for attribute in (record.get("messageAttributes") or {}).values():
                attribute.pop("dataType", None)
            record.get("Sns", {}).pop("Signature", None)
            record.get("s3", {}).get("bucket", {}).pop("arn", None)
        context = event.get("requestContext") or {}
        if self.kind == "eventbridge":
            event.pop("region", None)
        elif self.kind == "apigw_rest":
            ((context.get("identity") or {}).get("clientCert") or {}).pop("issuerDN", None)
        elif context:
            context.pop("domainPrefix", None)


class PartialMangles(Echo):
    """A listed path may be missing. It may not come back wrong."""

    name = "partial-mangles"

    def change(self, event):
        for record in records(event):
            for attribute in (record.get("messageAttributes") or {}).values():
                attribute["binaryListValues"] = ["made up"]


# Typed echo


class PassThrough(EventsProbe):
    """Returns the payload it got instead of the typed value."""

    name = "passes-payload-through"

    def handle(self, invocation, body):
        self.payload = self.parse(body)
        return self.answer(self.decode(self.payload))

    def echo(self, event):
        return self.payload


class DropsField(Echo):
    name = "drops-documented-field"

    def change(self, event):
        for record in records(event):
            record.pop("md5OfBody", None)
            record.get("Sns", {}).pop("TopicArn", None)
            record.get("s3", {}).get("object", {}).pop("eTag", None)
        event.pop("account", None)
        (event.get("requestContext") or {}).pop("domainName", None)


class DropsVersionId(Echo):
    """Fits the Lambda guide's S3 sample, which has no versionId."""

    name = "drops-version-id"

    def change(self, event):
        for record in records(event):
            record["s3"]["object"].pop("versionId", None)


class InventsText(Echo):
    name = "invents-empty-string"

    def change(self, event):
        for record in records(event):
            if "attributes" in record:
                record["attributes"].setdefault("MessageGroupId", "")
            if "Sns" in record:
                record["Sns"].setdefault("Subject", "")
            if "s3" in record:
                record["s3"]["object"].setdefault("versionId", "")
        if self.kind == "eventbridge":
            event.setdefault("replay-name", "")
        if "requestContext" in event:
            event.setdefault("body", "")


class InventsZero(Echo):
    name = "invents-zero"

    def change(self, event):
        for record in records(event):
            record.get("s3", {}).get("object", {}).setdefault("size", 0)
        context = event.get("requestContext")
        if context:
            context.setdefault("requestTimeEpoch" if self.kind == "apigw_rest" else "timeEpoch", 0)


class InventsEmptyObject(Echo):
    name = "invents-empty-object"

    def change(self, event):
        for name in ("pathParameters", "stageVariables"):
            event.setdefault(name, {})


class WrongCase(Echo):
    name = "wrong-key-case"

    def change(self, event):
        for record in records(event):
            for old, new in (("messageId", "MessageId"), ("EventSource", "eventSource"), ("eventName", "EventName")):
                if old in record:
                    record[new] = record.pop(old)
        for old, new in (("detail-type", "detailType"), ("isBase64Encoded", "IsBase64Encoded")):
            if old in event:
                event[new] = event.pop(old)


class FirstRecordOnly(Echo):
    name = "first-record-only"

    def change(self, event):
        del event["Records"][1:]


class ReversesRecords(Echo):
    name = "reverses-records"

    def change(self, event):
        event["Records"].reverse()


class SortsRecords(EventsProbe):
    """Keeps the order of the samples, but not of ten records."""

    name = "sorts-records"

    def echo(self, event):
        def name(record):
            place = record.get("Sns") or (record.get("s3") or {}).get("object") or record
            return place.get("MessageId") or place.get("key") or place.get("messageId") or ""

        return dict(event, Records=sorted(event["Records"], key=name))


class StrictKeys(EventsProbe):
    name = "fails-on-unknown-key"

    def decode(self, value):
        if "zzFuture" in json.dumps(value):
            raise HandlerError("InvalidEvent", "unknown field")
        return super().decode(value)


class StrictNested(EventsProbe):
    """Tolerates unknown keys at the root only."""

    name = "fails-on-nested-unknown"

    def decode(self, value):
        if isinstance(value, dict):
            inner = {key: item for key, item in value.items() if not key.startswith("zzFuture")}
            if "zzFuture" in json.dumps(inner):
                raise HandlerError("InvalidEvent", "unknown field")
        return super().decode(value)


class FailsOnNull(EventsProbe):
    name = "fails-on-null"

    def parse(self, body):
        event = super().parse(body)
        # The samples hold nulls themselves, so only look where they have none.
        if isinstance(event, dict):
            spots = [event.get("replay-name", 0), event.get("body", 0), event.get("cookies", 0)]
            for record in event.get("Records") if isinstance(event.get("Records"), list) else []:
                if isinstance(record, dict):
                    for name, field in (("attributes", "MessageGroupId"), ("Sns", "Subject")):
                        if isinstance(record.get(name), dict):
                            spots.append(record[name].get(field, 0))
                    if isinstance(record.get("s3"), dict) and isinstance(record["s3"].get("object"), dict):
                        spots.append(record["s3"]["object"].get("versionId", 0))
            if None in spots:
                raise HandlerError("InvalidEvent", "unexpected null")
        return event


class FailsOnAbsent(EventsProbe):
    name = "needs-optional-field"

    def decode(self, value):
        event = super().decode(value)
        for record in records(event):
            if "Sns" in record and "Subject" not in record["Sns"]:
                raise HandlerError("InvalidEvent", "no Subject")
            if "s3" in record and "size" not in record["s3"]["object"]:
                raise HandlerError("InvalidEvent", "no size")
        if "requestContext" in event and "body" not in event:
            raise HandlerError("InvalidEvent", "no body")
        return event


class ParsesNumbers(Echo):
    name = "parses-numeric-strings"

    def change(self, event):
        for record in records(event):
            attributes = record.get("attributes") or {}
            for key, value in attributes.items():
                if value.isdigit():
                    attributes[key] = int(value)
        for name in ("account", "version"):
            if isinstance(event.get(name), str) and event[name].isdigit():
                event[name] = int(event[name])


class NumberAttributes(Echo):
    name = "tidies-number-attributes"

    def change(self, event):
        for record in records(event):
            for item in (record.get("messageAttributes") or {}).values():
                if item.get("dataType", "").startswith("Number"):
                    item["stringValue"] = "%g" % float(item["stringValue"])
            for item in (record.get("Sns", {}).get("MessageAttributes") or {}).values():
                if item.get("Type") == "Number":
                    item["Value"] = "%g" % float(item["Value"])


class LosesNonAscii(EventsProbe):
    name = "loses-non-ascii"

    def echo(self, event):
        return json.loads(json.dumps(event, ensure_ascii=False).encode("ascii", "replace").decode())


class LosesEscapes(EventsProbe):
    name = "loses-escapes"

    def echo(self, event):
        return json.loads(json.dumps(event).replace("\\\\", "/"))


class ShortText(Echo):
    name = "text-buffer-64k"

    def change(self, event):
        for record in records(event):
            for holder, key in ((record, "body"), (record.get("Sns", {}), "Message")):
                if isinstance(holder.get(key), str):
                    holder[key] = holder[key][:65536]
        for holder, key in ((event, "body"),):
            if isinstance(holder.get(key), str):
                holder[key] = holder[key][:65536]
        if isinstance(event.get("detail"), dict):
            event["detail"] = {k: v[:65536] if isinstance(v, str) else v for k, v in event["detail"].items()}


class ShortKey(Echo):
    name = "s3-key-buffer-512"

    def change(self, event):
        for record in records(event):
            item = record["s3"]["object"]
            if "key" in item:
                item["key"] = item["key"][:512]


class DefaultsMissing(Echo):
    """Fills in fields that AWS always sends when they are missing."""

    name = "fills-in-missing-fields"

    def change(self, event):
        for record in records(event):
            record.setdefault("eventSource" if "Sns" not in record else "EventSource", "aws")
        if self.kind == "eventbridge":
            event.setdefault("account", "")


class DropsEmpty(EventsProbe):
    """Leaves out empty strings and zeros, as if they were absent."""

    name = "drops-empty-values"

    def echo(self, event):
        def clean(value):
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items() if v not in ("", 0) or isinstance(v, bool)}
            return [clean(item) for item in value] if isinstance(value, list) else value

        return clean(event)


class DecodesKeys(Echo):
    name = "decodes-s3-keys"

    def change(self, event):
        for record in records(event):
            item = record["s3"]["object"]
            if "key" in item:
                item["key"] = item["key"].replace("+", " ")


class DropsBodyLater(Echo):
    """Echoes AWS's sample, but loses other bodies."""

    name = "keeps-only-sample-body"

    def change(self, event):
        for record in records(event):
            if record.get("body") != "Test message.":
                record.pop("body", None)


class DetailLosesNull(Echo):
    name = "detail-loses-null"

    def change(self, event):
        if isinstance(event.get("detail"), dict):
            event["detail"] = {key: value for key, value in event["detail"].items() if value is not None}


class DetailFloats(Echo):
    name = "detail-numbers-as-floats"

    def change(self, event):
        if "detail" in event:
            event["detail"] = json.loads(json.dumps(event["detail"]), parse_int=lambda text: int(float(text)))


class DetailClamps(Echo):
    """Exact up to 64 bits, wrong beyond. Only worth a warning."""

    name = "detail-clamps-to-int64"

    def change(self, event):
        if "detail" in event:
            event["detail"] = json.loads(json.dumps(event["detail"]), parse_int=lambda n: min(int(n), 2**63 - 1))


class LastValueOnly(Echo):
    name = "keeps-last-repeated-value"

    def change(self, event):
        for name in ("multiValueHeaders", "multiValueQueryStringParameters"):
            for key, values in (event.get(name) or {}).items():
                event[name][key] = values[-1:]


class DecodesBody(Echo):
    name = "echo-decodes-base64-body"

    def change(self, event):
        if event.get("isBase64Encoded") and event.get("body"):
            event["body"] = base64.b64decode(event["body"]).decode("utf-8", "replace")


class ChangesAuthorizer(Echo):
    name = "changes-authorizer"

    def change(self, event):
        authorizer = (event.get("requestContext") or {}).get("authorizer") or {}
        holder = authorizer.get("jwt") or authorizer
        if holder.get("claims"):
            holder["claims"] = {key.replace(":", "_"): value for key, value in holder["claims"].items()}
        if (authorizer.get("iam") or {}).get("userId") == "AIDA2":
            authorizer["iam"]["userId"] = "aida2"


class NoClaims(Echo):
    """The REST sample shows claims as null only. Worth a warning."""

    name = "no-authorizer-claims"

    def change(self, event):
        if self.kind == "apigw_rest":
            ((event.get("requestContext") or {}).get("authorizer") or {}).pop("claims", None)


class KnownMapKeys(Echo):
    """Keeps only the entries of AWS's sample in some maps."""

    name = "drops-new-map-entries"

    def change(self, event):
        maps = [event.get("headers"), event.get("multiValueHeaders")]
        for record in records(event):
            maps += [record.get("messageAttributes"), record.get("responseElements")]
            maps.append(record.get("Sns", {}).get("MessageAttributes"))
        for entries in maps:
            (entries or {}).pop("added-entry", None)


class OddMapEntries(EventsProbe):
    """Base: treats a map entry of the wrong type in its own way."""

    def decode(self, value):
        self.odd = []

        def scan(item, path):
            if isinstance(item, dict):
                for key in list(item):
                    if key == "added-entry" and self.is_odd(item[key], path):
                        self.odd.append((path, item.pop(key)))
                    else:
                        scan(item[key], path + (key,))
            elif isinstance(item, list):
                for index, entry in enumerate(item):
                    scan(entry, path + (index,))

        scan(value, ())
        return super().decode(value)

    @staticmethod
    def is_odd(value, path):
        if path[-1].startswith("multiValue"):
            return not isinstance(value, list) or not all(isinstance(item, str) for item in value)
        return not isinstance(value, dict if path[-1].lower().startswith("message") else str)

    def echo(self, event):
        event = copy.deepcopy(event)
        for path, value in self.odd:
            place = event
            for step in path:
                place = place[step]
            self.add(place, value)
        return event


class EchoesOddEntries(OddMapEntries):
    """Allowed: an entry of another type comes back as it was."""

    name = "echoes-odd-map-entries"

    def add(self, place, value):
        place["added-entry"] = value


class ConvertsOddEntries(OddMapEntries):
    name = "converts-map-entries"

    def add(self, place, value):
        place["added-entry"] = json.dumps(value)


class DropsOddEntries(OddMapEntries):
    """Loses an entry without a word. Worth a warning."""

    name = "drops-odd-map-entries"

    def add(self, place, value):
        pass


class OneSpelling(EventsProbe):
    """Knows only the spelling in AWS's sample."""

    name = "one-url-spelling"

    def parse(self, body):
        event = super().parse(body)
        found = event.get("Records") if isinstance(event, dict) else None
        for record in found if isinstance(found, list) else []:
            if isinstance(record, dict) and isinstance(record.get("Sns"), dict):
                record["Sns"].pop("SigningCertUrl", None)
        return event


class BothSpellings(Echo):
    name = "both-url-spellings"

    def change(self, event):
        for record in records(event):
            if record.get("Sns", {}).get("SigningCertUrl"):
                record["Sns"]["SigningCertURL"] = record["Sns"]["SigningCertUrl"]


class NoVariables(Echo):

    name = "no-stage-variables"

    def change(self, event):
        event.pop("stageVariables", None)


class NoBinaryValue(Echo):
    """AWS's sample shows no binaryValue. Worth a warning."""

    name = "no-binary-value"

    def change(self, event):
        for record in records(event):
            for item in (record.get("messageAttributes") or {}).values():
                item.pop("binaryValue", None)


class WholeEpochOnly(EventsProbe):
    """Refuses the string form that only AWS's table shows."""

    name = "epoch-number-only"

    def parse(self, body):
        event = super().parse(body)
        if isinstance(event, dict) and isinstance(event.get("requestContext"), dict):
            if isinstance(event["requestContext"].get("timeEpoch"), str):
                raise HandlerError("InvalidEvent", "timeEpoch is not a number")
        return event


class RecordsOptional(EventsProbe):
    name = "accepts-no-records"

    def decode(self, value):
        return {} if value == {} else super().decode(value)

    def batch(self, event):
        return super().batch({"Records": records(event)})


class FailsOnSituational(EventsProbe):
    name = "fails-on-glacier-block"

    def decode(self, value):
        if "glacierEventData" in json.dumps(value):
            raise HandlerError("InvalidEvent", "unknown block")
        return super().decode(value)


# Bad events


class AcceptsWrongTypes(EventsProbe):
    """Turns a field of the wrong type into an absent one."""

    name = "accepts-wrong-types"

    def decode(self, value):
        while True:
            try:
                return super().decode(value)
            except HandlerError:
                if not isinstance(value, dict):
                    raise
                return {"Records": []} if "Records" in value else {}


class WrongTopLevel(EventsProbe):
    name = "accepts-any-top-level"

    def decode(self, value):
        return super().decode(value if isinstance(value, dict) else {"Records": []})


class IgnoresTrailing(EventsProbe):
    name = "ignores-trailing-text"

    def parse(self, body):
        try:
            return json.JSONDecoder().raw_decode(body.decode("utf-8"))[0]
        except ValueError as error:
            raise HandlerError("InvalidEvent", str(error))


class WrongErrorType(EventsProbe):
    name = "bad-event-wrong-type"

    def send_error(self, invocation, error_type, message):
        super().send_error(invocation, "DecodeError", message)


class NoErrorHeader(EventsProbe):
    name = "bad-event-no-header"

    def error_headers(self, error_type):
        return {}


class ExitsAfterBadEvent(EventsProbe):
    name = "exits-after-bad-event"

    def after_error(self):
        os._exit(1)


# Partial batch response


class BatchWrongIds(EventsProbe):
    name = "batch-wrong-ids"

    def batch(self, event):
        failed = [r["receiptHandle"] for r in event["Records"] if self.fails(r.get("body"))]
        return {"batchItemFailures": [{"itemIdentifier": name} for name in failed]}


class BatchPrefix(EventsProbe):
    name = "batch-counts-failure"

    def fails(self, body):
        return bool(body) and body.startswith("fail")


class BatchLoose(EventsProbe):
    name = "batch-ignores-case"

    def fails(self, body):
        return bool(body) and body.strip().lower() == "fail"


class BatchSorted(EventsProbe):
    name = "batch-sorts-ids"

    def batch(self, event):
        answer = super().batch(event)
        answer["batchItemFailures"].sort(key=lambda item: item["itemIdentifier"])
        return answer


class BatchFirstOnly(EventsProbe):
    name = "batch-first-failure-only"

    def batch(self, event):
        return {"batchItemFailures": super().batch(event)["batchItemFailures"][:1]}


class BatchNull(EventsProbe):
    name = "batch-null-when-none"

    def batch(self, event):
        return {"batchItemFailures": super().batch(event)["batchItemFailures"] or None}


class BatchNeedsBody(EventsProbe):
    """Reports a missing body with an error of another type."""

    name = "batch-needs-body"

    def batch(self, event):
        if any("body" not in record for record in event["Records"]):
            raise HandlerError("KeyError", "body")
        return super().batch(event)


class BatchNewEntry(EventsProbe):
    name = "batch-fails-on-new-entry"

    def decode(self, value):
        if "added-entry" in json.dumps(value):
            raise HandlerError("InvalidEvent", "unknown entry")
        return super().decode(value)


class BatchPlainIds(EventsProbe):
    name = "batch-plain-ids"

    def batch(self, event):
        return {"batchItemFailures": [item["itemIdentifier"] for item in super().batch(event)["batchItemFailures"]]}


# HTTP responses


class Response(EventsProbe):
    """Base for bugs that change the HTTP response."""

    def respond(self, event):
        response = super().respond(event)
        self.change(response, (event.get("queryStringParameters") or {}).get("mode"))
        return response

    def change(self, response, mode):
        raise NotImplementedError


class BodyAsObject(Response):
    name = "body-as-object"

    def change(self, response, mode):
        if mode != "base64":
            response["body"] = json.loads(response["body"])


class NoContentType(Response):
    name = "no-content-type"

    def change(self, response, mode):
        if mode is None:
            response.pop("headers", None)


class StatusAsText(EventsProbe):
    name = "status-as-string"

    def status(self, code):
        return code


class StatusIgnored(EventsProbe):
    name = "status-ignored"

    def status(self, code):
        return 200


class DoubleBase64(Response):
    name = "base64-encodes-twice"

    def change(self, response, mode):
        if mode == "base64":
            response["body"] = base64.b64encode(response["body"].encode()).decode()


class Base64NotDecoded(EventsProbe):
    """Encodes a base64 request body as if it were text."""

    name = "base64-skips-decoding"

    def encode_body(self, event):
        return base64.b64encode((event.get("body") or "").encode()).decode()


class Base64NoFlag(Response):
    name = "base64-no-flag"

    def change(self, response, mode):
        if mode == "base64":
            del response["isBase64Encoded"]


class ExitsOnBadCode(EventsProbe):
    name = "exits-on-bad-code"

    def status(self, code):
        return int(code) if str(code).isdigit() else os._exit(1)


class ExitsOnBadBase64(EventsProbe):
    name = "exits-on-bad-base64"

    def decode_body(self, body):
        try:
            return super().decode_body(body)
        except HandlerError:
            os._exit(1)


class CookiesOnRest(EventsProbe):
    name = "cookies-on-rest"

    def has_cookies(self):
        return True


class NoMulti(EventsProbe):
    name = "multi-missing-on-rest"

    def has_multi(self):
        return False


class NoCookies(EventsProbe):
    name = "cookies-missing"

    def has_cookies(self):
        return False


class CookiesAsText(Response):
    name = "cookies-joined"

    def change(self, response, mode):
        if response.get("cookies"):
            response["cookies"] = "; ".join(response["cookies"])


class EmptyPlaceholders(Response):
    name = "empty-placeholders"

    def change(self, response, mode):
        response.setdefault("multiValueHeaders" if self.has_multi() else "cookies", {} if self.has_multi() else [])


# Startup


class ServesUnknownKind(EventsProbe):
    name = "serves-unknown-kind"

    def init_failure(self):
        self.kind = "sqs"


class DefaultsWhenUnset(EventsProbe):
    name = "defaults-when-unset"

    def init_failure(self):
        if self.kind is not None:
            super().init_failure()
        self.kind = "sqs"


class KindAnyCase(EventsProbe):
    name = "kind-any-case"

    def run(self):
        os.environ["PROBE_EVENT"] = os.environ.get("PROBE_EVENT", "").lower()
        super().run()


def every_variant(base=EventsProbe):
    for variant in base.__subclasses__():
        if "name" in vars(variant):
            yield variant
        yield from every_variant(variant)


if __name__ == "__main__":
    {variant.name: variant for variant in every_variant()}[os.environ["STANDIN_BREAK"]]().run()
