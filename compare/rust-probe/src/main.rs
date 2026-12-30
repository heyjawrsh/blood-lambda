//! The probe from `examples/probe`, written on the `lambda_runtime` crate, so the two can be compared.
//! Set `PROBE_INIT_FAIL=1` to see a startup failure. Set `PROBE_RAW=1` to log each payload instead.

use std::{
    collections::HashMap,
    env,
    future::Future,
    io::Write,
    pin::Pin,
    process::ExitCode,
    task::{Context as Task, Poll},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use http::{HeaderValue, Request};
use lambda_runtime::{
    service_fn, tower::layer::layer_fn, Context, Diagnostic, Error, LambdaEvent, LambdaInvocation, Runtime, Service,
};
use lambda_runtime_api_client::{body::Body, PooledClient};
use serde_json::{json, value::RawValue};

/// Over the 5,000,000 a caller may ask for, and under Lambda's 6 MB limit.
const MAX_BYTES: u64 = 6_000_000;
/// The longest a Lambda function may run.
const MAX_SLEEP_MS: u64 = 900_000;

#[tokio::main]
async fn main() -> ExitCode {
    if is_on("PROBE_INIT_FAIL") {
        let error = invocation_error("InitFailed", "PROBE_INIT_FAIL is set");
        if let Err(e) = report("init/error", None, &error).await {
            eprintln!("rust-probe: {e}");
        }
        return ExitCode::FAILURE;
    }
    // The crate panics without these, and Lambda always sets them. The probe has an answer for both cases.
    for (name, value) in [("NAME", ""), ("MEMORY_SIZE", "0"), ("VERSION", "")] {
        let name = format!("AWS_LAMBDA_FUNCTION_{name}");
        if env::var_os(&name).is_none() {
            env::set_var(name, value);
        }
    }
    // The answer is worked out in the layer. This handler passes it on, so that a success goes out through
    // the crate's own code.
    let respond = service_fn(|event: LambdaEvent<Box<RawValue>>| async { Ok::<_, Error>(event.payload) });
    let probe = layer_fn(|inner| Probe { inner, raw: is_on("PROBE_RAW"), count: 0 });
    if let Err(e) = Runtime::new(respond).layer(probe).run().await {
        eprintln!("rust-probe: {e}");
    }
    ExitCode::FAILURE
}

/// Answers each invocation. It sits outside the crate's handler because the crate reports every error with
/// the header `Lambda-Runtime-Function-Error-Type: unhandled`, and the probe has to send the error's type.
struct Probe<S> {
    inner: S,
    raw: bool,
    count: u64,
}

impl<S> Service<LambdaInvocation> for Probe<S>
where
    S: Service<LambdaInvocation, Response = (), Error = Error> + Clone + Send + 'static,
    S::Future: Send,
{
    type Response = ();
    type Error = Error;
    type Future = Pin<Box<dyn Future<Output = Result<(), Error>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Task<'_>) -> Poll<Result<(), Error>> {
        self.inner.poll_ready(cx)
    }

    fn call(&mut self, mut invocation: LambdaInvocation) -> Self::Future {
        self.count += 1;
        let (mut inner, raw, count) = (self.inner.clone(), self.raw, self.count);
        Box::pin(async move {
            let answer = if raw {
                log_event(&invocation.body)
            } else {
                answer(&invocation.body, &invocation.context, count).await
            };
            match answer {
                Ok(json) => {
                    invocation.body = json.into();
                    inner.call(invocation).await
                }
                Err(error) => {
                    let path = format!("invocation/{}/error", invocation.context.request_id);
                    report(&path, invocation.parts.headers.get("lambda-runtime-invocation-id"), &error).await
                }
            }
        })
    }
}

async fn answer(payload: &[u8], context: &Context, count: u64) -> Result<String, Diagnostic> {
    let event: HashMap<String, &RawValue> = serde_json::from_slice(payload).map_err(|e| invalid(&e.to_string()))?;
    let op = text(&event, "op")?;
    Ok(match op.as_str() {
        "echo" => format!("{{\"value\":{}}}", event.get("value").ok_or_else(|| invalid("echo needs a value"))?.get()),
        "context" => {
            let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64;
            json!({
                "request_id": context.request_id,
                "function_arn": context.invoked_function_arn,
                "deadline_ms": context.deadline,
                "remaining_ms": context.deadline.saturating_sub(now),
                "trace_id": context.xray_trace_id.as_deref().unwrap_or(""),
                "function_name": context.env_config.function_name,
                "memory_mb": context.env_config.memory,
            })
            .to_string()
        }
        "count" => json!({ "count": count }).to_string(),
        "sleep" => {
            let ms = whole(&event, "ms", MAX_SLEEP_MS)?;
            tokio::time::sleep(Duration::from_millis(ms)).await;
            json!({ "slept": ms }).to_string()
        }
        "size" => format!("{{\"data\":\"{}\"}}", "a".repeat(whole(&event, "bytes", MAX_BYTES)? as usize)),
        "fail" => return Err(invocation_error(&text(&event, "type")?, &text(&event, "message")?)),
        _ => return Err(invocation_error("UnknownOp", &format!("unknown op: {op}"))),
    })
}

/// Logs the payload as it arrived, on one line. The answer is fixed because some callers are public URLs, and
/// the event holds the account id. JSON strings can't hold a bare line break, so only spacing is removed.
fn log_event(payload: &[u8]) -> Result<String, Diagnostic> {
    let mut line = b"RAW_EVENT ".to_vec();
    line.extend(payload.iter().filter(|c| !matches!(c, b'\n' | b'\r')));
    line.push(b'\n');
    std::io::stdout().write_all(&line).map_err(|e| invocation_error("LogFailed", &e.to_string()))?;
    Ok(r#"{"statusCode":200,"body":"ok"}"#.to_owned())
}

/// Sends an error to the runtime API with its type in the header, when a header can carry it.
async fn report(path: &str, invocation_id: Option<&HeaderValue>, error: &Diagnostic) -> Result<(), Error> {
    let kind = HeaderValue::from_str(&error.error_type).unwrap_or(HeaderValue::from_static("unhandled"));
    let mut request = Request::post(format!("/2018-06-01/runtime/{path}"))
        .header("content-type", "application/json")
        .header("lambda-runtime-function-error-type", kind);
    if let Some(id) = invocation_id {
        request = request.header("lambda-runtime-invocation-id", id);
    }
    PooledClient::builder().build().call(request.body(Body::from(serde_json::to_vec(error)?))?).await?;
    Ok(())
}

fn whole(event: &HashMap<String, &RawValue>, key: &str, most: u64) -> Result<u64, Diagnostic> {
    let number = event.get(key).and_then(|v| serde_json::from_str::<u64>(v.get()).ok());
    number.filter(|n| *n <= most).ok_or_else(|| invalid(&format!("{key} is not a whole number up to {most}")))
}

fn text(event: &HashMap<String, &RawValue>, key: &str) -> Result<String, Diagnostic> {
    event
        .get(key)
        .and_then(|v| serde_json::from_str(v.get()).ok())
        .ok_or_else(|| invalid(&format!("{key} is not a string")))
}

fn invalid(message: &str) -> Diagnostic {
    invocation_error("InvalidEvent", message)
}

fn invocation_error(kind: &str, message: &str) -> Diagnostic {
    Diagnostic { error_type: kind.to_owned(), error_message: message.to_owned() }
}

fn is_on(name: &str) -> bool {
    env::var(name).is_ok_and(|value| value == "1")
}
