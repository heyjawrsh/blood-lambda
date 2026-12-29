# Lambda runtime check

This check decides whether a probe handler speaks the AWS Lambda runtime API correctly, and whether a second probe handles typed AWS events correctly. It treats both as black boxes and never looks at their source.

## Run it

```
./run.sh --probe path/to/macos/probe --bootstrap path/to/linux/bootstrap
./run.sh --probe path/to/macos/probe --section fake
./run.sh --bootstrap path/to/linux/bootstrap --section rie
./run.sh --events-probe path/to/macos/events-probe --unmodeled path/to/unmodeled.json --section events-fake
./run.sh --events-bootstrap path/to/linux/events-bootstrap --unmodeled path/to/unmodeled.json --section events-rie
./run.sh --prove
```

Without `--section`, every section runs whose files are given. The others are listed as skipped.

It prints one line per check, then a summary.

- `ok`: the check passed.
- `FAIL`: the probe broke something its contract or AWS's documentation requires.
- `warn`: the probe differs on something that is not required. Warnings do not change the exit status.

The exit status is 0 if every check passes, 1 if any check fails, and 2 if the check could not run.

## What it needs

- Python 3.9 or later. No packages.
- `fake`: a Mac with an arm64 processor, because the probe is a native macOS program. Takes about 35 seconds.
- `rie`: Docker, able to run `linux/arm64` containers. Takes a few seconds once the base image is there. The first run pulls `public.ecr.aws/lambda/provided:al2023`, about 190 MB.
- `events-fake`: the same Mac. Takes a few seconds. It handles about 1,300 events, so a probe that opens a new connection for each call uses about 2,500 local ports. Wait half a minute between runs if you run it many times in a row.
- `events-rie`: the same Docker setup, with one container per event kind. Takes under a minute.
- `--prove`: all of the above, and network access to install Python in a temporary image. Takes about 10 minutes.

Ports are picked at run time. Containers are named `blood-lambda-check-...` and are removed at the end, also after Ctrl-C. The base image and Docker's build cache stay.

## What it covers

**`fake`** starts the macOS probe against a small server that plays the Lambda service. It sees every byte the probe sends. It covers:

- the request lines, the request ids and the order of calls
- a 32 second wait for an invocation, with no timeout and no polling
- every `op` in the contract, and events the probe must reject
- the error header and the error body
- HTTP details: header case and layout, responses that arrive in pieces, chunked bodies
- the startup failure path and its exit status

**`rie`** runs the Linux bootstrap in the Lambda base image, under the Runtime Interface Emulator that ships in it, and posts events to the emulator. It covers the same operations as far as they show from outside. It also checks that the process survives errors and what the emulator reports when startup fails.

## The probe's contract

The probe takes a JSON object with a string field `op`.

| Payload | Result |
| --- | --- |
| `{"op":"echo","value":V}` | `{"value":V}` |
| `{"op":"context"}` | `request_id`, `function_arn`, `deadline_ms`, `remaining_ms`, `trace_id`, `function_name`, `memory_mb` |
| `{"op":"count"}` | `{"count":N}`, the number of invocations this process has received, this one included |
| `{"op":"sleep","ms":N}` | `{"slept":N}` after about N milliseconds |
| `{"op":"size","bytes":N}` | `{"data":S}`, S being N times the letter `a`, for N up to 5,000,000 |
| `{"op":"fail","type":T,"message":M}` | an invocation error with that type and message |
| not JSON, or no string `op` | an invocation error of type `InvalidEvent` |
| any other `op` | an invocation error of type `UnknownOp` that names the op |

The process keeps running after every error. Every invocation error carries the `Lambda-Runtime-Function-Error-Type` header with the same value as `errorType` in the body, and the body has string fields `errorType` and `errorMessage`. The header rule holds for types in printable ASCII with no leading or trailing space. An empty type gives an empty header value. For other types only the body is defined. With `PROBE_INIT_FAIL=1` it reports an init error of type `InitFailed`, exits with a non-zero status and never asks for an invocation.

Numbers: integers in the signed 64-bit range must come back exactly. Numbers with a fraction or an exponent must come back as the same 64-bit float. An integer beyond 64 bits only warns, and only if its value as a 64-bit float changes.

## Typed events

The events probe reads the environment variable `PROBE_EVENT` once at startup. The value picks one kind of event. Any other value, or none, is a startup failure as above.

| Kind | Event | Answer |
| --- | --- | --- |
| `sqs`, `sns`, `s3`, `eventbridge` | the event from that service | typed echo |
| `sqs_batch` | an SQS event | partial batch response |
| `apigw_rest` | API Gateway REST API proxy request | HTTP response |
| `apigw_http`, `function_url` | payload format 2.0 request | HTTP response |

