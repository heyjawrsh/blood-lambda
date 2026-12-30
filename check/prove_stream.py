"""Tests the stream sections: part of `run.sh --prove`.

Works like prove.py. Two more stand-ins do nothing at all, and every single
check must fail for them.
"""

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import section_rie
import stream_checks
from prove import Children, artifact_rows, build_image, judge
from section_stream import RIE_NAMES

PACE = ["t5-s6-small-parts", "t5-s6-64-kib-parts", "t5-s6-1-mib-parts", "t5-s6-mixed-parts", "t5-s6-with-head", "t5-s6-before-failure"]
BIG_PACE = ["t5-big-with-gap", "t5-last-bytes-before-finish"]

# Stand-in, verdict and checks that must catch it in `stream-fake`, the same
# in `stream-rie`. None: the emulator does not show it.
FAIL, WARN, PASS = "FAIL", "warn", "pass"
ROWS = [
    ("good", (PASS, []), (PASS, [])),
    ("two-trailer-lines", (PASS, []), (PASS, [])),
    ("connection-close-header", (PASS, []), (PASS, [])),
    ("half-closes", (PASS, []), None),
    # T1
    ("no-mode-header", (FAIL, ["t1-headers"]), (FAIL, ["managed-headers"])),
    ("wrong-mode-value", (FAIL, ["t1-headers"]), (FAIL, ["text-and-bytes", "managed-headers"])),
    ("sends-content-length", (FAIL, ["t1-headers"]), None),
    ("not-chunked", (FAIL, ["t1-headers", "t2-framing"]), (FAIL, ["managed-error-trailers"])),
    # T2
    ("no-final-chunk", (FAIL, ["t2-framing"]), (FAIL, ["text-and-bytes", "managed-headers"])),
    ("decimal-chunk-sizes", (FAIL, ["t2-framing"]), (FAIL, ["text-and-bytes"])),
    ("empty-part-ends-body", (FAIL, ["t2-framing", "s1-empty-parts"]), (FAIL, ["text-and-bytes"])),
    ("bytes-after-end", (FAIL, ["t2-framing"]), None),
    # T3
    ("no-trailer-header", (FAIL, ["t3-trailer-header"]), (FAIL, ["managed-error-trailers"])),
    ("trailer-header-names-one", (FAIL, ["t3-trailer-header"]), None),
    ("trailers-on-success", (FAIL, ["t3-no-trailers-on-success"]), (FAIL, ["managed-headers"])),
    ("extra-trailer", (FAIL, ["t3-trailer-header"]), None),
    # T4
    ("reuses-connection", (FAIL, ["t4-connection", "t4-s5-sequence"]), None),
    ("never-closes", (FAIL, ["t4-connection"]), None),
    # The emulator refuses an early request for the next event, but not always.
    ("closes-before-reply", (FAIL, ["t4-reply-before-next"]), None),
    ("closes-early-then-waits", (FAIL, ["t4-reply-before-next"]), None),
    ("asks-before-reply", (FAIL, ["t4-reply-before-next"]), None),
    # T5, S6
    ("buffers-until-finish", (FAIL, PACE + BIG_PACE), None),
    ("replays-with-pauses", (FAIL, PACE + BIG_PACE), None),
    ("one-write-late", (FAIL, PACE + BIG_PACE), None),
    ("buffers-small-writes", (FAIL, ["t5-s6-small-parts", "t5-s6-with-head"] + BIG_PACE), None),
    ("holds-tail-of-large-writes", (FAIL, ["t5-s6-64-kib-parts", "t5-s6-1-mib-parts"]), None),
    ("buffers-big-only", (FAIL, BIG_PACE), None),
    ("buffers-with-head", (FAIL, ["t5-s6-with-head"]), None),
    ("buffers-when-failing", (FAIL, ["t5-s6-before-failure"]), None),
    ("buffers-binary", (FAIL, ["t5-s6-mixed-parts"]), None),
    # S1
    ("drops-last-part", (FAIL, ["s1-text"]), (FAIL, ["text-and-bytes"])),
    ("text-only", (FAIL, ["s1-binary"]), (FAIL, ["text-and-bytes"])),
    ("stops-at-null-byte", (FAIL, ["s1-binary"]), (FAIL, ["text-and-bytes"])),
    ("cuts-writes-at-1-mib", (FAIL, ["s1-large-part"]), None),
    ("error-without-parts", (FAIL, ["s1-no-parts"]), (FAIL, ["text-and-bytes"])),
    ("ignores-content-type", (FAIL, ["s1-content-type"]), (FAIL, ["managed-headers"])),
    # S2
    ("seven-null-bytes", (FAIL, ["s2-head", "s2-delimiter"]), (FAIL, ["http-head"])),
    ("nine-null-bytes", (FAIL, ["s2-head", "s2-delimiter"]), (FAIL, ["http-head"])),
    ("extra-key-in-head", (FAIL, ["s2-head"]), (FAIL, ["http-head"])),
    ("status-as-text", (FAIL, ["s2-head"]), (FAIL, ["http-head"])),
    ("drops-cookies", (FAIL, ["s2-head"]), (FAIL, ["http-head"])),
    ("wrong-type-with-head", (FAIL, ["s2-head"]), (FAIL, ["managed-headers"])),
    ("head-type-without-head", (FAIL, ["s2-no-head-type-without-http"]), (FAIL, ["managed-headers"])),
    ("no-head-without-parts", (FAIL, ["s2a-head-without-parts"]), (FAIL, ["http-head"])),
    # S3
    ("error-body-not-base64", (FAIL, ["s3-trailers"]), (FAIL, ["managed-error-trailers"])),
    ("error-body-without-padding", (FAIL, ["s3-trailers"]), (FAIL, ["managed-error-trailers"])),
    ("error-body-without-message", (FAIL, ["s3-trailers"]), (FAIL, ["managed-error-trailers"])),
    ("fixed-error-type", (FAIL, ["s3-trailers"]), (FAIL, ["managed-error-trailers"])),
    ("no-trailer-for-empty-type", (FAIL, ["s3-trailers"]), None),
    ("raw-error-type", (FAIL, ["s3-types-no-header-can-carry"]), None),
    ("cuts-messages-at-1000", (FAIL, ["s3-message-sizes"]), None),
    ("no-trailers-after-head", (FAIL, ["s3-trailers-after-head"]), (FAIL, ["managed-error-trailers"])),
    ("hides-failure", (FAIL, ["s3-trailers", "t3-trailer-header"]), (FAIL, ["managed-error-trailers"])),
    ("error-endpoint-after-bytes", (FAIL, ["s3-trailers", "s3-nothing-at-error-endpoint"]), (FAIL, ["managed-error-trailers"])),
    ("abandons-stream-on-error", (FAIL, ["s3-trailers", "s3-nothing-at-error-endpoint"]), (FAIL, ["failed-stream-body"])),
    # S4
    ("trailers-when-nothing-written", (FAIL, ["s4-error-endpoint"]), (FAIL, ["failure-before-first-byte"])),
    ("empty-parts-hide-failure", (FAIL, ["s4-either-way"]), None),
    # S5, count, big, errors
    ("exits-after-failed-stream", (FAIL, ["s5-keeps-serving", "t4-s5-sequence"]), (FAIL, ["sequence", "managed-sequence"])),
    ("exits-after-stream", (FAIL, ["s5-keeps-serving", "s2-no-head-type-without-http"]), (FAIL, ["sequence"])),
    ("count-resets-after-failure", (FAIL, ["count", "t4-s5-sequence"]), (FAIL, ["sequence", "managed-sequence"])),
    ("count-not-per-process", (FAIL, ["count", "s5-keeps-serving", "t4-s5-sequence"]), (FAIL, ["sequence", "managed-sequence"])),
    ("big-wrong-content", (FAIL, ["big-small-sizes", "big-20-million"]), (FAIL, ["big"])),
    ("big-stops-at-16-million", (FAIL, ["big-20-million"]), None),
    ("big-loses-tiny-writes", (FAIL, ["big-one-byte-writes"]), (FAIL, ["big"])),
    ("streams-rejected-events", (FAIL, ["invalid-event", "unknown-op"]), (FAIL, ["errors"])),
    ("exits-on-undefined-input", (FAIL, ["undefined-inputs"]), None),
    ("no-report-for-undefined-input", (FAIL, ["undefined-inputs"]), None),
    ("two-reports-for-undefined-input", (FAIL, ["undefined-inputs"]), None),
    ("ignores-url-body", (FAIL, ["url-event-body"]), (FAIL, ["url-event-body"])),
    ("url-body-never-base64", (FAIL, ["url-event-body"]), (FAIL, ["url-event-body"])),
    ("unwraps-any-body", (FAIL, ["url-event-body"]), (FAIL, ["url-event-body"])),
    ("url-body-comes-first", (FAIL, ["url-event-body"]), None),
    ("init-failure-ignored", (FAIL, ["init-failure"]), (FAIL, ["init-failure"])),
    ("wrong-invocation-id", (FAIL, ["invocation-id-echoed"]), (FAIL, ["managed-headers"])),
    # Allowed, but worth a warning
    ("no-invocation-id", (WARN, ["invocation-id-echoed"]), (PASS, [])),
    ("big-in-memory", (WARN, ["big-memory"]), None),
    ("never-shortens-messages", None, (WARN, ["managed-long-error"])),
]
NOTHING = ("does-nothing", "exits-at-once")


