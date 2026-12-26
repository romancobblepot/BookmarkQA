"""Observability that keeps every word of text in our own account (crawler_architecture.md 11.115).

One JSON line per request, written to standard output, which the ECS `awslogs` driver sends to CloudWatch Logs (search it with Logs Insights).
The same line is also CloudWatch's "embedded metric format": CloudWatch reads the `_aws` part and makes metrics from the numbers, so
there is nothing to call and nothing to grant (no IAM permission, no extra request).

What a line may hold: the request id (also sent back in the `X-Request-Id` header, so a report from a user finds its line), the tenant id (already
a hash of the user's Cognito id), the status, times per stage in milliseconds, token counts, the cache result, error type names, and for each
chunk returned: a short hash of its page address, its chunk number, its scores and its ranks. **Never** a question, an answer, a chunk's text, a
title or a URL. As a last guard `_safe` drops any string longer than MAX_TEXT characters, so a slip cannot carry page text into a log.

Traces (level 3): the same hooks also make OpenTelemetry spans, one root span per request and one child per stage, with the same text-free
attributes. The code uses only the small OpenTelemetry API: with no OpenTelemetry installed, or installed but not configured, it does nothing.
In the query service image the AWS distro (`opentelemetry-instrument`, started by the container) configures the exporter from environment
variables, so tracing is switched on in the task definition, not here. Content capture stays off: no span ever gets a question, an answer or a
chunk (the attributes below are all there is), and exceptions are not recorded on spans (their messages can echo text), only their type.

Logging must never fail a request: every public function swallows its own errors.
"""

import contextvars
import hashlib
import json
import time
import uuid
from contextlib import contextmanager, nullcontext

try:
    from opentelemetry import context as _context
    from opentelemetry import trace as _trace
except ImportError:  # the workers and the ingestion API image do not carry OpenTelemetry
    _context = _trace = None

NAMESPACE_API = "Bookmark/Api"  # the query service and the ingestion API; the dimension `Service` tells them apart
NAMESPACE_WORKERS = "Bookmark/Workers"
MAX_TEXT = 64
UNITS = {"LatencyMs": "Milliseconds", "FirstTokenMs": "Milliseconds", "EmbedMs": "Milliseconds", "SearchMs": "Milliseconds", "RerankMs": "Milliseconds",
         "GenerateMs": "Milliseconds", "JobMs": "Milliseconds"}  # every other metric is a count
STAGE_METRICS = {"embed": "EmbedMs", "search": "SearchMs", "rerank": "RerankMs", "generate": "GenerateMs"}
JOB_METRICS = {"done": "JobsDone", "failed": "JobsFailed", "retry": "JobsRetried", "too slow": "JobsTooSlow", "bad message": "JobsBad",
               "provider paused": "ProviderPaused", "queue error": "QueueErrors", "tenant deleted": "TenantDeletes"}

_current: contextvars.ContextVar = contextvars.ContextVar("trace", default=None)  # one request per thread: each thread starts empty


def sink(line: str) -> None:
    print(line, flush=True)  # tests replace this


def _tracer():
    """The tracer, or None when OpenTelemetry is not installed. Tests replace this."""
    return _trace.get_tracer("indexer.telemetry") if _trace is not None else None


def page_id(url: str) -> str:
    """A page named without its address: the same page always gives the same short id, and the id cannot be read back to a URL."""
    return hashlib.sha1(url.encode()).hexdigest()[:10]


def _safe(value, depth: int = 0):
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, str):
        return value if len(value) <= MAX_TEXT else f"<{len(value)} characters dropped>"
    if depth < 4 and isinstance(value, (list, tuple)):
        return [_safe(item, depth + 1) for item in value[:50]]
    if depth < 4 and isinstance(value, dict):
        return {str(key)[:MAX_TEXT]: _safe(item, depth + 1) for key, item in list(value.items())[:50]}
    return f"<{type(value).__name__}>"


class Trace:
    def __init__(self, service: str, **fields) -> None:
        self.service, self.request_id = service, uuid.uuid4().hex[:16]
        self.started = time.monotonic()
        self.stages: dict[str, float] = {}
        self.fields: dict = dict(fields)
        self.span = self.token = None  # the request's root span, when tracing is on

    def note(self, **fields) -> None:
        self.fields.update(fields)


def start(service: str, **fields) -> Trace:
    trace = Trace(service, **fields)
    _current.set(trace)
    try:
        tracer = _tracer()
        if tracer is not None:
            trace.span = tracer.start_span(f"{service} request", kind=_trace.SpanKind.SERVER)
            trace.token = _context.attach(_trace.set_span_in_context(trace.span))
    except Exception:
        trace.span = trace.token = None
    return trace


def current() -> Trace | None:
    return _current.get()


def note(**fields) -> None:
    trace = _current.get()
    if trace is not None:
        trace.note(**fields)


@contextmanager
def stage(name: str):
    """Time a stage of the current request (a stage run twice adds up); nothing happens when no request is being traced (the evals)."""
    trace = _current.get()
    began = time.monotonic()
    span_scope = nullcontext()
    try:
        tracer = _tracer() if trace is not None and trace.span is not None else None
        if tracer is not None:  # the exception is neither recorded nor described on the span: its message could echo text
            span_scope = tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False)
    except Exception:
        span_scope = nullcontext()
    try:
        with span_scope:
            yield
    finally:
        if trace is not None:
            trace.stages[name] = trace.stages.get(name, 0.0) + (time.monotonic() - began) * 1000


