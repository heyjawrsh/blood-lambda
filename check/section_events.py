"""Sections `events-fake` and `events-rie`: typed AWS events.

Both run the checks in events_checks.py, one probe process or container per
kind. `events-fake` uses the fake runtime API and also sees headers and exit
statuses. `events-rie` uses the emulator in the Lambda base image.
"""

from concurrent.futures import ThreadPoolExecutor

import section_fake
import section_rie
from common import CheckFailed, check_artifact, clip, expect_error_body, parse_json, run_check
from events_checks import KINDS, load_unmodeled, run_kind
from fakeapi import ERROR_TYPE_HEADER, INTERRUPTED, Session

# PROBE_EVENT for the two startup failures. None leaves it unset.
STARTUP = [("startup-no-kind", None), ("startup-unknown-kind", "kinesis"), ("startup-wrong-case", "SQS")]


class WithEnv:
    """A probe with more environment variables."""

    def __init__(self, probe, env):
        self.command = probe.command
        self.image = probe.image
        self.files = probe.files
        self.env = dict(probe.env, **env)


def kind_env(kind):
    return {} if kind is None else {"PROBE_EVENT": kind}


class FakeDriver:
    """Sends events through the fake runtime API."""

    def __init__(self, probe):
        self.probe = probe
        self.session = None
        self.broken = True

    def begin(self):
        """Called before each check. Replaces a probe that a check broke."""
        if self.session and (self.broken or self.session.process.poll() is not None or self.session.api.problems):
            self.stop()
        if self.session is None:
            self.session = Session(self.probe)
        self.process = self.session.process
        self.broken = False

    def stop(self):
        if self.session:
            self.session.__exit__()
            self.session = None

    def invoke(self, payload):
        self.broken = True  # until an answer arrives
        answer = self.session.invoke(payload)
        self.broken = False
        return answer

    def send(self, payload):
        return self.session.expect("response", *self.invoke(payload))

    def check_error(self, invocation, request, what):
        body = self.session.expect("error", invocation, request)
        expect_error_body(body, "InvalidEvent", what)
        # Phase 1 contract: every invocation error carries the header.
        seen = request.header(ERROR_TYPE_HEADER)
        if seen != "InvalidEvent":
            raise CheckFailed(
                "%s: expected the header %s: InvalidEvent, saw %s"
                % (what, ERROR_TYPE_HEADER, "no such header" if seen is None else seen)
            )
        return body

    def reject(self, payload, what=None):
        self.check_error(*self.invoke(payload), what or "payload %s" % (clip(payload, 80) or "(empty)"))

    def either(self, payload):
        """Accepts an answer or an InvalidEvent error. Returns (accepted, body)."""
        invocation, request = self.invoke(payload)
        if request.target.endswith("/error"):
            return False, self.check_error(invocation, request, "payload %s" % clip(payload, 80))
        return True, self.session.expect("response", invocation, request)

    def anything(self, payload):
        """Any answer or error, as long as it is for this invocation."""
        invocation, request = self.invoke(payload)
        prefix = "/2018-06-01/runtime/invocation/%s/" % invocation.request_id
        if request.method != "POST" or request.target not in (prefix + "response", prefix + "error"):
            raise CheckFailed("expected a response or an error for this invocation, saw %s" % request)

    def same_process(self):
        if self.session.process is not self.process or self.process.poll() is not None:
            raise CheckFailed("expected the probe to keep running" + self.session.explain())


class RieDriver:
    """Posts events to the emulator. It hides headers and the process."""

    def __init__(self, container):
        self.container = container

    def begin(self):
        pass

    def either(self, payload):
        # Observed: an error comes back as HTTP 200 with the probe's error body.
        body = self.container.success(payload)
        if isinstance(body, dict) and "errorType" in body:
            expect_error_body(body, "InvalidEvent", "payload %s" % (clip(payload, 80) or "(empty)"))
            return False, body
        return True, body

    def send(self, payload):
        accepted, body = self.either(payload)
        if not accepted:
            raise CheckFailed("payload %s: expected an answer, saw the error %s" % (clip(payload, 80), clip(repr(body))))
        return body

    def reject(self, payload, what=None):
        accepted, body = self.either(payload)
        if accepted:
            raise CheckFailed(
                "%s: expected an InvalidEvent error, saw %s"
                % (what or "payload %s" % (clip(payload, 80) or "(empty)"), clip(repr(body)))
            )

    def anything(self, payload):
        status, body = self.container.invoke(payload)
        if status != 200:  # observed: 502 is the answer when the process has gone
            raise CheckFailed("the emulator answered HTTP %d, so the probe's process exited: %s" % (status, clip(repr(body))))

    def same_process(self):
        pass  # a restart shows as HTTP 502, which fails the check before this


def before(section, probe, unmodeled_path, artifact_kind, report):
    """The checks that need no probe. Returns the unmodeled patterns."""
    if probe.artifact:
        report(run_check(section, "artifact-format", check_artifact, probe.artifact, artifact_kind))
    loaded = {}
    report(run_check(section, "unmodeled-file", lambda: loaded.update(load_unmodeled(unmodeled_path))))
    # With a file that cannot be read, nothing is exempt.
    return loaded or {kind: [] for kind in KINDS}


def run_all(section, kinds, startup, one_kind, one_startup, workers, report):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [pool.submit(one_kind, kind) for kind in kinds]
        jobs += [pool.submit(one_startup, name, value) for name, value in (STARTUP if startup else [])]
        try:
            for job in jobs:
                for result in job.result():
                    report(result)
        except BaseException:
            INTERRUPTED.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise


def run_fake(probe, unmodeled_path, report, kinds=KINDS, startup=True):
    section = "events-fake"
    unmodeled = before(section, probe, unmodeled_path, "macos", report)

    def one_kind(kind):
        driver = FakeDriver(WithEnv(probe, kind_env(kind)))
        try:
            return run_kind(section, kind, driver, unmodeled[kind], INTERRUPTED)
        finally:
            driver.stop()

    def one_startup(name, value):
        failing = WithEnv(probe, kind_env(value))

        def check():
            # The three things a startup failure must do, as in phase 1.
            with Session(failing) as session:
                section_fake.expect_init_error(session)
                section_fake.expect_init_exit(session, "an unusable PROBE_EVENT")
                if session.next_count():
                    raise CheckFailed("expected no request for an invocation, saw one" + session.explain())

        return [run_check(section, name, check)]

    run_all(section, kinds, startup, one_kind, one_startup, 8, report)


def run_rie(probe, unmodeled_path, report, print_logs, kinds=KINDS, startup=True):
    section = "events-rie"
    unmodeled = before(section, probe, unmodeled_path, "linux", report)
    section_rie.prepare(probe.image)
    logs = []

    def with_container(value, work):
        containers = section_rie.Containers()
        try:
            container = containers.start(WithEnv(probe, kind_env(value)))
            results = work(container)
            if any(result.status == "FAIL" for result in results):
                logs.append((container.name, container.logs(40)))
            return results
        finally:
            containers.remove_all()

    def one_kind(kind):
        return with_container(
            kind, lambda container: run_kind(section, kind, RieDriver(container), unmodeled[kind], INTERRUPTED)
        )

    def one_startup(name, value):
        return with_container(
            value, lambda container: [run_check(section, name, section_rie.init_failure, container)]
        )

    run_all(section, kinds, startup, one_kind, one_startup, 4, report)
    for name, text in logs:
        print_logs(name, text)
