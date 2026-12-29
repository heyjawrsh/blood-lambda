#!/usr/bin/env python3
"""A correct probe, written in Python, used to prove that the check can pass.

It implements every row of the contract. broken.py subclasses it to plant one
bug at a time. Works on Python 3.9 and later, standard library only.

AWS pages this follows:
  https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html
  https://docs.aws.amazon.com/lambda/latest/dg/runtimes-custom.html
"""

import http.client
import json
import os
import sys
import time

API = "/2018-06-01/runtime"


class HandlerError(Exception):
    def __init__(self, error_type, message):
        super().__init__(message)
        self.error_type = error_type
        self.message = message


def reject_constant(name):
    # json.loads accepts NaN and Infinity, which are not JSON.
    raise ValueError("not JSON: " + name)


class Probe:
    next_timeout = None  # AWS: "Do not set a timeout on the GET request".

    def __init__(self):
        self.address = os.environ["AWS_LAMBDA_RUNTIME_API"]
        self.count = 0

    # Transport

    def call(self, method, path, body=None, headers=None, timeout=None):
        connection = http.client.HTTPConnection(self.address, timeout=timeout)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def get_next(self):
        status, headers, body = self.call(
            "GET", API + "/invocation/next", timeout=self.next_timeout
        )
        if status != 200:
            raise SystemExit("next returned %d" % status)
        return headers, body

    def invocation_path(self, request_id, kind):
        return "%s/invocation/%s/%s" % (API, request_id, kind)

    def echo_headers(self, invocation):
        invocation_id = invocation.get("Lambda-Runtime-Invocation-Id")
        return {"Lambda-Runtime-Invocation-Id": invocation_id} if invocation_id else {}

    def post(self, path, body, headers):
        status, _, _ = self.call("POST", path, body=body, headers=headers)
        if status == 500:
            # AWS: "Container error. Non-recoverable state. Runtime should exit promptly."
            raise SystemExit("runtime API returned 500")

    def send_response(self, invocation, result):
        self.post(
            self.invocation_path(invocation["Lambda-Runtime-Aws-Request-Id"], "response"),
            self.encode(result),
            self.echo_headers(invocation),
        )

    def send_error(self, invocation, error_type, message):
        headers = self.echo_headers(invocation)
        headers.update(self.error_headers(error_type))
        self.post(
            self.invocation_path(invocation["Lambda-Runtime-Aws-Request-Id"], "error"),
            self.encode(self.error_body(error_type, message)),
            headers,
        )

    # Shapes

    def encode(self, value):
        return json.dumps(value, ensure_ascii=False).encode("utf-8")

    def error_headers(self, error_type):
        return {"Lambda-Runtime-Function-Error-Type": error_type}

    def error_body(self, error_type, message):
        return {"errorMessage": message, "errorType": error_type, "stackTrace": []}

    # Behaviour

    def remaining_ms(self, deadline_ms):
        return deadline_ms - int(time.time() * 1000)

    def size_data(self, count):
        return "a" * count

    def unknown_op(self, op):
        raise HandlerError("UnknownOp", "unknown op: " + op)

    def handle(self, invocation, body):
        try:
            event = json.loads(body.decode("utf-8"), parse_constant=reject_constant)
        except ValueError as error:
            raise HandlerError("InvalidEvent", "payload is not valid JSON: %s" % error)
        if not isinstance(event, dict) or not isinstance(event.get("op"), str):
            raise HandlerError("InvalidEvent", "payload is not an object with a string op")
        op = event["op"]
        if op == "echo":
            return {"value": event["value"]}
        if op == "context":
            deadline_ms = int(invocation["Lambda-Runtime-Deadline-Ms"])
            return {
                "request_id": invocation["Lambda-Runtime-Aws-Request-Id"],
                "function_arn": invocation["Lambda-Runtime-Invoked-Function-Arn"],
                "deadline_ms": deadline_ms,
                "remaining_ms": self.remaining_ms(deadline_ms),
                "trace_id": invocation.get("Lambda-Runtime-Trace-Id", ""),
                "function_name": os.environ.get("AWS_LAMBDA_FUNCTION_NAME", ""),
                "memory_mb": int(os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "0")),
            }
        if op == "count":
            return {"count": self.count}
        if op == "sleep":
            time.sleep(event["ms"] / 1000)
            return {"slept": event["ms"]}
        if op == "size":
            return {"data": self.size_data(event["bytes"])}
        if op == "fail":
            raise HandlerError(event["type"], event["message"])
        return self.unknown_op(op)

    def after_error(self):
        pass

    def init_failure(self):
        self.call(
            "POST",
            API + "/init/error",
            self.encode(self.error_body("InitFailed", "PROBE_INIT_FAIL is set")),
            self.error_headers("InitFailed"),
        )
        sys.exit(1)

    def run(self):
        if os.environ.get("PROBE_INIT_FAIL") == "1":
            self.init_failure()
        while True:
            invocation, body = self.get_next()
            self.count += 1
            try:
                result = self.handle(invocation, body)
            except HandlerError as error:
                self.send_error(invocation, error.error_type, error.message)
                self.after_error()
            else:
                self.send_response(invocation, result)


if __name__ == "__main__":
    Probe().run()