A typed echo is the event decoded into a typed value and encoded again under AWS's field names.

- **Rule A.** AWS's documented samples come back equal. `unmodeled.json` lists paths that may be missing.
- **Rule B.** Nothing is made up. A field that was not in the event is absent or null in the answer.
- **Rule C.** Unknown keys cause no error and are not echoed. Optional fields may be null or absent. Many records come back in order.
- **Rule D.** An event with the wrong structure is an `InvalidEvent` error, and the process keeps serving. That includes an SQS, SNS or S3 event without `Records`, and a modeled field of the wrong JSON type.
- **Rule E.** Nothing is lost. A field that a documented sample shows with a value comes back from every valid event, unless `unmodeled.json` lists it.

`sqs_batch` answers `{"batchItemFailures":[{"itemIdentifier":ID}]}` with the `messageId` of every record whose `body` is exactly `fail`.

The HTTP kinds answer with a response object whose `body` is the typed echo as a JSON string. The query string parameter `mode` changes it: `status` uses the status in `code`, `base64` returns the request body in base64, `cookies` (payload format 2.0) returns two cookies, and `multi` (REST) returns a header with two values.

### How the rules are read

- Null and absent are the same, except inside the EventBridge `detail`, which comes back unchanged.
- Losing a field that rule E does not cover only warns.
- In objects whose keys are data, such as `headers` or `messageAttributes`, an added key is data and must come back if its value has the type that map holds. With a value of another type, the event may be refused or the entry may come back.
- Inside an API Gateway `authorizer`, a new key may come back or not. The claims that AWS's sample shows must come back.
- AWS's SNS sample writes `SigningCertURL` and `UnsubscribeUrl`. Other spellings of these two fields exist, so `SigningCertUrl` and `UnsubscribeURL` are accepted too, in the event and in the answer.
- `status` without a whole number in `code`, and `base64` when the request body is flagged as base64 but is not, may give any answer or error. The process must not exit and must serve the next event.
- `unmodeled.json` maps each kind to a list of paths. Dots separate keys, `[]` after a key means every element, and `*` means every key. A listed path covers everything below it. If a listed path does come back, it must be right.

### Fixtures

`fixtures/` holds AWS's documented samples, one folder per kind. `source.json` next to them gives the page, the heading and the date. The values are AWS's. Only the white space was changed. `sqs_batch` uses the SQS samples; its own folder holds AWS's sample response.

## How the check is tested

`./run.sh --prove` runs the check against stand-ins written in Python. `standins/good.py` follows the whole contract and must pass everything without a warning. Each class in `standins/broken.py` plants one bug, and the checks named for it in `prove.py` must catch it. The run also fails if a check has no bug aimed at it.

The events sections work the same way, with `standins/events_good.py`, `standins/events_broken.py` and `prove_events.py`. `events-fake` proves every check for every kind. `events-rie` runs each bug for one kind, because containers are slow. The two `standins/unmodeled-*.json` files prove that the unmodeled list exempts what it names and nothing else. `test_events.py` tests the path syntax and the comparison on their own.

## About the emulator

Seen with the emulator in the `provided:al2023` image:

- A response may be up to 6,291,556 bytes. A larger one is replaced by an error of type `Function.ResponseSizeTooLarge`.
- A request larger than that is cut off without an error, so the probe sees invalid JSON.
- Payloads above about 2 KB reach the probe with chunked transfer encoding.
- A function error comes back as HTTP 200 with the probe's error body. The error type header is dropped.
- A failed startup comes back as HTTP 502 with the init error body.
- A function that runs too long gives HTTP 200 and the text `Task timed out after N.00 seconds`. The emulator then restarts it.
- It sends the probe no trace id and no invocation id.

## What it does not cover

- The real Lambda service, its freezing and thawing, and its limits.
- Response streaming, extensions, SnapStart and Managed Instances.
- Event sources that are not in the table above.
- What the probe does when the handler crashes.
- The `_X_AMZN_TRACE_ID` variable, which is not visible from outside the probe.
- Speed, memory use and leaks over many invocations.

## References

- [Using the Lambda runtime API](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html)
- [Building a custom runtime](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-custom.html)
- [Defined runtime environment variables](https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html#configuration-envvars-runtime)
- [Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)
- The pages behind the event samples are in `fixtures/*/source.json`
- [Runtime Interface Emulator](https://github.com/aws/aws-lambda-runtime-interface-emulator)
