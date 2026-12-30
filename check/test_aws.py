"""Tests for the parts of the aws section that run without any deployment."""

import contextlib
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

import aws_cli
import aws_results
import section_aws
from common import CannotRun, parse_json
from aws_checks import judge_echo
from events_checks import Run

STANDINS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "standins")
sys.path.insert(0, STANDINS)

from aws_broken import variants
from aws_good import Cloud

# Made-up values of every kind that must not be published.
SECRETS = {
    "account id": "123456789012", "account id with dashes": "1234-5678-9012",
    "function ARN": "arn:aws:lambda:us-east-1:123456789012:function:blp-ab12cd34-probe",
    "bucket ARN": "arn:aws:s3:::blp-ab12cd34-raw-bucket", "role ARN": "arn:aws:sts::123456789012:assumed-role/Admin/someone@example",
    "function URL": "https://abcdefghijklmnopqrstuvwxyz012345.lambda-url.us-east-1.on.aws/path?x=1",
    "API URL": "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/prod/typed", "API id": "a1b2c3d4e5",
    "queue URL": "https://sqs.us-east-1.amazonaws.com/123456789012/blp-ab12cd34-raw", "host": "a1b2c3d4e5.execute-api.us-east-1.amazonaws.com",
    "bucket": "blp-ab12cd34-raw-bucket", "function": "blp-ab12cd34-probe", "run": "ab12cd34",
    "request id": "8f507cfc-xmpl-4697-b07a-ac58fc914c95".replace("xmpl", "1a2b"), "API request id": "JKJaXmPLvHcESHA=",
    "S3 id": "vlR7PnpV2Ce81l0PRw6jlUpck7Jo5ZsQjryTjKlc5aLWGVHPZLj5NeC6qMa0emYBDXOo6QBU0Wo=",
    "trace id": "1-5759e988-bd862e3fe1be46a994272793", "IPv4": "203.0.113.77", "IPv6": "2001:db8:85a3:8d3:1319:8a2e:370:7348",
    "short IPv6": "2001:db8::7348", "access key id": "AKIAIOSFODNN7EXAMPLE", "principal": "AIDAINPONIXQXHT3IKHL2",
}

MANIFEST = {"run": SECRETS["run"], "targets": {
    "probe": {"function": SECRETS["function"]},
    "raw": {
        "function": "blp-ab12cd34-raw", "bucket": SECRETS["bucket"], "queue_url": SECRETS["queue URL"], "event_bus": "default",
        "function_url": SECRETS["function URL"], "rest_api_url": SECRETS["API URL"],
    },
}}


def quiet(name, folder, **more):
    """Runs the section against a stand-in. Returns the stand-in and the results."""
    cloud = variants()[name](folder)
    results = []
    paths = [os.path.join(folder, part) for part in ("deployment.json", "unmodeled.json")]
    for path, content in zip(paths, (cloud.manifest, cloud.unmodeled())):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(content, handle)
    options = dict({"say": lambda text: None, "clock": cloud.clock, "command": cloud.run}, **more)
    section_aws.run(paths[0], paths[1], results.append, **options)
    return cloud, results


def read(folder, name):
    with open(os.path.join(folder, name), encoding="utf-8") as handle:
        return handle.read()


