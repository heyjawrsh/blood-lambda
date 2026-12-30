"""Tests the check itself: `run.sh --prove`.

Runs the correct stand-in, which must pass every check without a warning, and
then every broken one, which must be caught by the checks named below. A
planted bug that is not caught by those checks makes this exit 1.
"""

import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import section_fake
import section_rie
from common import CannotRun, artifact_problem

HERE = os.path.dirname(os.path.abspath(__file__))

# Stand-in, checks that must catch it in `fake`, checks that must catch it in
# `rie`. None means the bug cannot be seen from outside the emulator.
FAIL = [
    ("wrong-response-path", ["response-path", "next-after-response"], ["first-invocation"]),
    ("wrong-error-path", ["error-path", "next-after-error"], ["fail"]),
    ("wrong-request-id", ["response-path", "error-path"], ["first-invocation"]),
    ("reports-twice", ["next-after-response", "next-after-error"], None),
    ("no-error-type-header", ["fail-error-type-header", "rejection-error-type-header"], None),
    ("header-type-mismatch", ["fail-error-type-header", "rejection-error-type-header", "init-error-request"], None),
    ("empty-type-no-header", ["fail-error-type-header"], None),
    ("empty-type-replaced", ["fail-body"], None),
    ("invalid-event-no-header", ["rejection-error-type-header"], None),
    ("unknown-op-wrong-header", ["rejection-error-type-header"], None),
    ("rejections-without-message", ["invalid-json", "not-an-object", "missing-op"], ["invalid-event"]),
    ("body-type-mismatch", ["fail-body", "invalid-json", "unknown-op"], ["fail", "invalid-event"]),
    ("no-error-message", ["fail-body", "invalid-json", "unknown-op", "init-error-request"], ["fail", "invalid-event", "init-failure"]),
    ("exits-after-error", ["fail-keeps-serving", "next-after-error"], ["fail", "keeps-serving"]),
    ("count-resets", ["count-mixed-outcomes"], ["keeps-serving"]),
    ("count-stuck", ["count-successes"], ["keeps-serving"]),
    ("mangles-non-ascii", ["echo-text-non-ascii"], ["echo-text"]),
    ("mangles-escapes", ["echo-text-escapes"], ["echo-text"]),
    ("stops-at-nul", ["echo-text-nul"], None),
    ("float-numbers", ["echo-int64"], ["echo-values"]),
    ("drops-fractions", ["echo-numbers"], ["echo-values"]),
    ("null-becomes-false", ["echo-values"], None),
    ("op-by-text-search", ["echo-payload-layout"], None),
    ("payload-buffer-64k", ["echo-large-payload"], ["echo-large-payload"]),
    ("size-truncated", ["size-70000", "size-5000000"], ["size-70000", "size-5000000"]),
    ("size-capped-4mib", ["size-5000000"], ["size-5000000"]),
    ("size-never-below-2", ["size-0", "size-1"], ["size-0", "size-1"]),
    ("remaining-zero", ["context-remaining-ms"], ["context"]),
    ("remaining-negative", ["context-remaining-ms"], ["context"]),
    ("remaining-too-long", ["context-remaining-ms"], ["context"]),
    ("stale-context", ["context-fields"], ["context"]),
    ("stale-trace-id", ["context-no-trace-id"], None),
    ("made-up-function-name", ["context-no-function-env"], None),
    ("sleep-returns-early", ["sleep"], ["sleep"]),
    ("next-tight-loop", ["next-held-open"], None),
    ("next-times-out", ["next-held-open"], None),
    ("init-exits-zero", ["init-exit-status"], None),
    ("init-asks-for-next", ["init-no-next"], ["init-failure"]),
    ("init-failure-ignored", ["init-error-request", "init-exit-status"], ["init-failure"]),
    ("init-wrong-type", ["init-error-request"], ["init-failure"]),
    ("unknown-op-succeeds", ["unknown-op"], ["unknown-op"]),
    ("lenient-json", ["invalid-json"], None),
    ("accepts-any-shape", ["not-an-object", "missing-op", "op-not-a-string"], ["invalid-event"]),
    ("wrong-invocation-id", ["invocation-id-echoed"], None),
    ("http-no-host", ["next-request"], ["first-invocation"]),
    ("http-case-sensitive", ["http-header-case"], None),
    ("http-needs-space", ["http-header-layout"], None),
    ("http-reads-once", ["http-split-writes"], ["echo-large-payload"]),
    ("http-no-chunked", ["http-chunked-payload"], ["echo-large-payload"]),
]

