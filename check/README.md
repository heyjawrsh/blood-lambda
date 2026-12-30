# Lambda runtime check

This check decides whether a probe handler speaks the AWS Lambda runtime API correctly, whether a second probe handles typed AWS events correctly, and whether a third streams its responses correctly. One more section checks all three on real AWS. It treats all of them as black boxes and never looks at their source.

## Run it

```
./run.sh --probe path/to/macos/probe --bootstrap path/to/linux/bootstrap
./run.sh --probe path/to/macos/probe --section fake
./run.sh --bootstrap path/to/linux/bootstrap --section rie
./run.sh --events-probe path/to/macos/events-probe --unmodeled path/to/unmodeled.json --section events-fake
./run.sh --events-bootstrap path/to/linux/events-bootstrap --unmodeled path/to/unmodeled.json --section events-rie
./run.sh --stream-probe path/to/macos/stream-probe --section stream-fake
./run.sh --stream-bootstrap path/to/linux/stream-bootstrap --section stream-rie
./run.sh --deployment path/to/deployment.json --unmodeled path/to/unmodeled.json --section aws
./run.sh --prove
```

Without `--section`, every section runs whose files are given. The others are listed as skipped.

It prints one line per check, then a summary.

- `ok`: the check passed.
- `FAIL`: the probe broke something its contract or AWS's documentation requires.
- `warn`: the probe differs on something that is not required. Warnings do not change the exit status.
- `open`, only in `aws`: no verdict. Something did not happen in time, or AWS refused a call.
- `skip`, only in `aws`: not run, with the reason.

The exit status is 0 if every check passes, 1 if any check fails, and 2 if the check could not run or something stayed open.

## What it needs

- Python 3.9 or later. No packages.
- `fake`: a Mac with an arm64 processor, because the probe is a native macOS program. Takes about 35 seconds.
- `rie`: Docker, able to run `linux/arm64` containers. Takes a few seconds once the base image is there. The first run pulls `public.ecr.aws/lambda/provided:al2023`, about 190 MB.
- `events-fake`: the same Mac. Takes a few seconds. It handles about 1,300 events, so a probe that opens a new connection for each call uses about 2,500 local ports. Wait half a minute between runs if you run it many times in a row.
- `events-rie`: the same Docker setup, with one container per event kind. Takes under a minute.
- `stream-fake`: the same Mac. Takes about 15 seconds.
- `stream-rie`: the same Docker setup, with three containers. Takes a few seconds.
- `aws`: a deployment, the AWS CLI logged in to its account, and network access. See "On real AWS".
- `--prove`: everything above except AWS, and network access to install Python in a temporary image. Takes about 15 minutes. Add `--section NAME` to prove one section.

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

## Response streaming

The stream probe answers every successful event with a streamed response. `stream-fake` reads that response off the raw socket: the headers, when each byte arrives, the chunk framing, the trailers, and when the connection closes. Failure messages start with the number of the rule.

The request that carries a streamed response:

- **T1.** It has `Lambda-Runtime-Function-Response-Mode: streaming` and `Transfer-Encoding: chunked`, and no `Content-Length`.
- **T2.** The body is well-formed chunked encoding, up to the final empty line, with nothing after it.
- **T3.** A `Trailer` header names both error trailers if they are sent. A response that did not fail has no trailers. No other trailer appears.
- **T4.** It is the last request on its connection, and the connection closes within 5 seconds of the reply. The probe reads the reply before it asks for the next event.
- **T5.** Bytes are sent when the handler writes them, not later.

The operations:

| Payload | Result |
| --- | --- |
| `{"op":"stream","parts":[...]}` | the parts, one write each. `b64` makes them base64, `gap_ms` adds a pause between them, `content_type` sets the content type, `http` adds an HTTP head, `fail` fails after the last part |
| `{"op":"big","bytes":N,"chunk":C}` | N letters, C at a time. `gap_ms` and `gap_at` add one pause after `gap_at` bytes |
| `{"op":"count"}` | `{"count":N}` as in the first probe |

- **S1.** Without `http`, the body is the parts joined.
- **S2.** With `http`, the content type is `application/vnd.awslambda.http-integration-response` and the body is a JSON head, exactly 8 null bytes, and the parts. The head is there even without parts.
- **S3.** A failure after the first byte ends the response with the two error trailers. The second one is base64 of a JSON object. Nothing goes to the error endpoint. This is exact while both trailer lines are under 3,500 bytes. A longer message may be cut. A type that is too long on its own is not defined.
- **S4.** A failure before the first byte is an ordinary call to the error endpoint. With only a head, or only empty parts, both ways are accepted.
- **S5.** The process serves the next event after all of these.
- **S6.** The parts arrive with the pauses between them.