class Publishing(unittest.TestCase):
    def results(self, text):
        """Results with the text in every place that holds words."""
        return {
            "date": "2026-01-02", "region": "us-east-1", "emulator": False, "cli": text, "finished": True,
            "checks": [
                {"name": "l1-x", "status": status, "about": "about " + text, "detail": text, "public": text and "public " + text, "findings": ["found (%s)" % text, text]}
                for status in ("ok", "warn", "FAIL", "open", "skip")
            ],
            "wanted": {"cold": 10, "warm": 30}, "dropped": {}, "observed": {"early failure": {"body": text}},
            "samples": {key: {"cold": [{"RequestId": text, "Duration": 1.5, "Init Duration": 20.25, "Billed Duration": 22.0, "Max Memory Used": 14.0}], "warm": []} for key in ("probe", "rust-probe")},
            "sizes": {key: {"binary_bytes": 1310720, "zip_bytes": 5000, "sha256": text} for key in ("probe", "rust-probe")},
            "paced": {"parts": 5, "gap_ms": 1000, "first_ms": 61, "total_ms": 4120},
        }

    def test_no_secret_survives(self):
        with tempfile.TemporaryDirectory() as folder:
            scrubber = aws_results.Scrubber(MANIFEST)
            for around in ("%s", "saw '%s', then", '{"a":"%s"}', "`%s`", "x=%s;", "(%s)", "[%s]", "%s.", "%s\n%s", "a|%s|b"):
                for name, secret in SECRETS.items():
                    text = around.replace("%s", secret)
                    aws_results.write(folder, self.results(text), scrubber)
                    public = read(folder, "results.md")
                    with self.subTest(name, around=around):
                        self.assertFalse(secret in public, "results.md holds it")
                        self.assertFalse(secret in scrubber.scrub(text), "scrub() left it")
                        self.assertEqual(text, json.loads(read(folder, "results.json"))["cli"])

    def test_the_guard_sees_every_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            scrubber = aws_results.Scrubber(MANIFEST)
            for name, secret in SECRETS.items():
                with self.subTest(name):
                    self.assertTrue(scrubber.leaks("before %s after" % secret))
                    # A mistake in scrub() must stop the file from being written.
                    with mock.patch.object(scrubber, "scrub", lambda text: text), tempfile.TemporaryDirectory() as empty:
                        with self.assertRaises(RuntimeError):
                            aws_results.write(empty, self.results(secret), scrubber)
                        self.assertFalse(os.path.exists(os.path.join(empty, "results.md")))

    def test_numbers_and_names_stay(self):
        with tempfile.TemporaryDirectory() as folder:
            scrubber = aws_results.Scrubber(MANIFEST)
            aws_results.write(folder, self.results("nothing private"), scrubber)
            public = read(folder, "results.md")
            self.assertNotRegex(public, r"\[[A-Z_]+\]")
            for text in ("20.25 (20.25 to 20.25)", "1,310,720", "1 of 10", "`l1-x`", "us-east-1", "after 61 ms", "after 4120 ms", "2026-01-02"):
                self.assertIn(text, public)

    def test_a_real_run_has_nothing_private_anywhere_public(self):
        for name in ("good", "changes-a-value", "drops-undocumented-field", "logs-refused", "login-expires", "url-forbidden"):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                said = []
                cloud, results = quiet(name, folder, say=said.append)
                printed = "\n".join([result.line() for result in results] + said)
                for text in (printed, read(folder, "results.md")):
                    for secret in ("123456789012", "arn:", "a1b2c3d4e5", "203.0.113.77", "blp-ab12cd34", "amazonaws", "://"):
                        self.assertNotIn(secret, text)
                    self.assertIsNone(re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", text))


class ReportLine(unittest.TestCase):
    def test_reads_all_fields(self):
        log = "START RequestId: x\nREPORT RequestId: id-1\tDuration: 1.18 ms\tBilled Duration: 22 ms\tMemory Size: 128 MB\tMax Memory Used: 15 MB\tInit Duration: 20.51 ms\t\nXRAY TraceId: 1\n"
        wanted = {"RequestId": "id-1", "Duration": 1.18, "Billed Duration": 22, "Memory Size": 128, "Max Memory Used": 15, "Init Duration": 20.51}
        self.assertEqual(wanted, aws_cli.read_report(log))
        self.assertEqual(wanted, aws_cli.read_report(log.replace("\t", " ")))

    def test_last_line_counts_and_none_is_none(self):
        two = "REPORT RequestId: a\tDuration: 1 ms\nREPORT RequestId: b\tDuration: 2 ms\tStatus: error\tError Type: Runtime.ExitError\n"
        self.assertEqual({"RequestId": "b", "Duration": 2}, aws_cli.read_report(two))
        self.assertIsNone(aws_cli.read_report("START\nEND\n"))


class Echo(unittest.TestCase):
    def test_paths_hold_no_data(self):
        sent = parse_json(b'{"Records":[{"messageId":"a","messageAttributes":{"secret-name":{"stringValue":"v","dataType":"String"}}},{"brandNew":{"inner":1}}]}', "x")
        failures, findings = judge_echo(Run("sqs", None, []), sent, {"Records": [{"messageId": "b"}, {"other": ""}]})
        self.assertEqual({"Records[].messageId", "Records[].messageAttributes", "Records[].other"}, set(failures))
        self.assertEqual({"Records[].brandNew"}, set(findings))
        _, findings = judge_echo(Run("function_url", None, []), {"headers": {"x-secret": "1"}}, {"headers": {}})
        failures, _ = judge_echo(Run("function_url", None, []), {"headers": {"x-secret": "1"}}, {"headers": {}})
        self.assertEqual({"headers.*"}, set(failures) | set(findings))


class Safety(unittest.TestCase):
    def test_variables_are_put_back_as_they_were(self):
        for interrupt_at in (None, 20, 60, 150):
            with self.subTest(interrupt_at), tempfile.TemporaryDirectory() as folder:
                cloud = Cloud(folder)
                cloud.functions["probe"].variables = {"KEEP": "me", "BLP_COLD_START": "from a run that broke off"}
                calls = []

                def command(words, environment):
                    calls.append(words)
                    if len(calls) == interrupt_at:
                        raise KeyboardInterrupt
                    return cloud.run(words, environment)

                with open(os.path.join(folder, "deployment.json"), "w") as handle:
                    json.dump(cloud.manifest, handle)
                with open(os.path.join(folder, "unmodeled.json"), "w") as handle:
                    json.dump(cloud.unmodeled(), handle)
                paths = [os.path.join(folder, name) for name in ("deployment.json", "unmodeled.json")]
                stopped = contextlib.nullcontext() if interrupt_at is None else self.assertRaises(KeyboardInterrupt)
                with stopped:
                    section_aws.run(*paths, lambda result: None, say=lambda text: None, clock=cloud.clock, command=command)
                self.assertEqual({"KEEP": "me"}, cloud.functions["probe"].variables)
                self.assertNotIn("BLP_COLD_START", cloud.functions["rust-probe"].variables)
                if interrupt_at:
                    self.assertIn("stopped early", read(folder, "results.md"))

    def test_captures_are_the_bytes_that_arrived(self):
        with tempfile.TemporaryDirectory() as folder:
            cloud, _ = quiet("good", folder)
            sent = {line[10:].strip() for _, line in cloud.logs["/aws/lambda/blp-ab12cd34-raw"] if line.startswith("RAW_EVENT ")}
            captures = os.listdir(os.path.join(folder, "captures"))
            self.assertEqual(14, len(captures))
            for name in captures:
                self.assertIn(read(folder, os.path.join("captures", name)), sent)

    def test_measurements_come_from_the_right_samples(self):
        with tempfile.TemporaryDirectory() as folder:
            quiet("init-duration-missing-now-and-then", folder)
            results = json.loads(read(folder, "results.json"))
            for key in ("probe", "rust-probe"):
                self.assertEqual([10, 30], [len(results["samples"][key][kind]) for kind in ("cold", "warm")])
                self.assertTrue(all("Init Duration" in sample for sample in results["samples"][key]["cold"]))
                self.assertFalse(any("Init Duration" in sample for sample in results["samples"][key]["warm"]))
                self.assertGreater(results["dropped"][key]["cold"], 0)

    def test_an_emulator_gives_no_measurements(self):
        with tempfile.TemporaryDirectory() as folder:
            quiet("emulator", folder)
            self.assertEqual({}, json.loads(read(folder, "results.json"))["samples"])
            public = read(folder, "results.md")
            self.assertIn("This was not AWS", public)
            self.assertNotIn("## Measurements", public)


class Refusals(unittest.TestCase):
    """Everything that must stop the run with exit status 2, before any traffic."""

    def refuse(self, change, text, environment=None, unmodeled=True):
        with tempfile.TemporaryDirectory() as folder:
            cloud = Cloud(folder)
            manifest = cloud.manifest
            manifest = change(manifest) or manifest
            path = os.path.join(folder, "deployment.json")
            with open(path, "w") as handle:
                handle.write(manifest if isinstance(manifest, str) else json.dumps(manifest))
            other = os.path.join(folder, "unmodeled.json")
            with open(other, "w") as handle:
                json.dump(cloud.unmodeled(), handle)
            with mock.patch.dict(os.environ, environment or {}):
                with self.assertRaises(CannotRun) as caught:
                    section_aws.run(path, other if unmodeled else None, self.fail, say=lambda text: None, clock=cloud.clock, command=cloud.run)
            self.assertIn(text, str(caught.exception))
            self.assertNotIn("123456789012", str(caught.exception))
            self.assertFalse({operation for operation, _ in cloud.calls} - {"lambda get-function-configuration"})
            self.assertFalse(os.path.exists(os.path.join(folder, "results.md")))

    def test_manifests(self):
        self.refuse(lambda m: "not json", "cannot read the manifest")
        self.refuse(lambda m: m.update(version=2), "expected version 1")
        self.refuse(lambda m: m.pop("region") and None, "region is missing")
        self.refuse(lambda m: m.pop("endpoint_url"), "endpoint_url is missing")
        self.refuse(lambda m: m.update(targets={}), "targets is missing or empty")
        self.refuse(lambda m: m["targets"]["probe"].clear(), "the target probe has no function")
        self.refuse(lambda m: m["targets"]["raw"].update(bucket=None), "bucket of the target raw is not a string")

    def test_wrong_account(self):
        self.refuse(lambda m: m["targets"]["probe"].update(function="blp-00000000-probe"), "the function of the target probe cannot be read")

    def test_emulator_settings_with_a_real_manifest(self):
        for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_SQS"):
            self.refuse(lambda m: None, name, environment={name: "http://localhost:4566"})

    def test_unmodeled_is_needed(self):
        self.refuse(lambda m: None, "--unmodeled", unmodeled=False)

    def test_no_cli(self):
        with self.assertRaisesRegex(CannotRun, "not on PATH"):
            aws_cli.run_command(["no-such-command-blood-lambda"], dict(os.environ))


class Commands(unittest.TestCase):
    """The one function that starts a process, with a small program instead of aws."""

    def test_output_errors_and_time_limit(self):
        def shell(script):
            return aws_cli.run_command(["/bin/sh", "-c", script], dict(os.environ))

        self.assertEqual((0, "out\n", ""), shell("echo out"))
        self.assertEqual((3, "", "no\n"), shell("echo no >&2; exit 3"))
        with mock.patch.object(aws_cli, "CALL_LIMIT", 0.2):
            self.assertEqual(255, shell("exec sleep 5")[0])

    def test_real_aws_ignores_configured_endpoints(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual("true", aws_cli.Aws("r", None, folder).environment["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"])


if __name__ == "__main__":
    unittest.main()
