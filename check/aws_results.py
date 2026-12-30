"""What the `aws` section writes: results.json for its owner, results.md for everyone.

results.md is built from text this check wrote itself, field names and numbers.
Values that came from AWS never go in. scrub() and leaks() are a second guard,
also used for everything printed on the terminal.
"""

import json
import os
import re
import statistics
from decimal import Decimal
from urllib.parse import urlsplit

# What must never be published, and what stands in for it.
_SECRETS = [
    ("ARN", re.compile(r"\barn:[\w-]*:[^\s'\"`,;)\]}|]*")),
    ("URL", re.compile(r"\b(?:https?|s3)://[^\s'\"`,;)\]}|]*", re.I)),
    ("HOST", re.compile(r"\b[\w-]+(?:\.[\w-]+)*\.(?:amazonaws\.com|on\.aws|localstack\.cloud)\b(?::\d+)?", re.I)),
    ("TRACE_ID", re.compile(r"\b1-[0-9a-f]{8}-[0-9a-f]{24}\b", re.I)),
    ("REQUEST_ID", re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)),
    ("IP", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]\d)")),
    ("IP", re.compile(r"(?<![\w:])(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{0,4}(?![\w:])", re.I)),
    ("IP", re.compile(r"(?<![\w:])(?:[0-9a-f]{1,4}:)+(?::[0-9a-f]{1,4})+(?![\w:])", re.I)),
    ("ACCESS_ID", re.compile(r"\bA[A-Z]{3}[A-Z0-9]{12,}\b")),
    ("ACCOUNT", re.compile(r"(?<!\d)\d{4}-?\d{4}-?\d{4}(?!\d)")),
    ("TOKEN", re.compile(r"[A-Za-z0-9+/=_-]{40,}")),
    ("ID", re.compile(r"(?<![\w+/])[A-Za-z0-9+/_-]{11,}={1,2}(?![\w=])")),  # an API Gateway request id
]


class Scrubber:
    """Removes the manifest's own names and anything that looks private."""

    def __init__(self, manifest):
        names = set()
        for target in manifest["targets"].values():
            for field, value in target.items():
                if field == "event_bus" and value == "default":
                    continue
                names.add(value)
                if "://" in value:
                    host = urlsplit(value).netloc
                    names.update((host, host.split(".")[0]))
        names.add(manifest.get("run"))
        # Longest first, so a name goes before the shorter name inside it.
        self.names = sorted((name for name in names if name and len(name) >= 4), key=len, reverse=True)

    def scrub(self, text):
        for name in self.names:
            text = text.replace(name, "[NAME]")
        for word, pattern in _SECRETS:
            text = pattern.sub("[%s]" % word, text)
        return text

    def leaks(self, text):
        found = [name for name in self.names if name in text]
        return found + [match.group(0) for _, pattern in _SECRETS for match in pattern.finditer(text)]


FIELDS = (
    ("Init Duration", "Init duration (ms)", True),
    ("Duration", "Duration (ms)", False),
    ("Billed Duration", "Billed duration (ms)", False),
    ("Max Memory Used", "Max memory used (MB)", False),
)


def number(value):
    return ("%.2f" % value).rstrip("0").rstrip(".")


def summary(values):
    """Median and range as text, or how it was missing."""
    if not values:
        return "none"
    return "%s (%s to %s)" % (number(statistics.median(values)), number(min(values)), number(max(values)))


def table(header, rows):
    lines = ["| %s |" % " | ".join(header), "|%s" % (" --- |" * len(header))]
    return lines + ["| %s |" % " | ".join(str(cell).replace("|", "\\|") for cell in row) for row in rows]


WORDS = {"ok": "pass", "warn": "pass, with a finding", "FAIL": "FAIL", "open": "not proven", "skip": "not run"}
PROBES = (("probe", "Blood"), ("rust-probe", "Rust"))