def unused_standins():
    """Broken stand-ins that no row runs, or rows without a stand-in."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "standins", "stream_broken.py")
    with open(path, encoding="utf-8") as handle:
        written = {line.split('"')[1] for line in handle if line.startswith("    name = ")}
    return sorted(written ^ ({row[0] for row in ROWS} | set(NOTHING)) - {"good"})


def print_row(name, section, expected, actual, caught, right):
    if len(caught) > 5:
        caught = caught[:4] + ["and %d more" % (len(caught) - 4)]
    verdict = "" if right else "   <-- WRONG"
    print("%-32s %-11s %-8s %-6s %s%s" % (name, section, expected, actual, ", ".join(caught) or "-", verdict))
    sys.stdout.flush()


def run(sections):
    """Returns (verdicts, problems) for the stream sections."""
    children = Children()
    total = wrong = 0
    image = None
    unused = unused_standins()
    if unused:
        wrong += 1
        print("stand-ins and rows that do not match: %s" % ", ".join(unused))
    print_row("STAND-IN", "SECTION", "EXPECTED", "ACTUAL", ["CAUGHT BY"], True)
    try:
        for section in sections:
            began = time.monotonic()
            fake = section == "stream-fake"
            if not fake:
                image = build_image()
            every = {name for name, _ in stream_checks.CHECKS} | {"artifact-format"} if fake else set(RIE_NAMES)
            proven = set()
            for row_section, name, expected, actual, caught, right in artifact_rows():
                if row_section == ("fake" if fake else "rie"):
                    print_row(name, section, expected, actual, caught, right)
                    proven.update(caught)
                    wrong += not right
                    total += 1
            rows = [(row[0],) + row[1 if fake else 2] for row in ROWS if row[1 if fake else 2]]
            with ThreadPoolExecutor(max_workers=4 if fake else 3) as pool:
                jobs = {name: pool.submit(children.run, name, section, image) for name in [row[0] for row in rows] + list(NOTHING)}
                try:
                    for name, expected, wanted in rows:
                        status, results = jobs[name].result()
                        actual, caught, right = judge(expected, wanted, status, results)
                        if expected == WARN and status:
                            right = False
                        proven.update(check for check in wanted if check in caught)
                        print_row(name, section, expected, actual, caught, right)
                        wrong += not right
                        total += 1
                        if not right:
                            for _, check, verdict, detail in results:
                                if verdict != "ok":
                                    print("    %s %s: %s" % (verdict, check, detail[:400]))
                    for name in NOTHING:
                        _, results = jobs[name].result()
                        passed = [check for _, check, verdict, _ in results if verdict != "FAIL"]
                        right = not passed and len(results) == len(every) - 1  # no artifact to look at
                        caught = ["NOT CAUGHT BY " + ", ".join(passed)] if passed else ["all %d checks" % len(results)]
                        print_row(name, section, "all FAIL", "FAIL" if right else "?", caught, right)
                        wrong += not right
                        total += 1
                except BaseException:
                    children.stop()
                    pool.shutdown(wait=True, cancel_futures=True)
                    raise
            never = sorted(every - proven)
            if never:
                wrong += 1
                print("%s: no stand-in is aimed at these checks: %s" % (section, ", ".join(never)))
            else:
                print("%s: each of the %d checks caught a bug aimed at it" % (section, len(every)))
            if not fake:
                print("%s: not run, because the emulator hides them, shows them by chance, or no check there looks: %s" % (
                    section, ", ".join(row[0] for row in ROWS if not row[2])
                ))
            print("%s: took %d seconds" % (section, time.monotonic() - began), flush=True)
    finally:
        children.stop()
        if image:
            section_rie.docker("rmi", "-f", image)
    return total, wrong