Through a function URL the input is in the event's `body`. An event without `op`, with an object `requestContext` and a string `body`, is read from there, after decoding base64 if the event says so.

Inputs that these rules do not define may give any answer. There must be exactly one report, the framing must hold, and the process must keep serving.

### Timing

| Test | Pause | Passes if |
| --- | --- | --- |
| 4 parts, up to 64 KiB each | 500 ms | each part arrives at least 250 ms before the next, the first within 750 ms, and all of it within 2,700 ms |
| 3 parts of 1 MiB | 1,500 ms | the same, with 750 ms, 1,500 ms and 5,400 ms |
| `big` with a pause in the middle | 800 ms | the bytes before the pause arrive at least 400 ms before the rest, and within 720 ms |
| `big` with the pause at the end | 800 ms | the last bytes arrive at least 400 ms before the end of the response |

- A probe that holds data until the handler finishes sends everything at once, so the space between two parts is close to 0. Half the pause is far from both 0 and the full pause.
- A probe that is one write late shows the right spaces except the last one.
- A probe that runs the handler first and then plays the writes back sends its first part too late.
- Each test gets three attempts and needs one good one. A busy machine can delay an honest probe once. A probe that buffers is wrong every time.
- A delay of less than about half the pause is not seen.

### What the emulator does with a streamed response

AWS does not document this. The findings come from the emulator in `public.ecr.aws/lambda/provided:al2023`, with the correct stand-in. `stream-rie` expects the same answers from the probe, and `--prove` fails if they change. To see them, start the stand-in:

```
docker build --platform linux/arm64 -t blood-lambda-check-try -f standins/Dockerfile standins
docker run --rm --platform linux/arm64 --name blood-lambda-check-try -p 127.0.0.1:19000:8080 \
  -v "$PWD/standins/stream_good.py:/var/task/bootstrap:ro" \
  -v "$PWD/standins/good.py:/var/task/good.py:ro" blood-lambda-check-try probe
```

Then, in another terminal:

```
URL=http://localhost:19000/2015-03-31/functions/function/invocations
```

- **The body arrives whole, at the end.** Nothing comes before the 3 seconds are over:
  `curl -sN "$URL" -d '{"op":"stream","parts":["a","b","c","d"],"gap_ms":1000}'`
- **The content type is lost.** The emulator guesses one from the bytes. This shows `text/plain`:
  `curl -si "$URL" -d '{"op":"stream","parts":["a"],"content_type":"text/x-probe"}'`
- **The HTTP head stays in the body** as JSON and 8 null bytes. It does not become a status or headers:
  `curl -s "$URL" -d '{"op":"stream","parts":["a"],"http":{"status":201}}' | xxd`
- **Both error trailers are dropped.** A failed stream looks like a success:
  `curl -si "$URL" -d '{"op":"stream","parts":["a"],"fail":{"type":"T","message":"m"}}'`
- **At most 6,291,556 bytes.** One more gives `Function.ResponseSizeTooLarge`:
  `curl -s "$URL" -d '{"op":"big","bytes":6291557,"chunk":65536}'`
- **There is no streaming invoke path.** This is a 404:
  `curl -si http://localhost:19000/2021-11-15/functions/function/response-streaming-invocations -d '{}'`

Add `-e AWS_LAMBDA_MAX_CONCURRENCY=1` to `docker run`, and the emulator takes its path for Lambda Managed Instances. The body still arrives whole, but more gets through:

- **The content type and the response mode are passed on.** The second command above shows them.
- **A failed stream gives the decoded error body** and an `Error-Type` header. The parts sent before it are dropped. The fourth command shows it. The type is passed on if it looks like `Function.Name`, and is `Runtime.Unknown` otherwise.
- **An event is refused with `Runtime.Unavailable`** if the probe has not asked for one yet. It also happens for about half a second after a response of 20 MB, which is far over the limit. `stream-rie` sends no such response, and it tries a refused event again for 10 seconds.
- **The probe gets an invocation id.** It need not send it back. A wrong one is refused.
- **Without a `Trailer` header the error trailers are ignored**, and the failed stream looks like a success. Naming one of the two is enough for the emulator.
- **With `PROBE_INIT_FAIL=1` the container exits**, so a failed startup is only checked in the default mode.