def _line(namespace: str, service: str, event: str, metrics: dict, fields: dict) -> str:
    record = {"event": event, "service": service, **_safe(fields), **metrics, "Service": service,
              "_aws": {"Timestamp": int(time.time() * 1000),
                       "CloudWatchMetrics": [{"Namespace": namespace, "Dimensions": [["Service"]],
                                              "Metrics": [{"Name": name, "Unit": UNITS.get(name, "Count")} for name in metrics]}]}}
    return json.dumps(record)


def finish(trace: Trace) -> None:
    """Write the request's line. Latency and stage times are metrics for answered requests only, so fast refusals do not pull the
    percentiles down; `Errors` (5xx) and `Rejected` (4xx) are counted for every request."""
    try:
        status = int(trace.fields.get("status") or 0)
        total = (time.monotonic() - trace.started) * 1000
        metrics: dict = {"Errors": int(status >= 500), "Rejected": int(400 <= status < 500)}
        if trace.fields.get("limited"):  # refused because the account used its budget (11.211): told apart from the 4xx of probing
            metrics["Limited"] = 1
        if trace.fields.get("limits_error"):  # the budget could not be checked and the request went through anyway: the table or its permission is broken
            metrics["LimitsError"] = 1
        if 200 <= status < 300:
            metrics["LatencyMs"] = round(total)
            for name, metric in STAGE_METRICS.items():
                if name in trace.stages:
                    metrics[metric] = round(trace.stages[name])
            if trace.fields.get("cache") in ("hit", "miss"):
                metrics["CacheHit"] = int(trace.fields["cache"] == "hit")
            if "abstained" in trace.fields:  # the share of answers that say the pages hold nothing, and of answers from a weak match
                metrics["Abstained"] = int(bool(trace.fields["abstained"]))
            if "confidence" in trace.fields:
                metrics["LowConfidence"] = int(trace.fields["confidence"] == "low")
            if "searched" in trace.fields:  # the chat (11.146): how many turns searched, how many were forced to, how often the router failed
                metrics["SearchedTurns"] = int(bool(trace.fields["searched"]))
                metrics["NoSearchTurns"] = int(not trace.fields["searched"])
                if "forced" in trace.fields:
                    metrics["ForcedSearch"] = int(bool(trace.fields["forced"]))
                if trace.fields.get("decided_by") in ("model", "fallback"):
                    metrics["RouterFallbacks"] = int(trace.fields["decided_by"] == "fallback")
                if "first_token_ms" in trace.fields:
                    metrics["FirstTokenMs"] = int(trace.fields["first_token_ms"])
            if trace.fields.get("replayed"):  # a resent message answered from what was stored (11.149)
                metrics["ReplayedTurns"] = 1
            if "prompt_tokens" in trace.fields:
                metrics["PromptTokens"] = int(trace.fields["prompt_tokens"])
                metrics["CompletionTokens"] = int(trace.fields.get("completion_tokens", 0))
        fields = {"request_id": trace.request_id, "total_ms": round(total), "stages_ms": {k: round(v) for k, v in trace.stages.items()}, **trace.fields}
        sink(_line(NAMESPACE_API, trace.service, "request", metrics, fields))
    except Exception:  # logging must never fail a request
        pass
    finally:
        _end_span(trace)
        _current.set(None)


def _end_span(trace: Trace) -> None:
    """Give the root span the request's text-free fields and end it. Lists and dictionaries become short JSON strings (`_safe` has cut long text)."""
    if trace.span is None:
        return
    try:
        for key, value in _safe(trace.fields).items():
            if value is not None:
                trace.span.set_attribute(key, value if isinstance(value, (bool, int, float, str)) else json.dumps(value))
        for name, ms in trace.stages.items():
            trace.span.set_attribute(f"stage.{name}_ms", round(ms))
        trace.span.set_attribute("request_id", trace.request_id)
        if "prompt_tokens" in trace.fields:  # the names OpenTelemetry's generative AI conventions use
            trace.span.set_attribute("gen_ai.usage.input_tokens", int(trace.fields["prompt_tokens"]))
            trace.span.set_attribute("gen_ai.usage.output_tokens", int(trace.fields.get("completion_tokens", 0)))
        if int(trace.fields.get("status") or 0) >= 500:
            trace.span.set_status(_trace.Status(_trace.StatusCode.ERROR))  # no description: it could hold text
        trace.span.end()
        if trace.token is not None:
            _context.detach(trace.token)
    except Exception:
        pass


def job(service: str, outcome: str, ms: float | None = None, **fields) -> None:
    """One metric line for a worker's job: `outcome` is a key of JOB_METRICS; `ms` is the time the job took (for finished jobs)."""
    try:
        metrics: dict = {JOB_METRICS[outcome]: 1}
        if ms is not None and outcome == "done":
            metrics["JobMs"] = round(ms)
        sink(_line(NAMESPACE_WORKERS, service, "job metric", metrics, {"outcome": outcome, **fields}))
    except Exception:
        pass
