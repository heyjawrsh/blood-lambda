# blood-lambda

An AWS Lambda custom runtime for functions written in [Blood](https://github.com/anomalyco/blood). You write a handler, build one Linux executable named `bootstrap`, and run it on `provided.al2023`.

## Status

Pre-alpha, like Blood itself. It is built against Blood 0.0.26 and will break when Blood changes.

- **Proven:** the probe in `examples/probe` runs as a Linux arm64 `bootstrap` in `public.ecr.aws/lambda/provided:al2023`, under the emulator in that image. Success, handler errors, bad payloads, 5 MB responses and startup failure all behave as AWS documents.
- **Not proven:** it has never run on real AWS. It has not been built for x86-64, load tested, or used with SnapStart, extensions or Managed Instances.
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

`build-probe.sh` needs macOS on arm64, Blood 0.0.26 and Docker. It writes `dist/macos-arm64/probe` and `dist/linux-arm64/bootstrap`.

`check/` holds the acceptance check for those two binaries. It drives the probe through a stand-in runtime API and through the emulator. See [check/README.md](check/README.md).

```sh
check/run.sh --probe dist/macos-arm64/probe --bootstrap dist/linux-arm64/bootstrap
```

## License

MIT. See [LICENSE](LICENSE).