In both modes, **trailers of more than 4,096 bytes are refused**: the emulator closes the connection. Lines of 4,093 bytes got through and 4,097 did not. The stand-in cuts its messages before that. This one does not:

```
docker run --rm --platform linux/arm64 --name blood-lambda-check-try -p 127.0.0.1:19000:8080 \
  -v "$PWD/standins/stream_broken.py:/var/task/bootstrap:ro" \
  -v "$PWD/standins/stream_good.py:/var/task/stream_good.py:ro" \
  -v "$PWD/standins/good.py:/var/task/good.py:ro" \
  -e STANDIN_BREAK=never-shortens-messages blood-lambda-check-try probe
python3 -c 'import json; print(json.dumps({"op":"stream","parts":["a"],"fail":{"type":"T","message":"m"*2957}}))' \
  | curl -si "$URL" -d @-
```

A probe needs nothing here beyond the rules above. A probe that breaks T4 by asking for the next event before it has the reply may have that request refused. It does not happen every time, so `stream-fake` has the check for it.

### What only `stream-fake` shows

`stream-fake` always runs the macOS program, never the Linux one. So the rules below are not proven for the Linux build.

The emulator hides these:

- when the bytes arrive (T5, S6)
- whether the `Trailer` header names both trailers, other trailers, a stray `Content-Length`, and bytes after the end (T1, T2, T3)
- whether the connection is closed or used again, and whether the probe always waits for the reply (T4)
- the type trailer when it is empty or cannot be a header value
- responses of more than 6,291,556 bytes

## On real AWS

`aws` checks a deployment. It reads one file, the manifest that the deploy script writes, and creates no resources.

```
./run.sh --deployment path/to/deployment.json --unmodeled path/to/unmodeled.json --section aws
```

It takes about 10 to 20 minutes. Most of that is waiting for AWS. Lines that start with `...` say what it waits for.

### What it does to the account

- It uses the AWS CLI with the login that is already there. It never reads or prints credentials. Account ids, ARNs, URLs and names are replaced before a line is printed.
- It sends test traffic to the deployed functions, queues, topic, bucket, event bus and URLs. That includes one small object in the bucket.
- It sets one variable, `BLP_COLD_START`, on the functions `probe` and `rust-probe`, because a changed configuration makes Lambda start new environments. It removes the variable at the end, also after Ctrl-C.
- It deletes nothing. The object and the failed messages stay until the teardown script runs.
- It stops before any traffic if the manifest is incomplete, if a function in it does not exist, or if the manifest is for real AWS and `AWS_ENDPOINT_URL` is set.

`aws_cli.py` holds every AWS call the check can make.

### What it checks

| Checks | What |
| --- | --- |
| `l6-...` | 10 cold starts and 30 warm calls of each probe, one probe after the other. They run first. |
| `l1-...` | the first probe's contract through `Invoke`, for the Blood and the Rust probe |
| `l2-...` | a real event from each source arrives. A small function logs it, and the check saves it in `captures/`. |
| `l3-...` | each real event goes to the typed probe, unchanged, and must come back complete (rules B and E) |
| `l4-...` | the HTTP client sees the status, headers, cookies and body of the typed responses. Of seven messages, only the three with the body `fail` reach the dead-letter queue. |
| `l5-...` | streaming through the function URL: pauses, HTTP head, 20 MB, failures |

- A target that is not in the manifest is skipped, not failed.
- A field in a real event that the type drops is a failure if AWS's sample shows it, and a warning otherwise.
- A cold sample counts only if Lambda's report line has an init duration. A warm one counts only if it has none. Others are dropped and tried again, up to 20 tries for the 10 cold ones and 60 for the 30 warm ones.
- What a client sees of a failure in the middle of a stream is written down and not judged. AWS does not document it.
- `InvokeWithResponseStream` is not run. AWS CLI v2 leaves that command out, and the check does not sign requests itself. So it stays unproven on AWS that a late failure is reported with its type and message.

### Waiting

| For | At most |
| --- | --- |
| one CLI call | 120 seconds |
| a changed function to be ready | 180 seconds |
| a new URL to answer, before it is judged | 60 seconds |
| all real events together, sent again every 60 seconds | 300 seconds |
| the failed messages and the empty queue | visibility timeout x receive count + 250 seconds, so 340 seconds with 30 and 3 |
| the next byte of an HTTP response | 60 seconds |