# Differences AWS and the contract allow. The run must pass, with a warning.
WARN = [
    ("clamps-to-int64", ["echo-beyond-int64"]),
    ("no-invocation-id", ["invocation-id-echoed"]),
    ("ignores-500", ["exits-on-container-error"]),
    ("accepts-bad-utf8", ["invalid-utf8"]),
    ("http-assumes-keep-alive", ["http-connection-close"]),
    ("http-no-chunked", ["http-body-until-close"]),
]


def children_command(name, section, image):
    command = [sys.executable, "-B", os.path.join(HERE, "check.py"), "--json"]
    command += ["--standin", name, "--section", section]
    return command + (["--standin-image", image] if image else [])


class Children:
    """Runs check.py once per stand-in and never leaves one behind."""

    def __init__(self):
        self.running = set()
        self.stopped = False

    def run(self, name, section, image, more=()):
        if self.stopped:
            raise CannotRun("interrupted")
        process = subprocess.Popen(
            children_command(name, section, image) + list(more),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self.running.add(process)
        output, errors = process.communicate()
        self.running.discard(process)
        # The aws section gives 2 with results, when something stayed open.
        if process.returncode not in (0, 1) and not output.strip():
            raise CannotRun("%s in %s: %s" % (name, section, errors.decode("utf-8", "replace").strip()))
        return process.returncode, json.loads(output)

    def stop(self):
        self.stopped = True
        for process in list(self.running):
            process.send_signal(signal.SIGTERM)  # each child cleans up after itself
        for process in list(self.running):
            process.wait()


def judge(expected, wanted, status, results):
    """Returns the actual verdict, what caught it, and whether that is right."""
    failed = [name for _, name, verdict, _ in results if verdict == "FAIL"]
    warned = [name for _, name, verdict, _ in results if verdict == "warn"]
    actual = "FAIL" if status else ("warn" if warned else "pass")
    if expected == "pass":
        return actual, failed + warned, actual == "pass"
    hits = failed if expected == "FAIL" else warned
    # The named checks come first; the rest failed because of the same bug.
    shown = [name for name in wanted if name in hits]
    missing = [name for name in wanted if name not in hits]
    others = [name for name in hits if name not in shown]
    if others:
        shown.append("(also %s)" % (" ".join(others) if len(others) <= 5 else "%d more" % len(others)))
    if missing:
        shown.append("MISSED BY " + ", ".join(missing))
    # Extra failures do not matter for a row that only expects a warning.
    right = not missing and (expected == "warn" or actual == "FAIL")
    return "warn" if expected == "warn" and warned else actual, shown, right


def artifact_rows():
    """The file format check, against made-up file headers."""
    macho = lambda cpu, kind: struct.pack("<IIII", 0xFEEDFACF, cpu, 0, kind) + bytes(48)
    elf = lambda machine: b"\x7fELF\x02\x01" + bytes(12) + struct.pack("<H", machine) + bytes(44)
    cases = [
        ("fake", "header: Mach-O arm64", "macos", macho(0x0100000C, 2), "pass"),
        ("fake", "header: Mach-O x86-64", "macos", macho(0x01000007, 2), "FAIL"),
        ("fake", "header: ELF arm64", "macos", elf(183), "FAIL"),
        ("rie", "header: ELF arm64", "linux", elf(183), "pass"),
        ("rie", "header: ELF x86-64", "linux", elf(62), "FAIL"),
        ("rie", "header: shell script", "linux", b"#!/bin/sh\n" + bytes(54), "FAIL"),
    ]
    for section, name, kind, head, expected in cases:
        actual = "FAIL" if artifact_problem(head, kind) else "pass"
        yield section, name, expected, actual, ["artifact-format"] if actual == "FAIL" else [], actual == expected


def build_image():
    """Builds the base image plus Python. Returns its name."""
    section_rie.docker("version", "--format", "{{.Server.Version}}", timeout=30)
    tag = "%spython:%d-%s" % (section_rie.PREFIX, os.getpid(), uuid.uuid4().hex[:6])
    with tempfile.TemporaryDirectory() as empty:
        section_rie.docker(
            "build", "--quiet", "--platform", section_rie.PLATFORM, "-t", tag,
            "-f", os.path.join(HERE, "standins", "Dockerfile"), empty, timeout=900,
        )
    return tag


def run_section(section, children, image):
    """Yields one row per stand-in: name, expected, actual, caught by, right."""
    rows = [("good", "pass", [])]
    index = 1 if section == "fake" else 2
    rows += [(row[0], "FAIL", row[index]) for row in FAIL if row[index]]
    if section == "fake":
        rows += [(name, "warn", wanted) for name, wanted in WARN]
    names = list(dict.fromkeys(row[0] for row in rows))
    with ThreadPoolExecutor(max_workers=8 if section == "fake" else 4) as pool:
        futures = {name: pool.submit(children.run, name, section, image) for name in names}
        try:
            for name, expected, wanted in rows:
                status, results = futures[name].result()
                actual, caught, right = judge(expected, wanted, status, results)
                yield section, name, expected, actual, caught, right, results
        except BaseException:
            children.stop()
            pool.shutdown(wait=True, cancel_futures=True)
            raise


def print_row(name, section, expected, actual, caught, right):
    verdict = "" if right else "   <-- WRONG"
    print("%-24s %-7s %-8s %-7s %s%s" % (name, section, expected, actual, ", ".join(caught) or "-", verdict))
    sys.stdout.flush()


def run_first_sections(sections):
    children = Children()
    wrong = 0
    total = 0
    image = None
    print_row("STAND-IN", "SECTION", "EXPECTED", "ACTUAL", ["CAUGHT BY"], True)
    try:
        for section in sections:
            began = time.monotonic()
            if section == "rie":
                image = build_image()
            every = {name for name, _ in (section_fake if section == "fake" else section_rie).CHECKS}
            if section == "rie":
                every |= {"init-failure", "artifact-format"}
            proven = set()  # checks that caught a bug they are named for
            for row_section, name, expected, actual, caught, right in artifact_rows():
                if row_section == section:
                    print_row(name, section, expected, actual, caught, right)
                    proven.update(caught)
                    wrong += not right
                    total += 1
            for _, name, expected, actual, caught, right, results in run_section(section, children, image):
                print_row(name, section, expected, actual, caught, right)
                wrong += not right
                total += 1
                proven.update(name for name in caught if name in every)
                if not right:
                    for _, check, verdict, detail in results:
                        if verdict != "ok":
                            print("    %s %s: %s" % (verdict, check, detail))
            never = sorted(every - proven)
            if never:
                wrong += 1
                print("%s: no stand-in is aimed at these checks: %s" % (section, ", ".join(never)))
            else:
                print("%s: each of the %d checks caught a bug aimed at it" % (section, len(every)))
            if section == "rie":
                hidden = [row[0] for row in FAIL if not row[2]]
                print("rie: not run, because the emulator hides them or no check there looks: %s" % ", ".join(hidden))
            print("%s: took %d seconds" % (section, time.monotonic() - began), flush=True)
    finally:
        children.stop()
        if image:
            section_rie.docker("rmi", "-f", image)
    return total, wrong


def run(wanted_section):
    """Proves one section, or all of them."""
    import prove_aws
    import prove_events  # these import from this file
    import prove_stream

    total = wrong = 0
    for sections, prover in (
        (("fake", "rie"), run_first_sections),
        (("events-fake", "events-rie"), prove_events.run),
        (("stream-fake", "stream-rie"), prove_stream.run),
        (("aws",), prove_aws.run),
    ):
        chosen = [section for section in sections if wanted_section in (section, "all")]
        if chosen:
            verdicts, problems = prover(chosen)
            total += verdicts
            wrong += problems
    print("%d verdicts, %d problems" % (total, wrong))
    return 1 if wrong else 0
