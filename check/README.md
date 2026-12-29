# Lambda runtime check

This check decides whether a probe handler speaks the AWS Lambda runtime API correctly. It treats the probe as a black box and never looks at its source.

## Run it

```
./run.sh --probe path/to/macos/probe --bootstrap path/to/linux/bootstrap
./run.sh --probe path/to/macos/probe --section fake
./run.sh --bootstrap path/to/linux/bootstrap --section rie
./run.sh --prove
```

It prints one line per check, then a summary.

- `ok`: the check passed.
- `FAIL`: the probe broke something its contract or AWS's documentation requires.
- `warn`: the probe differs on something that is not required. Warnings do not change the exit status.

The exit status is 0 if every check passes, 1 if any check fails, and 2 if the check could not run.

## What it needs

- Python 3.9 or later. No packages.
- `fake`: a Mac with an arm64 processor, because the probe is a native macOS program. Takes about 35 seconds.
- `rie`: Docker, able to run `linux/arm64` containers. Takes a few seconds once the base image is there. The first run pulls `public.ecr.aws/lambda/provided:al2023`, about 190 MB.
- `--prove`: both of the above, and network access to install Python in a temporary image. Takes about 7 minutes.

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

## How the check is tested

`./run.sh --prove` runs the check against stand-ins written in Python. `standins/good.py` follows the whole contract and must pass everything without a warning. Each class in `standins/broken.py` plants one bug, and the checks named for it in `prove.py` must catch it. The run also fails if a check has no bug aimed at it.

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
- What the probe does when the handler crashes.
- The `_X_AMZN_TRACE_ID` variable, which is not visible from outside the probe.
- Speed, memory use and leaks over many invocations.

## References

- [Using the Lambda runtime API](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html)
- [Building a custom runtime](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-custom.html)
- [Defined runtime environment variables](https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html#configuration-envvars-runtime)
- [Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)
- [Runtime Interface Emulator](https://github.com/aws/aws-lambda-runtime-interface-emulator)
