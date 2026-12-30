"""Shared pieces: check outcomes, strict JSON, value comparison, reporting."""

import json
import struct
from decimal import Decimal


class CheckFailed(Exception):
    """The probe broke something the contract or AWS's documentation requires."""


class CheckWarned(Exception):
    """The probe differs on something neither the contract nor AWS requires."""


class CannotRun(Exception):
    """The check itself could not run. Exit status 2."""


class Result:
    def __init__(self, section, name, status, detail=""):
        self.section = section
        self.name = name
        self.status = status  # "ok", "warn", "FAIL"; in `aws` also "open" and "skip"
        self.detail = detail

    def line(self):
        text = "%-4s %s %s" % (self.status, self.section, self.name)
        return text + ": " + self.detail if self.detail else text


def run_check(section, name, function, *args):
    """Runs one check function and turns what it raises into a Result."""
    try:
        function(*args)
    except CheckFailed as failure:
        return Result(section, name, "FAIL", str(failure))
    except CheckWarned as warning:
        return Result(section, name, "warn", str(warning))
    return Result(section, name, "ok")


def clip(value, limit=300):
    text = value if isinstance(value, str) else repr(value)
    if len(text) <= limit:
        return text
    return "%s ... (%d characters in all)" % (text[:limit], len(text))


def _reject_constant(name):
    raise ValueError("%s is not JSON" % name)


def parse_json(body, what):
    """Parses bytes as strict UTF-8 JSON. Fractions stay exact as Decimal."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as error:
        raise CheckFailed(
            "%s: expected JSON in UTF-8, saw bytes that are not UTF-8 (%s): %s"
            % (what, error, clip(body))
        )
    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)
    except ValueError as error:
        raise CheckFailed(
            "%s: expected valid JSON, saw %s (%s)" % (what, clip(text), error)
        )


def is_number(value):
    return isinstance(value, (int, Decimal, float)) and not isinstance(value, bool)


def difference(expected, seen, path="$"):
    """Returns None when two parsed JSON values are equal, else what differs.

    Integers must match exactly. A number written with a fraction or an
    exponent must come back as the same IEEE 754 double, in any spelling.
    """
    if is_number(expected) and is_number(seen):
        if isinstance(expected, int):
            same = seen == expected
        else:
            same = float(seen) == float(expected)
        return None if same else "at %s expected %s, saw %s" % (path, expected, seen)
    if isinstance(expected, dict) and isinstance(seen, dict):
        for key in expected:
            if key not in seen:
                return "at %s expected the key %s, it is missing" % (path, clip(key))
        for key in seen:
            if key not in expected:
                return "at %s saw an unexpected key %s" % (path, clip(key))
        pairs = [(key, expected[key], seen[key]) for key in expected]
    elif isinstance(expected, list) and isinstance(seen, list):
        if len(expected) != len(seen):
            return "at %s expected %d items, saw %d" % (path, len(expected), len(seen))
        pairs = [(i, expected[i], seen[i]) for i in range(len(expected))]
    elif type(expected) is type(seen) and expected == seen:
        return None
    else:
        return "at %s expected %s, saw %s" % (path, clip(expected), clip(seen))
    for key, left, right in pairs:
        found = difference(left, right, "%s[%s]" % (path, clip(key, 60)))
        if found:
            return found
    return None


def expect_equal(expected, seen, what):
    found = difference(expected, seen)
    if found:
        raise CheckFailed("%s: %s" % (what, found))


def expect_size_result(result, count):
    """Contract, `size` row: {"data": S} with S the letter a repeated N times."""
    if not isinstance(result, dict) or not isinstance(result.get("data"), str):
        raise CheckFailed(
            'size %d: expected {"data": "aaa..."}, saw %s' % (count, clip(repr(result)))
        )
    data = result["data"]
    if len(data) != count:
        raise CheckFailed(
            "size %d: expected %d characters in data, saw %d" % (count, count, len(data))
        )
    if data.count("a") != count:
        raise CheckFailed("size %d: data has characters other than the letter a" % count)
    if set(result) != {"data"}:
        raise CheckFailed("size %d: unexpected keys %s" % (count, sorted(result)))


def expect_error_body(body, error_type, what, message=None, contains=None):
    """Checks an error body: a JSON object with errorType and errorMessage.

    Shape: runtimes-api.html, "Invocation error" and "Initialization error",
    ErrorRequest. The exact values come from the contract.
    """
    if not isinstance(body, dict):
        raise CheckFailed("%s: expected a JSON object as body, saw %s" % (what, clip(repr(body))))
    if body.get("errorType") != error_type:
        raise CheckFailed(
            "%s: expected errorType %r in the body, saw %s" % (what, error_type, clip(repr(body)))
        )
    # Contract: every error body has string fields errorType and errorMessage.
    if not isinstance(body.get("errorMessage"), str):
        raise CheckFailed(
            "%s: expected a string errorMessage in the body, saw %s" % (what, clip(repr(body)))
        )
    if message is not None and body["errorMessage"] != message:
        raise CheckFailed(
            "%s: expected errorMessage %r in the body, saw %s" % (what, message, clip(repr(body)))
        )
    if contains is not None:
        if contains not in body["errorMessage"]:
            raise CheckFailed(
                "%s: expected an errorMessage that contains %r, saw %s"
                % (what, contains, clip(repr(body)))
            )


def artifact_problem(head, kind):
    """Checks the first bytes of an executable. Returns None or what is wrong."""
    if kind == "macos":
        # Contract: dist/macos-arm64/probe is a native macOS arm64 executable.
        if len(head) < 16 or head[:4] != b"\xcf\xfa\xed\xfe":
            return "expected a 64-bit Mach-O executable, saw a file starting with %r" % head[:4]
        cpu, _, filetype = struct.unpack("<III", head[4:16])
        if cpu != 0x0100000C:
            return "expected a Mach-O file for arm64, saw CPU type 0x%x" % cpu
        if filetype != 2:
            return "expected a Mach-O executable (file type 2), saw file type %d" % filetype
        return None
    # Contract: dist/linux-arm64/bootstrap is built for Linux arm64.
    if len(head) < 20 or head[:6] != b"\x7fELF\x02\x01":
        return "expected a 64-bit little-endian ELF file, saw a file starting with %r" % head[:4]
    machine = struct.unpack("<H", head[18:20])[0]
    if machine != 183:
        return "expected an ELF file for arm64 (machine 183), saw machine %d" % machine
    return None


def check_artifact(path, kind):
    with open(path, "rb") as handle:
        problem = artifact_problem(handle.read(64), kind)
    if problem:
        raise CheckFailed(problem)
