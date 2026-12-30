"""Tests the aws section without AWS: part of `run.sh --prove`.

standins/aws_good.py is AWS with a correct deployment, and each class in
standins/aws_broken.py has one fault. test_aws.py tests the parts on their own.
"""

import os
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import test_aws
from aws_checks import SOURCES, every_check
from prove import Children

PASS, WARN, FAIL, OPEN, SKIP = "pass", "warn", "FAIL", "open", "skip"
PROBES = ("probe", "rust-probe")
KINDS = [kind for kind, _, _, _ in SOURCES]
SHORT = ("url", "http", "rest")


def l1(*names):
    return ["l1-%s-%s" % (key, name) for key in PROBES for name in names]


def l2(*kinds):
    return ["l2-" + kind for kind in kinds or KINDS]


def l3(*kinds):
    return ["l3-" + kind for kind in kinds or KINDS]


def l4(name, *shapes):
    return ["l4-%s-%s" % (shape, name) for shape in shapes or SHORT]


L5 = ["l5-paced", "l5-head", "l5-big", "l5-early-failure", "l5-late-failure"]
# Stand-in, what the named checks must say, and the checks.
ROWS = [
    ("good", PASS, []),
    ("restarts-now-and-then", PASS, []),
    # L1
    ("wrong-configuration", FAIL, l1("configuration")),
    ("wrong-zip-size", WARN, l1("configuration")),
    ("numbers-become-floats", FAIL, l1("echo")),
    ("stale-request-id", FAIL, l1("context")),
    ("no-trace-id", FAIL, l1("context")),
    ("remaining-too-long", FAIL, l1("context")),
    ("wrong-memory", FAIL, l1("context")),
    ("count-stays-at-1", FAIL, l1("count")),
    ("failure-as-success", FAIL, l1("fail", "rejections")),
    ("wrong-error-message", FAIL, l1("fail", "rejections")),
    ("size-truncated", FAIL, l1("size")),
    ("unknown-op-succeeds", FAIL, l1("rejections")),
    # L6
    ("wrong-measured-answer", FAIL, ["l6-cold-starts", "l6-warm-calls"]),
    ("wrong-second-answer", FAIL, ["l6-warm-calls"]),
    ("no-init-duration", OPEN, ["l6-cold-starts"]),
    ("init-duration-missing-now-and-then", PASS, []),
    ("no-report-line", OPEN, ["l6-cold-starts", "l6-warm-calls"] + l1("context")),
    ("report-line-with-spaces", PASS, []),
    ("always-cold", OPEN, ["l6-warm-calls"]),
    ("update-never-finishes", OPEN, ["l6-cold-starts"]),
    ("slow-update", PASS, []),
    # L2
    ("nothing-arrives", OPEN, l2()),
    ("logs-refused", OPEN, l2()),
    ("loses-the-first-try", PASS, []),
    ("slow-logs", PASS, []),
    ("duplicates-and-strangers", PASS, []),
    ("raw-changes-the-shape", FAIL, l2()),
    ("wrong-payload-format", FAIL, l2("apigw_http")),
    # L3
    ("drops-documented-field", FAIL, l3()),
    ("invents-default", FAIL, l3()),
    ("changes-a-value", FAIL, l3()),
    ("refuses-real-events", FAIL, l3()),
    ("drops-undocumented-field", WARN, l3()),
    ("drops-unmodeled-field", PASS, []),
    # L4
    ("status-ignored", FAIL, l4("status")),
    ("no-cookies", FAIL, l4("cookies")),
    ("base64-twice", FAIL, l4("base64")),
    ("base64-not-flagged", FAIL, l4("base64", "url", "http")),
    ("wrong-content-type", FAIL, l4("default") + l4("status")),
    ("answers-with-first-request", FAIL, l4("default") + l4("status")),
    ("url-forbidden", FAIL, l4("default", "url") + ["l5-paced"]),
    ("slow-api", PASS, []),
    ("batch-reports-nothing", FAIL, ["l4-sqs-batch"]),
    ("batch-reports-everything", FAIL, ["l4-sqs-batch"]),
    ("batch-reports-lookalikes", FAIL, ["l4-sqs-batch"]),
    ("batch-reports-one-short", FAIL, ["l4-sqs-batch"]),
    ("batch-refuses-event", FAIL, ["l4-sqs-batch"]),
    ("no-dead-letter-queue", FAIL, ["l4-sqs-batch"]),
    ("queue-never-empties", OPEN, ["l4-sqs-batch"]),
    # L5
    ("parts-arrive-together", FAIL, ["l5-paced"]),
    ("one-part-late", FAIL, ["l5-paced"]),
    ("head-stays-in-body", FAIL, ["l5-head"]),
    ("head-loses-cookies", FAIL, ["l5-head"]),
    ("big-stops-early", FAIL, ["l5-big"]),
    ("big-wrong-content", FAIL, ["l5-big"]),
    ("early-failure-as-200", FAIL, ["l5-early-failure"]),
    ("late-failure-looks-fine", PASS, []),  # recorded, not judged; see NOTES
    ("stream-ignores-url-body", FAIL, ["l5-paced", "l5-head", "l5-big"]),
    ("stream-url-unreachable", OPEN, L5),
    # All of it
    ("login-expires", OPEN, l1("echo") + l2() + ["l4-sqs-batch"]),
    ("partial-deployment", SKIP, l1("echo")[1:] + l2("sns", "apigw_http") + l3("sns", "apigw_http") + ["l4-sqs-batch"] + L5),
    ("emulator", SKIP, ["l4-url-cookies", "l5-paced", "l5-head", "l5-big", "l5-late-failure"] + l2("apigw_http")),
]
# What a recorded fact must say: stand-in, check, text.
NOTES = [
    ("good", "l5-late-failure", "a connection that broke off"),
    ("late-failure-looks-fine", "l5-late-failure", "a normal end of the response"),
    ("good", "l5-early-failure", "HTTP status 502"),
    ("good", "l4-rest-base64", "the base64 text"),
    ("emulator", "l6-cold-starts", "nothing was measured"),
    ("drops-undocumented-field", "l3-sqs", "`Records[].brandNewField`"),
    ("drops-undocumented-field", "l3-function_url", "`brandNewField`"),
    ("batch-reports-everything", "l4-sqs-batch", "throttled"),
    ("url-forbidden", "l4-url-default", "two permissions"),
    ("nothing-arrives", "l2-s3", "waited 300 seconds"),
    ("no-init-duration", "l6-cold-starts", "0 of 10"),
]
NEVER_JUDGED = {"l5-streaming-invoke"}  # always reported as not run