def markdown(results):
    """results.md. Takes only the fields that are safe to publish."""
    checks = results["checks"]
    emulated = results["emulator"]
    lines = ["# %s" % ("Rehearsal on an emulator" if emulated else "One run on AWS Lambda"), ""]
    lines += ["%s, region %s. Every function: `provided.al2023`, arm64, 128 MB." % (results["date"], results["region"]), ""]
    if emulated:
        lines += ["This was not AWS. It shows that the check runs, and it measures nothing.", ""]
    if not results["finished"]:
        lines += ["**The run stopped early.** Checks that are not listed did not run.", ""]
    count = lambda status: sum(check["status"] == status for check in checks)
    lines += [
        "%d checks passed, %d of them with a finding. %d failed, %d not proven, %d not run."
        % (count("ok") + count("warn"), count("warn"), count("FAIL"), count("open"), count("skip")), "",
    ]
    missing = [check for check in checks if check["status"] in ("open", "skip")]
    if missing:
        lines += ["## Not proven or not run", ""]
        lines += ["- `%s`: %s." % (check["name"], check["public"] or WORDS[check["status"]]) for check in missing]
        lines.append("")
    lines += ["## Checks", ""]
    lines += table(("Check", "Result", "What it looks at"), [
        ("`%s`" % check["name"], WORDS[check["status"]], check["about"]) for check in checks if check not in missing
    ])
    lines.append("")
    notes = [(check["name"], note) for check in checks for note in check["findings"]]
    if notes:
        lines += ["## Findings", ""] + ["- `%s`: %s" % pair for pair in notes] + [""]
    if not emulated:
        lines += measurements(results)
    return "\n".join(lines).rstrip() + "\n"


def measurements(results):
    samples = results["samples"]
    names = [(key, label) for key, label in PROBES if key in samples]
    if not names:
        return []
    lines = ["## Measurements", "", "Median and range, from Lambda's own report lines. Cold and warm are separate.", ""]
    for kind, title in (("cold", "Cold starts"), ("warm", "Warm invocations")):
        rows = [["Samples"] + ["%d of %d" % (len(samples[key][kind]), results["wanted"][kind]) for key, _ in names]]
        for field, label, only_cold in FIELDS:
            if kind == "cold" or not only_cold:
                rows.append([label] + [
                    summary([sample[field] for sample in samples[key][kind] if field in sample]) for key, _ in names
                ])
        lines += ["### %s" % title, ""] + table([""] + [label for _, label in names], rows) + [""]
    lines += ["AWS bills the init phase, so the billed duration of a cold start includes it.", ""]
    sizes = [(label, results["sizes"][key]) for key, label in names if key in results["sizes"]]
    if sizes:
        lines += ["### Size", ""] + table([""] + [label for label, _ in sizes], [
            [text] + ["{:,}".format(size[field]) for _, size in sizes]
            for field, text in (("binary_bytes", "Binary (bytes)"), ("zip_bytes", "Zip (bytes)"))
        ]) + [""]
    paced = results["paced"]
    if paced:
        lines += [
            "### One paced stream", "",
            "%d parts, %d ms apart, through the function URL: first byte after %d ms, all of it after %d ms. "
            "This is seen from the client, so it includes the network."
            % (paced["parts"], paced["gap_ms"], paced["first_ms"], paced["total_ms"]), "",
        ]
    return lines


def write(folder, results, scrubber):
    """Writes both files. Returns their paths."""
    def plain(value):
        if isinstance(value, Decimal):
            return float(value)
        raise TypeError(type(value).__name__)

    private, public = os.path.join(folder, "results.json"), os.path.join(folder, "results.md")
    with open(private, "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=2, ensure_ascii=False, default=plain)
        handle.write("\n")
    text = scrubber.scrub(markdown(results))
    left = scrubber.leaks(text)
    if left:  # scrub() and leaks() use the same list, so this is a mistake in the check
        raise RuntimeError("results.md would hold %d private values, so it was not written" % len(left))
    with open(public, "w", encoding="utf-8") as handle:
        handle.write(text)
    return private, public
