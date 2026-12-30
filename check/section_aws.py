"""The `aws` section: the probes on real AWS, from a deployment manifest."""

import json
import os
import tempfile
import time

import aws_checks
from aws_checks import Live, Measuring, NotProven, Skip, every_check
from aws_cli import Aws, AwsError, check_environment, run_command
from aws_http import request
from aws_results import Scrubber, write
from common import CannotRun, CheckFailed, Result
from events_checks import load_unmodeled

L3_TARGETS = [target for _, _, target, _ in aws_checks.SOURCES]
# What the emulator (LocalStack 4.7.0, community edition) cannot show.
_BUFFERED = "the emulator accepts RESPONSE_STREAM but reads the whole answer as one JSON response"
EMULATOR = {
    "l4-url-cookies": "the emulator drops the cookies of a function URL's response",
    "l5-paced": _BUFFERED,
    "l5-head": _BUFFERED,
    "l5-big": _BUFFERED,
    "l5-late-failure": _BUFFERED,
}


def load_manifest(path):
    """Reads the contract's deployment.json. Anything unexpected stops the run."""
    try:
        with open(path, "rb") as handle:
            manifest = json.loads(handle.read().decode("utf-8"))
    except (OSError, ValueError) as error:
        raise CannotRun("--deployment: cannot read the manifest: %s" % error)

    def need(right, what):
        if not right:
            raise CannotRun("--deployment: %s" % what)

    need(isinstance(manifest, dict), "the manifest is not a JSON object")
    need(manifest.get("version") == 1, "expected version 1, saw %r" % manifest.get("version"))
    need(isinstance(manifest.get("region"), str) and manifest["region"], "region is missing")
    need("endpoint_url" in manifest, "endpoint_url is missing; it is null for real AWS")
    need(manifest["endpoint_url"] is None or isinstance(manifest["endpoint_url"], str), "endpoint_url is neither null nor a string")
    targets = manifest.get("targets")
    need(isinstance(targets, dict) and targets, "targets is missing or empty")
    for key, target in targets.items():
        need(isinstance(target, dict), "the target %s is not an object" % key)
        need(target.get("function"), "the target %s has no function" % key)
        for field, value in target.items():
            need(isinstance(value, str) and value, "%s of the target %s is not a string" % (field, key))
    need(isinstance(manifest.get("artifacts", {}), dict), "artifacts is not an object")
    return manifest


class Recorder:
    """Runs checks, prints their lines without private values, keeps everything."""

    def __init__(self, live, scrubber, report):
        self.live = live
        self.scrubber = scrubber
        self.report = report
        self.checks = []

    def run(self, name, function, about):
        live = self.live
        live.findings, live.notes = [], []
        status, detail, public = "ok", "", ""
        try:
            if live.emulator and name in EMULATOR:
                raise Skip(EMULATOR[name])
            function(live)
            if live.findings:
                status = "warn"
            detail = "; ".join(live.findings + live.notes)
        except CheckFailed as failure:
            status, detail = "FAIL", str(failure)
        except Skip as reason:
            status, detail, public = "skip", str(reason), str(reason)
        except NotProven as reason:
            status, detail, public = "open", str(reason), reason.public
        except AwsError as error:
            status, detail, public = "open", str(error), "AWS or the CLI refused a call"
        self.checks.append({
            "name": name, "status": status, "about": about, "detail": detail, "public": public, "findings": live.findings + live.notes,
        })
        self.report(Result("aws", name, status, self.scrubber.scrub(detail)))


def run(path, unmodeled, report, say=print, clock=aws_checks.Clock, command=run_command, http=request):
    """Runs the section. The last three arguments let --prove replace AWS and time."""
    manifest = load_manifest(path)
    check_environment(manifest["endpoint_url"])
    if any(target in manifest["targets"] for target in L3_TARGETS):
        if not unmodeled or not os.path.isfile(unmodeled):
            raise CannotRun("--unmodeled must name the unmodeled.json file, because the manifest has events targets")
        try:
            unmodeled = load_unmodeled(unmodeled)
        except CheckFailed as failure:
            raise CannotRun(str(failure))
    folder = os.path.dirname(os.path.abspath(path))
    captures = os.path.join(folder, "captures")
    scrubber = Scrubber(manifest)

    def tell(text):
        say("... " + scrubber.scrub(text))

    with tempfile.TemporaryDirectory(prefix="blood-lambda-check-") as scratch:
        aws = Aws(manifest["region"], manifest["endpoint_url"], scratch, command)
        live = Live(manifest, aws, unmodeled, captures, clock, tell, http)
        version = aws.version()
        # A target that AWS does not know means the wrong manifest or account.
        for key in live.targets:
            try:
                aws.configuration(live.targets[key]["function"])
            except AwsError as error:
                raise CannotRun(scrubber.scrub("the function of the target %s cannot be read: %s" % (key, error)))
        for name, _, _, cases in aws_checks.SOURCES:  # captures of an earlier run
            for case, _ in cases:
                old = os.path.join(captures, "%s-%s.json" % (name, case))
                if os.path.exists(old):
                    os.remove(old)
        recorder = Recorder(live, scrubber, report)
        measuring = Measuring(live)
        finished = False
        try:
            try:
                tell("measuring cold starts and warm calls, a few minutes")
                recorder.run("l6-cold-starts", measuring.cold_starts, "Lambda's report lines of new environments")
                recorder.run("l6-warm-calls", measuring.warm_calls, "Lambda's report lines of environments in use")
            finally:
                left = measuring.restore()
                if left:
                    tell("the variable %s could not be removed from: %s. It does no harm" % (aws_checks.COLD_START, ", ".join(left)))
            for name, function, about in every_check(live):
                recorder.run(name, function, about)
            finished = True
        finally:
            files = write(folder, {
                "date": time.strftime("%Y-%m-%d", time.gmtime(clock.wall())),
                "region": manifest["region"],
                "emulator": live.emulator,
                "cli": version,
                "finished": finished,
                "checks": recorder.checks,
                "wanted": {"cold": measuring.cold, "warm": measuring.warm},
                "samples": {} if live.emulator else live.samples,
                "dropped": live.dropped,
                "sizes": manifest.get("artifacts", {}),
                "paced": live.paced,
                "observed": live.observed,
            }, scrubber)
            tell("private results: %s" % os.path.basename(files[0]))
            tell("results to publish: %s, both next to the manifest" % os.path.basename(files[1]))


def run_standin(name, report):
    """For --prove: the section against a stand-in for AWS, with virtual time."""
    import sys

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "standins"))
    from aws_broken import variants

    with tempfile.TemporaryDirectory(prefix="blood-lambda-check-") as folder:
        cloud = variants()[name](folder)
        paths = [os.path.join(folder, part) for part in ("deployment.json", "unmodeled.json")]
        for path, content in zip(paths, (cloud.manifest, cloud.unmodeled())):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(content, handle)
        run(paths[0], paths[1], report, say=lambda text: None, clock=cloud.clock, command=cloud.run)
        with open(os.path.join(folder, "results.md"), encoding="utf-8") as handle:
            public = handle.read()
        problems = cloud.problems(public)
        report(Result("aws", "itself", "FAIL" if problems else "ok", "; ".join(problems)))
