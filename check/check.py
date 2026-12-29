"""Command line for the Lambda runtime check. Started by run.sh."""

import argparse
import json
import os
import signal
import sys

import section_fake
import section_rie
from common import CannotRun

HERE = os.path.dirname(os.path.abspath(__file__))
STANDINS = os.path.join(HERE, "standins")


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


def standin_probe(name, image):
    script = os.path.join(STANDINS, "good.py" if name == "good" else "broken.py")
    return Probe(
        command=[sys.executable, script],
        image=image,
        files=[(script, "/var/task/bootstrap"), (os.path.join(STANDINS, "good.py"), "/var/task/good.py")],
        env={"STANDIN_BREAK": name, "PYTHONDONTWRITEBYTECODE": "1"},
    )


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

    sections = ("fake", "rie") if options.section == "all" else (options.section,)
    targets = {}
    # Every argument is checked before anything starts.
    if options.standin:
        for section in sections:
            targets[section] = standin_probe(options.standin, options.standin_image)
    else:
        if "fake" in sections:
            path = executable(options.probe, "--probe")
            targets["fake"] = Probe(command=[path], artifact=path)
        if "rie" in sections:
            path = executable(options.bootstrap, "--bootstrap")
            targets["rie"] = Probe(
                image=section_rie.IMAGE, files=[(path, "/var/task/bootstrap")], artifact=path
            )
    if "fake" in sections:
        section_fake.run(targets["fake"], report)
    if "rie" in sections:
        section_rie.run(targets["rie"], report, print_logs)
    counts = {status: sum(r.status == status for r in results) for status in ("ok", "warn", "FAIL")}
    if options.json:
        print(json.dumps([[r.section, r.name, r.status, r.detail] for r in results]))
    else:
        print("%(ok)d ok, %(warn)d warn, %(FAIL)d failed" % counts)
    return 1 if counts["FAIL"] else 0


def main():
    parser = argparse.ArgumentParser(
        prog="run.sh",
        description="Checks a probe handler against the Lambda runtime API. "
        "Exit status: 0 all checks pass, 1 a check fails, 2 the check could not run.",
    )
    parser.add_argument("--probe", help="the macOS arm64 probe, for the fake section")
    parser.add_argument("--bootstrap", help="the Linux arm64 bootstrap, for the rie section")
    parser.add_argument("--section", choices=("fake", "rie", "all"), default="all")
    parser.add_argument("--prove", action="store_true", help="test the check itself with stand-ins")
    # Used by --prove.
    parser.add_argument("--standin", help=argparse.SUPPRESS)
    parser.add_argument("--standin-image", help=argparse.SUPPRESS)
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


if __name__ == "__main__":
    status = main()
    sys.stdout.flush()
    os._exit(status)  # do not wait for server threads