def verdict(expected, wanted, results):
    """Returns what happened, what said so, and whether that is right."""
    by_name = {name: status for _, name, status, _ in results}
    worst = next((status for status in (FAIL, OPEN, WARN) if status in by_name.values()), PASS)
    if by_name.get("itself") != "ok":
        return "FAIL", ["THE CHECK DID SOMETHING WRONG"], False
    if expected == PASS:
        return worst, [name for name, status in by_name.items() if status in (FAIL, OPEN, WARN)], worst == PASS
    missed = [name for name in wanted if by_name.get(name) != expected]
    others = [name for name, status in by_name.items() if status in (FAIL, OPEN, WARN) and name not in wanted]
    shown = [name for name in wanted if name not in missed]
    if len(shown) > 5:
        shown = shown[:4] + ["and %d more" % (len(shown) - 4)]
    shown += ["(also %d more)" % len(others)] if others else []
    shown += ["NOT SAID BY " + ", ".join(missed)] if missed else []
    # Nothing may be called a failure of the probe when only AWS was the problem.
    blamed = expected in (OPEN, WARN, SKIP) and worst == FAIL
    return worst if expected != SKIP else SKIP, shown + (["BLAMES THE PROBE"] if blamed else []), not missed and not blamed


def print_row(name, expected, actual, caught, right):
    print("%-36s %-4s %-8s %-6s %s%s" % (name, "aws", expected, actual, ", ".join(caught) or "-", "" if right else "   <-- WRONG"))
    sys.stdout.flush()


def unused_standins():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "standins")
    sys.path.insert(0, path)
    from aws_broken import variants

    return sorted(set(variants()) ^ {row[0] for row in ROWS})


def run(sections):
    began = time.monotonic()
    total = wrong = 0
    outcome = unittest.TextTestRunner(stream=sys.stdout, verbosity=0).run(unittest.defaultTestLoader.loadTestsFromModule(test_aws))
    total += outcome.testsRun
    wrong += len(outcome.failures) + len(outcome.errors)
    unused = unused_standins()
    if unused:
        wrong += 1
        print("stand-ins and rows that do not match: %s" % ", ".join(unused))
    print_row("STAND-IN", "EXPECTED", "ACTUAL", ["SAID BY"], True)

    class Nothing:
        targets = {}

    every = {name for name, _, _ in every_check(Nothing())} | {"l6-cold-starts", "l6-warm-calls"}
    proven, told = set(), {}
    children = Children()
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {name: pool.submit(children.run, name, "aws", None) for name, _, _ in ROWS}
        try:
            for name, expected, wanted in ROWS:
                _, results = jobs[name].result()
                actual, caught, right = verdict(expected, wanted, results)
                print_row(name, expected, actual, caught, right)
                total += 1
                wrong += not right
                if expected in (FAIL, OPEN) and right:
                    proven.update(wanted)
                told.update({(name, check): detail for _, check, _, detail in results})
                if not right:
                    for _, check, status, detail in results:
                        if status not in ("ok", "skip"):
                            print("    %s %s: %s" % (status, check, detail[:300]))
        except BaseException:
            children.stop()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
    for name, check, text in NOTES:
        right = text in told.get((name, check), "")
        total += 1
        wrong += not right
        print_row("%s, text" % name, repr(text)[:8], "said" if right else "missing", [check], right)
    never = sorted(every - proven - NEVER_JUDGED)
    if never:
        wrong += 1
        print("aws: no stand-in is aimed at these checks: %s" % ", ".join(never))
    else:
        print("aws: each of the %d checks said what it must about a fault aimed at it" % len(every - NEVER_JUDGED))
    print("aws: took %d seconds" % (time.monotonic() - began), flush=True)
    return total, wrong
