"""Command line for the Lambda runtime check. Started by run.sh."""

import argparse
import json
import os
import signal
import sys
import traceback

import section_aws
import section_events
import section_fake
import section_rie
import section_stream
from common import CannotRun
from events_checks import KINDS

HERE = os.path.dirname(os.path.abspath(__file__))
STANDINS = os.path.join(HERE, "standins")
PREFIXES = {"fake": "", "rie": "", "events": "events_", "stream": "stream_"}
SECTIONS = ("fake", "rie", "events-fake", "events-rie", "stream-fake", "stream-rie", "aws")
# The options each section needs.
NEEDS = {
    "fake": ("probe",),
    "rie": ("bootstrap",),
    "events-fake": ("events_probe", "unmodeled"),
    "events-rie": ("events_bootstrap", "unmodeled"),
    "stream-fake": ("stream_probe",),
    "stream-rie": ("stream_bootstrap",),
    "aws": ("deployment",),
}


class Probe:
    """What to run: a host command for `fake`, or files in an image for `rie`."""

    def __init__(self, command=None, image=None, files=(), env=None, artifact=None):
        self.command = command
        self.image = image
        self.files = files
        self.env = env or {}
        self.artifact = artifact  # path whose file format is checked


def executable(path, option):
    if not path:
        raise CannotRun("%s is needed for this section; see --help" % option)
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise CannotRun("%s %s is not a file" % (option, path))
    if not os.access(path, os.X_OK):
        raise CannotRun("%s %s is not executable" % (option, path))
    return path


def standin_probe(name, image, prefix=""):
    script = os.path.join(STANDINS, prefix + ("good.py" if name == "good" else "broken.py"))
    modules = ["good.py"] + ([prefix + "good.py"] if prefix else [])
    return Probe(
        command=[sys.executable, script],
        image=image,
        files=[(script, "/var/task/bootstrap")]
        + [(os.path.join(STANDINS, module), "/var/task/" + module) for module in modules],
        env={"STANDIN_BREAK": name, "PYTHONDONTWRITEBYTECODE": "1"},
    )


def option(name):
    return "--" + name.replace("_", "-")


def choose_sections(options):
    """The sections to run. With `all`, those whose artifacts were given."""
    if options.section != "all":
        return (options.section,)
    if options.standin:
        return ("fake", "rie")
    if (options.events_probe or options.events_bootstrap) and not options.unmodeled:
        raise CannotRun("--events-probe and --events-bootstrap need --unmodeled; see --help")
    chosen = []
    for section in SECTIONS:
        missing = [option(name) for name in NEEDS[section] if not getattr(options, name)]
        if not missing:
            chosen.append(section)
        elif not options.json:
            print("skip %s: %s not given" % (section, " and ".join(missing)))
    if not chosen:
        raise CannotRun("no artifact was given; see --help")
    return tuple(chosen)


