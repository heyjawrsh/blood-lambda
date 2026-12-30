# blood-lambda

An AWS Lambda custom runtime for functions written in [Blood](https://github.com/anomalyco/blood). You write a handler, build one Linux executable named `bootstrap`, and run it on `provided.al2023`.

## Status

Pre-alpha, like Blood itself. It is built against Blood 0.0.26 and will break when Blood changes.

- **Proven:** the probe in `examples/probe` runs as a Linux arm64 `bootstrap` in `public.ecr.aws/lambda/provided:al2023`, under the emulator in that image. Success, handler errors, bad payloads, 5 MB responses and startup failure all behave as AWS documents.
- **Proven:** the typed events in `examples/events` decode the sample event from AWS's documentation for each source, in that same image and emulator, and keep every value in it.
- **Proven:** the stream probe in `examples/stream` sends each write as it is made, on macOS against a stand-in for the runtime API. The Linux build passes through the emulator with the right body, HTTP head and late error. A 20 MB response written 64 KB at a time used under 3 MB of memory on macOS.
- **Not proven:** it has never run on real AWS, so no event here came from a live queue, bucket or API. It has not been built for x86-64, load tested, or used with SnapStart, extensions or Managed Instances.
- Blood's docs call its TLS and cryptography unaudited. This package uses neither. The runtime API is plain HTTP on a local address.

## Quick start

```blood
namespace hello

@derive(std.Json)
pub struct Event { pub name: str }
@derive(std.Json)
pub struct Answer { pub greeting: str }

priv fn greet(event: Event) -> Answer fails { lambda.Error } {
    if event.name.is_empty() { fail lambda.Error { kind: "NameMissing", message: "name is empty" } }
    Answer { greeting: "Hello, ${event.name}." }
}

pub fn main() -> u8 {
    provide { lambda.Host } { lambda.run_json<Event, Answer> { event, _ => try greet(event) } }
}
```

There is no tagged release yet, so add the package by commit:

```sh
blood pkg add https://github.com/heyjawrsh/blood-lambda --name lambda --rev COMMIT \
    --caps Clock,Env,Net,Stdio --allow-ffi
```

## API

| | |
|---|---|
| `lambda.run { payload, context => .. }` | Serves invocations. `payload` is the bytes Lambda sent. Answer with `Result<std.bytes.Bytes, lambda.Error>`. |
| `lambda.run_json<In, Out> { event, context => .. }` | The same with JSON decoded and encoded. A payload that does not decode is reported as `InvalidEvent`. |
| `lambda.run_streaming { payload, context, out => .. }` | Serves invocations whose response is written in pieces. See [Stream a response](#stream-a-response). |
| `lambda.decode<T>(payload)` | Reads a payload as a type, for handlers that get bytes. |
| `lambda.fail_init(error)` | Reports that startup failed. Return its value from `main` instead of calling `run`. |
| `lambda.Context` | `request_id`, `function_arn`, `deadline_ms`, `trace_id` and `remaining_ms()`. |
| `lambda.Function.from_env()` | `name`, `memory_mb`, `version`, `log_group` and `log_stream`. |
| `lambda.Error { kind, message }` | What the caller sees as `errorType` and `errorMessage`. |
| `lambda.Host` | The services `run` needs. Add your own beside it: `provide { lambda.Host, std.sys.SystemFs } { .. }`. |

`try f()` turns a function that fails with `lambda.Error` into the `Result` a handler returns. Handlers can use local variables from `main`, so open clients and read settings there once.

`run` returns only when the runtime API itself fails. It logs why to stderr and returns 1, and Lambda starts a new process.

## Stream a response

`run_streaming` gives the handler a `lambda.Writer`. Each `out.write(bytes)` goes to Lambda when you make it, so the client can start reading before the handler is done, and the whole response is never held in memory.

```blood
priv fn count_up(payload: [u8], mut out: lambda.Writer) needs { lambda.Host } fails { lambda.Error } {
    let request = lambda.decode<lambda.http.Request>(payload)?
    let head = lambda.HttpHead {}
    head.headers.insert("content-type", "text/plain")
    out.set_http_head(head)?
    for n in 1..=5 {
        out.write("$n from ${request.raw_path}\n")?
        std.sys.Clock.sleep(std.time.millis(500))
    }
}

pub fn main() -> u8 {
    provide { lambda.Host } {
        lambda.run_streaming { payload, _, out => try count_up(payload, mut out) }
    }
}
```

- `out.set_http_head(head)` sets the status, headers and cookies of an HTTP response. API Gateway requires one. The head goes out with the first write, and may take up to 16 KB. `multi_value_headers` is for API Gateway.
- `out.set_content_type(value)` is for a response that is not HTTP. The default is `application/octet-stream`.
- Both must come before the first write.

If the handler fails before its first write, the caller gets an ordinary error, even if a head was set. If it fails later, part of the response has already gone, so the error follows it in the two trailers AWS documents. The client may see only a response that stops early. A long message is cut to keep the trailers within 3,500 bytes.

If Lambda drops the connection partway, `write` fails with `Runtime.StreamBroken`, the runtime logs it, and the next invocation is served as usual. A write has no time limit of its own: if Lambda stops reading without dropping the connection, the write waits.

The function must be invoked for streaming: a function URL in `RESPONSE_STREAM` mode, API Gateway with its transfer mode set to stream, or `InvokeWithResponseStream`.

What is shown:

- On macOS, against the check's stand-in for the runtime API: each write arrives when it is made, the chunks and trailers are well formed, the connection closes after each response, and a 20 MB response arrives whole.
- On Linux, through AWS's emulator: the body and the bytes of the HTTP head. With `AWS_LAMBDA_MAX_CONCURRENCY=1`, its Managed Instances mode, also the content type and the error from a late failure.

What is not:

- None of this has run on real AWS, and no real client has read the head or the trailers.
- The emulator collects a response before passing it on, so it can't show when each write arrives. The check does not cover write timing on Linux.
- Nothing was checked against AWS's 200 MB limit, or its bandwidth cap after the first 6 MB.
- The error type is never shortened, so a very long one can take the trailers past 3,500 bytes.

## Typed events

These types plug into `run_json`. They add no permissions, and a function that uses none of them is not a byte larger. Each example is a handler, called from `main` like this:

```blood
pub fn main() -> u8 {
    provide { lambda.Host } {
        lambda.run_json<lambda.sqs.Event, lambda.sqs.BatchResponse> { event, _ => .Ok(retry_failed(event)) }
    }
}
```

A field is required only when the event means nothing without it. Every other field is an `Option`, and `.None` covers both missing and null. Fields AWS adds later are ignored.

`lambda.Json` holds a value whose shape only the sender knows. It keeps the exact text, and `decode<T>()` reads it as your type. JSON nested more than 128 levels deep is refused as `InvalidEvent`, because that is the limit of Blood's decoder.

`lambda.Entries` holds named values, such as headers, parameters and attributes. `entries.lookup(name)` gives an `Option`, and an entry AWS sent as null counts as missing. `entries.map` is the whole map.

### Amazon SQS

`lambda.sqs.Event` in. To retry only some messages, answer with `lambda.sqs.BatchResponse` and turn on `ReportBatchItemFailures` for the queue's trigger. What SQS records about a message is in `attributes`, by name: `attributes.lookup("SentTimestamp")`. Its counts and times are text.

```blood
priv fn retry_failed(event: lambda.sqs.Event) -> lambda.sqs.BatchResponse {
    let response = lambda.sqs.BatchResponse {}
    for record in event.records {
        if record.body.is_empty() {
            response.batch_item_failures.push(lambda.sqs.BatchItemFailure { item_identifier: record.message_id.clone() })
        }
    }
    response
}
```

### Amazon SNS

`lambda.sns.Event` in. Nothing waits for the answer to an SNS, S3 or EventBridge event, so any type will do.

Two link fields are read under either spelling: `SigningCertURL` or `SigningCertUrl`, and `UnsubscribeURL` or `UnsubscribeUrl`. AWS's documentation and its own event libraries disagree on them.

```blood
priv fn notify(event: lambda.sns.Event) -> str needs { std.sys.Stdio } {
    for record in event.records {
        std.sys.Stdio.eprintln("${record.sns.subject ?? "no subject"}: ${record.sns.message}")
    }
    "done"
}
```

### Amazon S3

`lambda.s3.Event` in. Object keys arrive URL encoded, with `+` for a space. S3 describes four blocks without their fields (`replicationEventData`, `intelligentTieringEventData`, `lifecycleEventData` and `objectAnnotation`), so those are `lambda.Json`.

```blood
priv fn uploaded(event: lambda.s3.Event) -> str needs { std.sys.Stdio } {
    for record in event.records {
        let object = record.s3.object.clone()
        std.sys.Stdio.eprintln("${record.event_name} ${record.s3.bucket.name}/${object.key} ${object.size ?? 0} bytes")
    }
    "done"
}
```

### Amazon EventBridge

`lambda.eventbridge.Event` in. `detail` is a `lambda.Json`.

```blood
@derive(std.Json)
pub struct Order { pub id: str }

priv fn ordered(event: lambda.eventbridge.Event) -> str fails { lambda.Error } {
    let order = event.detail.decode<Order>()?
    "${event.source} sent ${order.id}"
}
```

### HTTP APIs and function URLs

`lambda.http.Request` in and `lambda.http.Response` out, for payload format 2.0. A function URL sends the same shape, but its `path_parameters`, `stage_variables` and `authentication` are always null and `iam` is its only authorizer. `time_epoch` is a number, as in AWS's samples. One AWS table shows it as text for function URLs, and an event like that is refused as `InvalidEvent`.

`Response.json(value)`, `Response.text(status, body)` and `Response.bytes(mime, body)` cover the common answers. Change a field for anything else. `request.header(name)` ignores case, and `request.body_bytes()` decodes a base64 body.

```blood
priv fn hello(request: lambda.http.Request) -> lambda.http.Response fails { lambda.Error } {
    if request.request_context.http.method != "POST" { return lambda.http.Response.text(405, "use POST") }
    let response = lambda.http.Response.json(request.body_bytes()?.len())
    response.status = 201
    response.cookies = ["seen=1; Max-Age=60"]
    response
}
```

### REST APIs

`lambda.rest.Request` in and `lambda.rest.Response` out, for payload format 1.0. It has the same helpers and constructors. Headers that repeat are in `multi_value_headers`, both ways.

```blood
priv fn whoami(request: lambda.rest.Request) -> lambda.rest.Response {
    let agent = request.header("user-agent") ?? "someone"
    let response = lambda.rest.Response.text(200, "hello, $agent")
    response.multi_value_headers.insert("set-cookie", ["a=1", "b=2"])
    response
}
```

### Not modeled

`examples/events/unmodeled.json` lists the fields you can't reach. All four are in a REST request's `requestContext`. AWS documents them as context variables, but not in the sample event, and does not say what type they arrive as. A wrong guess would refuse the whole event.

- `awsEndpointRequestId`: `request_id` and `extended_request_id` already identify the request.
- `isCanaryRequest`: only sent with a canary, as a boolean or as text.
- `wafResponseCode`: only set when the stage has a web ACL, and a blocked request never reaches the function.
- `webaclArn`: the same for every request to a stage.

### Permissions

The package asks for four capabilities and one C function:

- `.Net`: talk to the runtime API.
- `.Env`: read its address and the function's settings.
- `.Clock`: work out the time left.
- `.Stdio`: log runtime faults to stderr.
- `setenv`: put each trace id in `_X_AMZN_TRACE_ID`, where the X-Ray SDKs look. Blood's standard library can't set an environment variable, so this goes through the C library and your manifest needs `allow_ffi: true`.

## When a handler traps

An index out of range, an overflow or a failed `assert` is a trap, and a trap can't be caught. The process prints the reason and a backtrace to stderr and exits with status 101. The caller gets this from the emulator:

```json
{"errorType":"Runtime.ExitError","errorMessage":"RequestId: ... Error: Runtime exited with error: exit status 101"}
```

The next invocation gets a new process and works, but anything the old one held in memory is gone. Use `lambda.Error` for failures you expect.

## Build a Linux `bootstrap`

The linker on macOS can't make a Linux executable, so the build runs in a container. `scripts/linux.Dockerfile` has Blood and Clang on Amazon Linux 2023, which has the same glibc as `provided.al2023`.

```sh
docker build --platform linux/arm64 -t blood-lambda-builder-al2023:0.0.26 - < scripts/linux.Dockerfile
mkdir -p dist
docker run --rm --platform linux/arm64 -v "$PWD:/src:ro" -v "$PWD/dist:/out" \
    blood-lambda-builder-al2023:0.0.26 blood build hello.main -o /out/bootstrap
```

Run that from this repository to build `examples/hello`, or from your own project with your own `main`. Try it locally:

```sh
docker run --rm -p 9000:8080 -v "$PWD/dist/bootstrap:/var/runtime/bootstrap:ro" \
    public.ecr.aws/lambda/provided:al2023 hello
curl -XPOST http://localhost:9000/2015-03-31/functions/function/invocations -d '{"name":"Ada"}'
```

To deploy, zip `bootstrap` at the root of the archive and create an arm64 function on the `provided.al2023` runtime. That step is untested.

## Run the probes on AWS

`aws/deploy.sh` puts the probes in an AWS account, each with its triggers, so the package can be checked against the real thing. No result is recorded here yet.

```sh
scripts/build-probe.sh && scripts/build-rust-probe.sh
export AWS_REGION=us-east-1
aws sts get-caller-identity
aws/deploy.sh --plan
aws/deploy.sh
check/run.sh --deployment aws/out/deployment.json --unmodeled examples/events/unmodeled.json --section aws
aws/teardown.sh
```

It needs the current AWS CLI v2, signed in with rights to create roles and functions, plus `zip` and `python3`. Run `aws sts get-caller-identity` first: the scripts give the CLI no terminal, so a login that asks for something, such as an MFA code, must already be cached. `--plan` lists everything and changes nothing. Without it, the script shows the same list, the account and the region, and waits for you to type `yes`.

The check takes 10 to 20 minutes. It sends test traffic and changes one thing, the variable `BLP_COLD_START` on the two timing probes. It writes `aws/out/results.json`, which is private, and `aws/out/results.md`, which is safe to publish.

- **What it makes:** twelve functions and their log groups, one role, three SQS queues, an SNS topic, an S3 bucket, an EventBridge rule, three function URLs, an HTTP API and a REST API. Each name starts with `blp-` and a random run id.
- **The URLs are public.** Anyone who has the address of a function URL or an API can call it until you tear it down, and you pay for the calls. They could ask for large streamed answers or send large bodies that end up in the log.
- **The limit on that:** each of the five functions with a public address can run at most 5 copies at once. Holding that limit reserves 25 of the account's concurrent executions until teardown. An account with a low limit can't reserve any, and the deploy then prints a warning for each function and carries on.
- **Cost:** everything here is billed by use, not by the hour. A check and a teardown on the same day should cost cents at most. The two queue triggers keep polling, which costs a little until teardown.
- **Tear down:** `aws/teardown.sh` deletes what the deploy wrote down in `aws/out/deployment.json`, by exact name, and asks AWS for each one until it is gone. It works after a failed deploy and is safe to repeat. Keep that file until it says `All gone.` If the deploy stopped before AWS gave an API or a queue trigger its id, teardown says so instead and asks you to run it once more.
- **What may stay:** AWS adds two shared items to an account that lacks them, the free KMS key `aws/lambda` and the role `AWSServiceRoleForAPIGateway`. Teardown leaves them alone.

`--only` and `--skip` take target names, separated by commas, and `--skip` also takes triggers: `sqs`, `sns`, `s3`, `eventbridge`, `function-url`, `http-api`, `rest-api`. To rehearse against an emulator, use `aws/deploy.sh --endpoint-url URL`, where `--yes` skips the question. It then uses dummy keys, never your login, and teardown finds the address in the manifest. Without that flag, both scripts refuse to run while `AWS_ENDPOINT_URL` is set.

### The Rust probe

`compare/rust-probe` is the same probe on the [`lambda_runtime`](https://crates.io/crates/lambda_runtime) crate, for comparison. It is built with Cargo's default release profile plus `strip = true`, and nothing else is tuned. The crate reports every error to Lambda as `unhandled`, so the probe sends its own errors to put the real type there. Successful answers go through the crate's own code.

With `PROBE_RAW=1` it logs each event as it arrived, which is how real events are captured.

## Work on it

```sh
blood check && blood lint && blood test
scripts/build-probe.sh
```

`build-probe.sh` needs macOS on arm64, Blood 0.0.26 and Docker. It writes `probe`, `events-probe` and `stream-probe` to `dist/macos-arm64`, and `bootstrap`, `events-bootstrap` and `stream-bootstrap` to `dist/linux-arm64`.

`build-rust-probe.sh` needs Rust and Docker. It writes `rust-probe` and `rust-bootstrap` to the same two folders.

`check/` holds the acceptance check for all of those binaries. It drives the macOS ones through a stand-in runtime API and the Linux ones through the emulator. See [check/README.md](check/README.md).

```sh
check/run.sh --probe dist/macos-arm64/probe --bootstrap dist/linux-arm64/bootstrap \
    --events-probe dist/macos-arm64/events-probe --events-bootstrap dist/linux-arm64/events-bootstrap \
    --stream-probe dist/macos-arm64/stream-probe --stream-bootstrap dist/linux-arm64/stream-bootstrap \
    --unmodeled examples/events/unmodeled.json
```

## License

MIT. See [LICENSE](LICENSE).