If a limit passes, the check says `open`, not `FAIL`. The HTTP checks are the exception: after the 60 seconds a URL is judged by what it answers.

### The results

Both files are written next to the manifest, also if the run stops early.

- `results.json` holds everything. It is private.
- `results.md` can be published. It is built from the check's own words, field names and numbers. Everything that looks like an account id, ARN, URL, name, request id or IP address is removed after that, and the file is not written if any is left.

### On an emulator

If the manifest has an `endpoint_url`, every CLI call gets it as `--endpoint-url`. The run then shows that the check works, and it reports no measurements. Seen with LocalStack 4.7.0, community edition:

- The report line never has an init duration.
- There are no HTTP APIs.
- A function URL drops the cookies of a response.
- `RESPONSE_STREAM` is accepted, but the whole answer is read as one JSON response.
- The filter pattern for logs is ignored.
- AWS CLI v1, which is in its image, ignores `AWS_ENDPOINT_URL` for SQS and calls real AWS. The option `--endpoint-url` works.

If `aws` runs in a container, it must see the check's temporary files. Point `TMPDIR` at a folder that is mounted there under the same path.

## How the check is tested

`./run.sh --prove` runs the check against stand-ins written in Python. `standins/good.py` follows the whole contract and must pass everything without a warning. Each class in `standins/broken.py` plants one bug, and the checks named for it in `prove.py` must catch it. The run also fails if a check has no bug aimed at it.

The events sections work the same way, with `standins/events_good.py`, `standins/events_broken.py` and `prove_events.py`. `events-fake` proves every check for every kind. `events-rie` runs each bug for one kind, because containers are slow. The two `standins/unmodeled-*.json` files prove that the unmodeled list exempts what it names and nothing else. `test_events.py` tests the path syntax and the comparison on their own.

For streaming, `standins/stream_good.py` is the correct one, `standins/stream_broken.py` holds the broken ones, and `prove_stream.py` names the checks that must catch them. Two more stand-ins do nothing at all, and every check must fail for them.

For `aws`, `standins/aws_good.py` plays AWS with a correct deployment. It answers the CLI commands, serves the URLs on a local port, and keeps its own clock, so that waiting takes no time. `standins/aws_broken.py` plants one fault at a time, in a probe, in the deployment or in AWS, and `prove_aws.py` says what each must lead to. A fault of AWS alone must never be called a failure of the probe. `test_aws.py` tests the parts: the report line, what may be published, that the variable is put back, and what stops the run. None of this needs an AWS account or an emulator, and none of it has seen real AWS.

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

- The real Lambda service, except in `aws`. Its freezing and thawing, and its limits, are not tested there either.
- Extensions, SnapStart, and Managed Instances beyond the emulator's mode for them.
- Whether the pauses come from the package under test or from code in the probe.
- Peak memory. `big-memory` only warns if a 20 MB response makes the probe grow by more than 10 MiB.
- Event sources that are not in the table above.
- What the probe does when the handler crashes.
- The `_X_AMZN_TRACE_ID` variable, which is not visible from outside the probe.
- Speed, memory use and leaks over many invocations. `aws` measures single calls.

## References

- [Using the Lambda runtime API](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-api.html)
- [Building a custom runtime](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-custom.html)
- [Defined runtime environment variables](https://docs.aws.amazon.com/lambda/latest/dg/configuration-envvars.html#configuration-envvars-runtime)
- [Response streaming in a custom runtime](https://docs.aws.amazon.com/lambda/latest/dg/runtimes-custom.html#runtimes-custom-response-streaming)
- [API Gateway format for response streaming](https://docs.aws.amazon.com/apigateway/latest/developerguide/response-transfer-mode-lambda.html)
- [AWS's Node.js runtime interface client](https://github.com/aws/aws-lambda-nodejs-runtime-interface-client), for the content type of an HTTP head
- [Lambda quotas](https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html)
- [Lambda function URLs](https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html)
- [Invoke](https://docs.aws.amazon.com/lambda/latest/api/API_Invoke.html), for the function error and the log tail
- [Handling errors for an SQS event source](https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-errorhandling.html)
- The pages behind the event samples are in `fixtures/*/source.json`
- [Runtime Interface Emulator](https://github.com/aws/aws-lambda-runtime-interface-emulator)
