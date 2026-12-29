# blood-lambda

An AWS Lambda custom runtime for functions written in [Blood](https://github.com/anomalyco/blood). You write a handler, build one Linux executable named `bootstrap`, and run it on `provided.al2023`.

## Status

Pre-alpha, like Blood itself. It is built against Blood 0.0.26 and will break when Blood changes.

- **Proven:** the probe in `examples/probe` runs as a Linux arm64 `bootstrap` in `public.ecr.aws/lambda/provided:al2023`, under the emulator in that image. Success, handler errors, bad payloads, 5 MB responses and startup failure all behave as AWS documents.
- **Proven:** the typed events in `examples/events` decode the sample event from AWS's documentation for each source, in that same image and emulator, and keep every value in it.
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
| `lambda.fail_init(error)` | Reports that startup failed. Return its value from `main` instead of calling `run`. |
| `lambda.Context` | `request_id`, `function_arn`, `deadline_ms`, `trace_id` and `remaining_ms()`. |
| `lambda.Function.from_env()` | `name`, `memory_mb`, `version`, `log_group` and `log_stream`. |
| `lambda.Error { kind, message }` | What the caller sees as `errorType` and `errorMessage`. |
| `lambda.Host` | The services `run` needs. Add your own beside it: `provide { lambda.Host, std.sys.SystemFs } { .. }`. |

`try f()` turns a function that fails with `lambda.Error` into the `Result` a handler returns. Handlers can use local variables from `main`, so open clients and read settings there once.

`run` returns only when the runtime API itself fails. It logs why to stderr and returns 1, and Lambda starts a new process.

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

## Work on it

```sh
blood check && blood lint && blood test
scripts/build-probe.sh
```

`build-probe.sh` needs macOS on arm64, Blood 0.0.26 and Docker. It writes `probe` and `events-probe` to `dist/macos-arm64`, and `bootstrap` and `events-bootstrap` to `dist/linux-arm64`.

`check/` holds the acceptance check for those two binaries. It drives the probe through a stand-in runtime API and through the emulator. See [check/README.md](check/README.md).

```sh
check/run.sh --probe dist/macos-arm64/probe --bootstrap dist/linux-arm64/bootstrap \
    --events-probe dist/macos-arm64/events-probe --events-bootstrap dist/linux-arm64/events-bootstrap \
    --unmodeled examples/events/unmodeled.json
```

## License

MIT. See [LICENSE](LICENSE).
