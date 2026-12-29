"""Tests the events sections: part of `run.sh --prove`.

Works like prove.py. Each broken stand-in runs only for the kinds its bug
concerns, and the checks named for it must catch it. The unmodeled list is
proved both ways: it exempts the paths it lists, and nothing else.
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from events_checks import KINDS, check_names
from prove import Children, artifact_rows, build_image, judge
from section_events import STARTUP
import section_rie

HERE = os.path.dirname(os.path.abspath(__file__))
NONE = os.path.join("standins", "unmodeled-none.json")
SOME = os.path.join("standins", "unmodeled-some.json")
ALL = "sqs sqs_batch sns s3 eventbridge apigw_rest apigw_http function_url startup"
ECHO = "sqs sns s3 eventbridge apigw_rest apigw_http function_url"
WEB = "apigw_rest apigw_http function_url"


def each(kinds, *checks):
    return ["%s-%s" % (kind, name) for kind in kinds.split() for name in checks]


# Stand-in, unmodeled list, kinds to run, expected verdict, checks that must
# catch it. Rows with "fake only" cannot be seen through the emulator.
ROWS = [
    ("good", NONE, ALL, "pass", []),
    ("good", SOME, ECHO, "pass", []),
    ("writes-nulls", NONE, ECHO, "pass", []),
    ("echoes-odd-map-entries", NONE, "sqs sns s3 " + WEB, "pass", []),
    ("partial", SOME, ECHO, "pass", []),
    ("partial", NONE, ECHO, "FAIL", each(ECHO, "documented-sample")),
    ("partial-drops-more", SOME, ECHO, "FAIL", each(ECHO, "documented-sample")),
    ("partial-mangles", SOME, "sqs", "FAIL", each("sqs", "documented-sample")),
    # Typed echo
    ("passes-payload-through", NONE, ECHO, "FAIL", each(ECHO, "unknown-keys")),
    ("drops-documented-field", NONE, ECHO, "FAIL", each(ECHO, "documented-sample")),
    ("drops-version-id", NONE, "s3", "FAIL", each("s3", "documented-sample", "delete-marker")),
    ("invents-empty-string", NONE, ECHO, "FAIL",
     each("sqs s3 eventbridge", "documented-sample") + each("sns " + WEB, "optional-fields")),
    ("invents-zero", NONE, "s3 " + WEB, "FAIL", each("s3", "delete-marker") + each("s3 " + WEB, "any-field-missing")),
    ("fills-in-missing-fields", NONE, "sqs sns eventbridge", "FAIL", each("sqs sns eventbridge", "any-field-missing")),
    ("invents-empty-object", NONE, WEB, "FAIL",
     each("apigw_rest function_url", "documented-sample") + each("apigw_http", "optional-fields")),
    ("wrong-key-case", NONE, ECHO, "FAIL", each(ECHO, "documented-sample")),
    ("first-record-only", NONE, "sqs sns s3", "FAIL", each("sqs sns s3", "many-records")),
    ("reverses-records", NONE, "sqs sns s3", "FAIL", each("sqs sns s3", "many-records")),
    ("sorts-records", NONE, "sqs sns s3", "FAIL", each("sqs sns s3", "many-records")),
    ("fails-on-unknown-key", NONE, ALL, "FAIL", each(" ".join(KINDS), "unknown-keys")),
    ("fails-on-nested-unknown", NONE, "sqs sns s3 " + WEB, "FAIL", each("sqs sns s3 " + WEB, "unknown-keys")),
    ("fails-on-null", NONE, ECHO, "FAIL", each(ECHO, "optional-fields")),
    ("needs-optional-field", NONE, "sns s3 " + WEB, "FAIL",
     each("sns " + WEB, "optional-fields") + each("s3", "delete-marker")),
    ("fails-on-glacier-block", NONE, "s3", "FAIL", each("s3", "situational-blocks")),
    ("parses-numeric-strings", NONE, "sqs eventbridge", "FAIL", each("sqs eventbridge", "documented-sample")),
    ("tidies-number-attributes", NONE, "sqs sns", "FAIL", each("sqs sns", "message-attributes")),
    ("loses-non-ascii", NONE, ECHO, "FAIL", each(ECHO, "non-ascii-text")),
    ("loses-escapes", NONE, ECHO, "FAIL", each(ECHO, "escaped-text")),
    ("text-buffer-64k", NONE, "sqs sns eventbridge " + WEB, "FAIL", each("sqs sns eventbridge " + WEB, "long-text")),
    ("s3-key-buffer-512", NONE, "s3", "FAIL", each("s3", "long-text")),
    ("drops-empty-values", NONE, ECHO, "FAIL", each(ECHO, "empty-and-zero-values")),
    ("decodes-s3-keys", NONE, "s3", "FAIL", each("s3", "url-encoded-key")),
    ("keeps-only-sample-body", NONE, "sqs", "FAIL", each("sqs", "many-records", "non-ascii-text")),
    ("detail-loses-null", NONE, "eventbridge", "FAIL", each("eventbridge", "detail-unchanged")),
    ("detail-numbers-as-floats", NONE, "eventbridge", "FAIL", each("eventbridge", "detail-unchanged")),
    ("keeps-last-repeated-value", NONE, "apigw_rest", "FAIL", each("apigw_rest", "documented-sample", "repeated-values")),
    ("echo-decodes-base64-body", NONE, WEB, "FAIL", each(WEB, "request-bodies")),
    ("changes-authorizer", NONE, WEB, "FAIL", each(WEB, "authorizers")),
    ("no-stage-variables", NONE, "apigw_rest apigw_http", "FAIL",
     each("apigw_rest apigw_http", "path-and-stage-variables")),
    ("drops-new-map-entries", NONE, "sqs sns s3 " + WEB, "FAIL", each("sqs sns s3 " + WEB, "added-map-entries")),
    ("converts-map-entries", NONE, "sqs sns s3 " + WEB, "FAIL", each("sqs sns s3 " + WEB, "added-map-entries")),
    ("one-url-spelling", NONE, "sns", "FAIL", each("sns", "url-field-spellings")),
    ("both-url-spellings", NONE, "sns", "FAIL", each("sns", "documented-sample", "url-field-spellings")),
    # Bad events
    ("accepts-wrong-types", NONE, " ".join(KINDS), "FAIL", each(" ".join(KINDS), "wrong-field-type")),
    ("accepts-no-records", NONE, "sqs sqs_batch sns s3", "FAIL", each("sqs sqs_batch sns s3", "missing-records")),
    ("accepts-any-top-level", NONE, " ".join(KINDS), "FAIL", each(" ".join(KINDS), "wrong-top-level-type", "keeps-serving")),
    ("ignores-trailing-text", NONE, " ".join(KINDS), "FAIL", each(" ".join(KINDS), "not-json")),
    ("bad-event-wrong-type", NONE, " ".join(KINDS), "FAIL", each(" ".join(KINDS), "not-json")),
    ("bad-event-no-header", NONE, " ".join(KINDS), "fake only", each(" ".join(KINDS), "not-json")),
    ("exits-after-bad-event", NONE, " ".join(KINDS), "FAIL", each(" ".join(KINDS), "keeps-serving")),
    # Partial batch response
    ("batch-wrong-ids", NONE, "sqs_batch", "FAIL", each("sqs_batch", "some-failures", "all-failures")),
    ("batch-counts-failure", NONE, "sqs_batch", "FAIL", each("sqs_batch", "lookalike-bodies")),
    ("batch-ignores-case", NONE, "sqs_batch", "FAIL", each("sqs_batch", "lookalike-bodies")),
    ("batch-sorts-ids", NONE, "sqs_batch", "FAIL", each("sqs_batch", "failure-order")),
    ("batch-first-failure-only", NONE, "sqs_batch", "FAIL", each("sqs_batch", "some-failures", "all-failures")),
    ("batch-null-when-none", NONE, "sqs_batch", "FAIL",
     each("sqs_batch", "no-failures", "documented-sample", "optional-fields", "empty-and-zero-values",
          "non-ascii-text", "escaped-text", "long-text", "many-records")),
    ("batch-plain-ids", NONE, "sqs_batch", "FAIL", each("sqs_batch", "some-failures")),
    ("batch-fails-on-new-entry", NONE, "sqs_batch", "FAIL", each("sqs_batch", "added-map-entries")),
    ("batch-needs-body", NONE, "sqs_batch", "FAIL", each("sqs_batch", "any-field-missing")),
    # HTTP responses
    ("body-as-object", NONE, WEB, "FAIL", each(WEB, "response-default", "documented-sample")),
    ("no-content-type", NONE, WEB, "FAIL", each(WEB, "response-default")),
    ("status-as-string", NONE, WEB, "FAIL", each(WEB, "response-status")),
    ("status-ignored", NONE, WEB, "FAIL", each(WEB, "response-status")),
    ("base64-encodes-twice", NONE, WEB, "FAIL", each(WEB, "response-base64")),
    ("base64-skips-decoding", NONE, WEB, "FAIL", each(WEB, "response-base64")),
    ("base64-no-flag", NONE, WEB, "FAIL", each(WEB, "response-base64")),
    ("exits-on-bad-code", NONE, WEB, "FAIL", each(WEB, "undefined-inputs")),
    ("exits-on-bad-base64", NONE, WEB, "FAIL", each(WEB, "undefined-inputs")),
    ("cookies-on-rest", NONE, "apigw_rest", "FAIL", each("apigw_rest", "response-default")),
    ("multi-missing-on-rest", NONE, "apigw_rest", "FAIL", each("apigw_rest", "response-multi")),
    ("cookies-missing", NONE, "apigw_http function_url", "FAIL", each("apigw_http function_url", "response-cookies")),
    ("cookies-joined", NONE, "apigw_http function_url", "FAIL", each("apigw_http function_url", "response-cookies")),
    ("empty-placeholders", NONE, WEB, "FAIL", each(WEB, "response-default")),
    # Startup
    ("serves-unknown-kind", NONE, "startup", "FAIL", ["startup-no-kind", "startup-unknown-kind"]),
    ("defaults-when-unset", NONE, "startup", "FAIL", ["startup-no-kind"]),
    ("kind-any-case", NONE, "startup", "FAIL", ["startup-wrong-case"]),
    # Allowed, but worth a warning
    ("no-authorizer-claims", NONE, "apigw_rest", "warn", each("apigw_rest", "authorizers")),
    ("drops-odd-map-entries", NONE, "sqs sns s3 " + WEB, "warn", each("sqs sns s3 " + WEB, "added-map-entries")),
    ("no-binary-value", NONE, "sqs", "warn", each("sqs", "message-attributes")),
    ("detail-clamps-to-int64", NONE, "eventbridge", "warn", each("eventbridge", "detail-beyond-int64")),
    ("epoch-number-only", NONE, "function_url", "warn", each("function_url", "time-epoch-as-string")),
]


def one_kind(rows):
    """The rows for `events-rie`, where a container per kind is slow.

    Both sections share the check functions, and `events-fake` proves them for
    every kind. Here each bug runs for one kind that shows it, a different one
    each time. Two rows that must pass keep every kind.
    """
    result = []
    for number, (name, listed, kinds, expected, wanted) in enumerate(rows):
        if expected == "fake only":
            continue
        if (name, listed) not in (("good", NONE), ("partial", SOME)) and kinds != "startup":
            able = [k for k in kinds.split() if k != "startup" and (not wanted or any(kind_of(c) == k for c in wanted))]
            kinds = able[number % len(able)]
            wanted = [check for check in wanted if kind_of(check) == kinds]
        result.append((name, listed, kinds, expected, wanted))
    return result


def kind_of(check):
    return check.split("-")[0]


def without_kind(check):
    return check.split("-", 1)[1] if kind_of(check) in KINDS else check


def print_row(name, section, listed, expected, actual, caught, right):
    if len(caught) > 4:
        caught = caught[:3] + ["and %d more" % (len(caught) - 3)]
    verdict = "" if right else "   <-- WRONG"
    print("%-26s %-11s %-9s %-8s %-6s %s%s" % (name, section, listed, expected, actual, ", ".join(caught) or "-", verdict))
    sys.stdout.flush()


def show_details(results):
    for _, check, verdict, detail in results:
        if verdict != "ok":
            print("    %s %s: %s" % (verdict, check, detail[:400]))


def unit_tests():
    done = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "test_events"], cwd=HERE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    return done.returncode == 0, done.stdout.decode("utf-8", "replace")


def unmodeled_file_rows():
    """The unmodeled-file check, against good and bad files."""
    import json
    import tempfile

    from common import CheckFailed
    from events_checks import load_unmodeled

    empty = {kind: [] for kind in KINDS}
    cases = [
        ("list: every kind, empty", empty, "pass"),
        ("list: a path with [] and *", dict(empty, sqs=["Records[].messageAttributes.*.dataType"]), "pass"),
        ("list: a kind is missing", {"sqs": []}, "FAIL"),
        ("list: an unknown kind", dict(empty, kinesis=[]), "FAIL"),
        ("list: bad path syntax", dict(empty, sqs=["Records[0].body"]), "FAIL"),
        ("list: not an array", dict(empty, sqs="Records"), "FAIL"),
        ("list: not an object", [], "FAIL"),
    ]
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "unmodeled.json")
        for name, data, expected in cases:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle)
            try:
                load_unmodeled(path)
                actual = "pass"
            except CheckFailed:
                actual = "FAIL"
            yield name, expected, actual


def run(sections):
    """Returns (verdicts, problems) for the events sections."""
    children = Children()
    total = wrong = 0
    image = None
    passed, text = unit_tests()
    print("events unit tests: %s" % ("ok" if passed else "FAILED\n" + text))
    wrong += not passed
    print_row("STAND-IN", "SECTION", "UNMODELED", "EXPECTED", "ACTUAL", ["CAUGHT BY"], True)
    try:
        for section in sections:
            began = time.monotonic()
            fake = section == "events-fake"
            if not fake:
                image = build_image()
            every = set(check_names()) | {name for name, _ in STARTUP} | {"unmodeled-file", "artifact-format"}
            proven = set()
            for row_section, name, expected, actual, caught, right in artifact_rows():
                if row_section == ("fake" if fake else "rie"):
                    print_row(name, section, "-", expected, actual, caught, right)
                    proven.update(caught)
                    wrong += not right
                    total += 1
            for name, expected, actual in unmodeled_file_rows():
                print_row(name, section, "-", expected, actual, ["unmodeled-file"] if actual == "FAIL" else [], actual == expected)
                proven.update(["unmodeled-file"] if actual == "FAIL" else [])
                wrong += actual != expected
                total += 1
            rows = ROWS if fake else one_kind(ROWS)
            with ThreadPoolExecutor(max_workers=4) as pool:
                jobs = [
                    pool.submit(
                        children.run, name, section, image,
                        ["--unmodeled", os.path.join(HERE, listed), "--kinds", ",".join(kinds.split())],
                    )
                    for name, listed, kinds, _, _ in rows
                ]
                try:
                    for (name, listed, _, expected, wanted), job in zip(rows, jobs):
                        status, results = job.result()
                        expected = "FAIL" if expected == "fake only" else expected
                        actual, caught, right = judge(expected, wanted, status, results)
                        if expected == "warn" and status:
                            right = False  # a kind that may only warn must not fail
                        proven.update(check for check in wanted if check in caught)
                        print_row(name, section, "none" if listed == NONE else "some", expected, actual, caught, right)
                        wrong += not right
                        total += 1
                        if not right:
                            show_details(results)
                except BaseException:
                    children.stop()
                    pool.shutdown(wait=True, cancel_futures=True)
                    raise
            if not fake:
                every, proven = ({without_kind(check) for check in names} for names in (every, proven))
            never = sorted(every - proven)
            if never:
                wrong += 1
                print("%s: no stand-in is aimed at these checks: %s" % (section, ", ".join(never)))
            else:
                print("%s: each of the %d checks caught a bug aimed at it" % (section, len(every)))
            if not fake:
                print("%s: not run, because the emulator hides them: %s" % (
                    section, ", ".join(row[0] for row in ROWS if row[3] == "fake only")
                ))
            print("%s: took %d seconds" % (section, time.monotonic() - began), flush=True)
    finally:
        children.stop()
        if image:
            section_rie.docker("rmi", "-f", image)
    return total, wrong