def run_sections(options):
    results = []

    def report(result):
        results.append(result)
        if not options.json:
            print(result.line(), flush=True)

    def print_logs(name, text):
        if not options.json:
            print("--- last log lines of container %s" % name)
            print("\n".join("    " + line for line in text.splitlines()))
            print("---", flush=True)

    sections = choose_sections(options)
    targets = {}
    if options.standin and options.section == "aws":
        section_aws.run_standin(options.standin, report)
        sections = ()
    # Every argument is checked before anything starts.
    if options.standin:
        for section in sections:
            targets[section] = standin_probe(options.standin, options.standin_image, PREFIXES[section.split("-")[0]])
    else:
        if "fake" in sections:
            path = executable(options.probe, "--probe")
            targets["fake"] = Probe(command=[path], artifact=path)
        if "rie" in sections:
            path = executable(options.bootstrap, "--bootstrap")
            targets["rie"] = Probe(
                image=section_rie.IMAGE, files=[(path, "/var/task/bootstrap")], artifact=path
            )
        if "events-fake" in sections:
            path = executable(options.events_probe, "--events-probe")
            targets["events-fake"] = Probe(command=[path], artifact=path)
        if "events-rie" in sections:
            path = executable(options.events_bootstrap, "--events-bootstrap")
            targets["events-rie"] = Probe(
                image=section_rie.IMAGE, files=[(path, "/var/task/bootstrap")], artifact=path
            )
        if "stream-fake" in sections:
            path = executable(options.stream_probe, "--stream-probe")
            targets["stream-fake"] = Probe(command=[path], artifact=path)
        if "aws" in sections and not options.deployment:
            raise CannotRun("--deployment is needed for this section; see --help")
        if "stream-rie" in sections:
            path = executable(options.stream_bootstrap, "--stream-bootstrap")
            targets["stream-rie"] = Probe(
                image=section_rie.IMAGE, files=[(path, "/var/task/bootstrap")], artifact=path
            )
    if any(section.startswith("events") for section in sections):
        if not options.unmodeled or not os.path.isfile(options.unmodeled):
            raise CannotRun("--unmodeled must name the unmodeled.json file; see --help")
        kinds = options.kinds.split(",") if options.kinds else KINDS + ("startup",)
        only = {"kinds": [kind for kind in KINDS if kind in kinds], "startup": "startup" in kinds}
    if "fake" in sections:
        section_fake.run(targets["fake"], report)
    if "rie" in sections:
        section_rie.run(targets["rie"], report, print_logs)
    if "events-fake" in sections:
        section_events.run_fake(targets["events-fake"], options.unmodeled, report, **only)
    if "events-rie" in sections:
        section_events.run_rie(targets["events-rie"], options.unmodeled, report, print_logs, **only)
    if "stream-fake" in sections:
        section_stream.run_fake(targets["stream-fake"], report)
    if "stream-rie" in sections:
        section_stream.run_rie(targets["stream-rie"], report, print_logs)
    if "aws" in sections:
        section_aws.run(options.deployment, options.unmodeled, report)
    counts = {status: sum(r.status == status for r in results) for status in ("ok", "warn", "FAIL", "open", "skip")}
    if options.json:
        print(json.dumps([[r.section, r.name, r.status, r.detail] for r in results]))
    else:
        text = "%(ok)d ok, %(warn)d warn, %(FAIL)d failed"
        if options.deployment or options.section == "aws":
            text += ", %(open)d open, %(skip)d skipped"
        print(text % counts)
    if counts["FAIL"]:
        return 1
    return 2 if counts["open"] else 0  # an open question is neither a pass nor a failure


def main():
    parser = argparse.ArgumentParser(
        prog="run.sh",
        description="Checks a probe handler against the Lambda runtime API. "
        "Exit status: 0 all checks pass, 1 a check fails, 2 the check could not run.",
    )
    parser.add_argument("--probe", help="the macOS arm64 probe, for the fake section")
    parser.add_argument("--bootstrap", help="the Linux arm64 bootstrap, for the rie section")
    parser.add_argument("--events-probe", help="the macOS arm64 events probe, for the events-fake section")
    parser.add_argument("--events-bootstrap", help="the Linux arm64 events bootstrap, for the events-rie section")
    parser.add_argument("--unmodeled", help="the events probe's unmodeled.json, for the events and aws sections")
    parser.add_argument("--stream-probe", help="the macOS arm64 stream probe, for the stream-fake section")
    parser.add_argument("--stream-bootstrap", help="the Linux arm64 stream bootstrap, for the stream-rie section")
    parser.add_argument("--deployment", help="the manifest of a deployment, for the aws section")
    parser.add_argument(
        "--section", choices=SECTIONS + ("all",), default="all",
        help="all, the default, runs every section whose artifacts are given",
    )
    parser.add_argument("--prove", action="store_true", help="test the check itself with stand-ins")
    # Used by --prove.
    parser.add_argument("--standin", help=argparse.SUPPRESS)
    parser.add_argument("--standin-image", help=argparse.SUPPRESS)
    parser.add_argument("--kinds", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    try:
        if options.prove:
            import prove

            return prove.run(options.section)
        return run_sections(options)
    except CannotRun as reason:
        print("cannot run: %s" % reason, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("cannot run: interrupted", file=sys.stderr)
        return 2
    except Exception:
        # A mistake in the check must not look like a failing probe.
        traceback.print_exc()
        print("cannot run: the check itself failed, see above", file=sys.stderr)
        return 2


if __name__ == "__main__":
    status = main()
    sys.stdout.flush()
    os._exit(status)  # do not wait for server threads
