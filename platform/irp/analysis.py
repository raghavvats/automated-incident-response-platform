"""Telemetry analysis helpers shared by the investigation tools."""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from irp.ranking.types import BehaviorObservation, ExceptionSignature, StackFrame
from irp.telemetry.clients import PrometheusClient

FRAME_RE = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')
# Go: "pkg.(*T).method(args)" on one line, "\t/abs/path/file.go:123 +0x1f" on the next
GO_FRAME_RE = re.compile(r"^(\S[^\n]*)\n\t(\S+\.go):(\d+)", re.MULTILINE)
GO_ARGS_RE = re.compile(r"\([^()]*\)$")
GO_CLOSURE_RE = re.compile(r"func\d+|\d+|gowrap\d+|deferwrap\d+")
NORMALIZE_RE = re.compile(
    r"\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\d+(?:\.\d+)?|[0-9a-f]{8,})\b"
)

# `or vector(0)`: before any 5xx has been recorded the error series does not exist at all.
ERR_RATIO = (
    '(sum(increase(http_requests_total{{service="{svc}",status=~"5.."}}[{w}])) or vector(0)) '
    '/ sum(increase(http_requests_total{{service="{svc}"}}[{w}]))'
)
P95 = (
    'histogram_quantile(0.95, sum by (le) '
    '(increase(http_request_duration_seconds_bucket{{service="{svc}"}}[{w}])))'
)
REQS = 'sum(increase(http_requests_total{{service="{svc}"}}[{w}]))'
ERRS = 'sum(increase(http_requests_total{{service="{svc}",status=~"5.."}}[{w}]))'


def utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def _quantile(vals: list[float], q: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, int(q * len(s)))]


def detect_onset(
    prom: PrometheusClient, service: str, mode: str, alert_start: datetime, lookback_s: int = 600,
    until: datetime | None = None,
) -> dict:
    """Find when the anomaly began for a service by scanning back from the alert start.

    `until` caps the telemetry window so no sample after the investigation clock is read.
    Returns {"onset": datetime|None, "baseline": float|None, "threshold": float|None, "series": [...]}.
    """
    expr = (ERR_RATIO if mode == "error" else P95).format(svc=service, w="15s")
    start = alert_start - timedelta(seconds=lookback_s)
    end = alert_start + timedelta(seconds=30)
    if until is not None:
        end = min(end, until)
    rows = prom.query_range(expr, start, end, step=5)
    if not rows or not rows[0][1]:
        return {"onset": None, "baseline": None, "threshold": None, "series": []}
    pts = rows[0][1]
    base_cutoff = (alert_start - timedelta(seconds=180)).timestamp()
    base_vals = [v for t, v in pts if t <= base_cutoff] or [v for t, v in pts[: max(1, len(pts) // 3)]]
    # A low quantile rather than the median: the lookback may contain an earlier incident.
    baseline = _quantile(base_vals, 0.2) if base_vals else 0.0
    at = alert_start.timestamp()
    alert_vals = [v for t, v in pts if at - 20 <= t <= at + 30] or [v for _, v in pts[-6:]]
    level = statistics.median(alert_vals)
    floor = max(0.05, baseline + 0.02) if mode == "error" else max(0.25, baseline * 1.5)
    # Halfway between normal and the alerting level marks the transition.
    threshold = max(floor, baseline + 0.5 * (level - baseline))
    # Find the latest exceeding point, then walk backwards through the contiguous anomalous
    # run (tolerating a single non-exceeding sample) to its first point.
    i = len(pts) - 1
    while i >= 0 and pts[i][1] <= threshold:
        i -= 1
    onset_idx = i if i >= 0 else None
    gaps = 0
    j = i - 1
    while onset_idx is not None and j >= 0:
        if pts[j][1] > threshold:
            onset_idx, gaps = j, 0
        else:
            gaps += 1
            if gaps > 1:
                break
        j -= 1
    # increase() over a 15s window first crosses the threshold shortly after the change
    onset = utc(pts[onset_idx][0] - 5) if onset_idx is not None else None
    return {
        "onset": onset,
        "baseline": baseline,
        "threshold": threshold,
        "series": [(round(t), round(v, 4)) for t, v in pts],
    }


def behavior_around(
    prom: PrometheusClient,
    service: str,
    deployed_at: datetime,
    post_end: datetime,
    pre_window_s: int,
) -> BehaviorObservation | None:
    post_s = max(5, int((post_end - deployed_at).total_seconds()))
    pre = f"{pre_window_s}s"
    post = f"{post_s}s"
    n0 = prom.scalar(REQS.format(svc=service, w=pre), deployed_at)
    e0 = prom.scalar(ERRS.format(svc=service, w=pre), deployed_at) or 0.0
    n1 = prom.scalar(REQS.format(svc=service, w=post), post_end)
    e1 = prom.scalar(ERRS.format(svc=service, w=post), post_end) or 0.0
    if n0 is None or n1 is None:
        return None
    p0 = prom.scalar(P95.format(svc=service, w=pre), deployed_at)
    p1 = prom.scalar(P95.format(svc=service, w=post), post_end)
    return BehaviorObservation(
        service=service,
        window_before_s=pre_window_s,
        window_after_s=post_s,
        requests_before=round(n0, 2),
        requests_after=round(n1, 2),
        errors_before=round(e0, 2),
        errors_after=round(e1, 2),
        p95_before_s=p0,
        p95_after_s=p1,
    )


def _map_path(path: str, container_prefix: str, repo_prefix: str) -> str:
    if container_prefix and path.startswith(container_prefix) and "site-packages" not in path:
        return repo_prefix + path[len(container_prefix):]
    return path


def go_function_name(qualified: str) -> str:
    """'github.com/x/svc/orders.(*Saga).run.func1' -> 'run' (the enclosing declared function)."""
    parts = qualified.rsplit("/", 1)[-1].split(".")
    while len(parts) > 1 and GO_CLOSURE_RE.fullmatch(parts[-1]):
        parts.pop()
    return parts[-1]


def is_go_trace(stacktrace: str) -> bool:
    return bool(GO_FRAME_RE.search(stacktrace or ""))


def parse_frames(stacktrace: str, container_prefix: str, repo_prefix: str) -> list[StackFrame]:
    """Parse Python or Go stack traces into frames ordered outermost call first."""
    stacktrace = stacktrace or ""
    if not is_go_trace(stacktrace):
        return [
            StackFrame(file=_map_path(path, container_prefix, repo_prefix), line=int(line), function=func)
            for path, line, func in FRAME_RE.findall(stacktrace)
        ]
    innermost_first = []
    for func_line, path, line in GO_FRAME_RE.findall(stacktrace):
        func_line = func_line.strip()
        if func_line.startswith("created by "):
            qualified = func_line[len("created by "):].split(" in goroutine")[0]
        else:
            qualified = GO_ARGS_RE.sub("", func_line)
        innermost_first.append((qualified, path, int(line)))
    # In a recovered panic the frames above panic() are the recovery machinery.
    panic_at = next((i for i, (q, _, _) in enumerate(innermost_first) if q == "panic"), None)
    if panic_at is not None:
        innermost_first = innermost_first[panic_at + 1:]
    return [
        StackFrame(file=_map_path(path, container_prefix, repo_prefix), line=line,
                   function=go_function_name(qualified))
        for qualified, path, line in reversed(innermost_first)
    ]


def exception_message(stacktrace: str, exc_type: str) -> str:
    lines = (stacktrace or "").strip().splitlines()
    if not lines:
        return exc_type
    if lines[0].startswith(("error: ", "panic: ")):  # Go: message leads the trace
        return lines[0].split(": ", 1)[1]
    last = lines[-1]  # Python: "ExcType: message" ends the traceback
    return last.split(": ", 1)[1] if ": " in last else last


def stacktrace_excerpt(stacktrace: str) -> str:
    lines = (stacktrace or "").strip().splitlines()
    return "\n".join(lines[:14] if is_go_trace(stacktrace) else lines[-8:])


def normalize_message(msg: str) -> str:
    return NORMALIZE_RE.sub("N", msg)[:300]


def group_exceptions(
    entries: list[dict], container_prefix: str, repo_prefix: str
) -> list[tuple[ExceptionSignature, dict]]:
    """Group error log entries with tracebacks into exception signatures."""
    groups: dict[tuple, dict] = {}
    for e in entries:
        exc = e.get("exception")
        if not exc:
            continue
        stack = e.get("stacktrace") or ""
        message = exception_message(stack, exc)
        key = (e.get("service"), exc, normalize_message(message))
        g = groups.setdefault(
            key,
            {"count": 0, "message": message, "stack": stack, "request_ids": [], "trace_ids": [],
             "first_ts": e["_ts_ns"], "last_ts": e["_ts_ns"], "endpoints": set()},
        )
        g["count"] += 1
        g["first_ts"] = min(g["first_ts"], e["_ts_ns"])
        if e["_ts_ns"] >= g["last_ts"]:
            # keep the newest traceback so line numbers match the currently running code
            g["last_ts"], g["stack"] = e["_ts_ns"], stack
        if e.get("endpoint"):
            g["endpoints"].add(e["endpoint"])
        if len(g["request_ids"]) < 5 and e.get("request_id"):
            g["request_ids"].append(e["request_id"])
        if len(g["trace_ids"]) < 5 and e.get("trace_id"):
            g["trace_ids"].append(e["trace_id"])
    out = []
    for (svc, exc, _), g in sorted(groups.items(), key=lambda kv: -kv[1]["count"]):
        sig = ExceptionSignature(
            service=svc or "unknown",
            exc_type=exc,
            message=g["message"],
            frames=parse_frames(g["stack"], container_prefix, repo_prefix),
            count=g["count"],
            first_seen=utc(g["first_ts"] / 1e9),
            last_seen=utc(g["last_ts"] / 1e9),
        )
        meta = {
            "first_seen": utc(g["first_ts"] / 1e9).isoformat(),
            "last_seen": utc(g["last_ts"] / 1e9).isoformat(),
            "request_ids": g["request_ids"],
            "trace_ids": g["trace_ids"],
            "endpoints": sorted(g["endpoints"]),
            "stacktrace_excerpt": stacktrace_excerpt(g["stack"]),
        }
        out.append((sig, meta))
    return out


def _tag(span: dict, key: str):
    for t in span.get("tags", []):
        if t["key"] == key:
            return t["value"]
    return None


def summarize_traces(traces: list[dict]) -> dict:
    """Aggregate Jaeger traces into per-operation latency/error statistics."""
    ops: dict[tuple[str, str], dict] = defaultdict(lambda: {"durations": [], "errors": 0, "kinds": set()})
    slow_examples = []
    for tr in traces:
        procs = {pid: p["serviceName"] for pid, p in tr.get("processes", {}).items()}
        root = min(tr["spans"], key=lambda s: s["startTime"]) if tr.get("spans") else None
        for sp in tr.get("spans", []):
            svc = procs.get(sp.get("processID"), "?")
            key = (svc, sp["operationName"])
            ops[key]["durations"].append(sp["duration"] / 1000.0)
            kind = _tag(sp, "span.kind")
            if kind:
                ops[key]["kinds"].add(kind)
            # db.system.name replaced db.system in OpenTelemetry semantic conventions 1.26+
            if _tag(sp, "db.system.name") is not None or _tag(sp, "db.system") is not None:
                ops[key]["db"] = True
            if _tag(sp, "error") in (True, "true") or _tag(sp, "otel.status_code") == "ERROR":
                ops[key]["errors"] += 1
        if root:
            slow_examples.append(
                {
                    "trace_id": tr["traceID"],
                    "root": f"{procs.get(root.get('processID'), '?')} {root['operationName']}",
                    "duration_ms": round(root["duration"] / 1000.0, 1),
                }
            )
    stats = []
    for (svc, op), d in ops.items():
        durs = sorted(d["durations"])
        stats.append(
            {
                "service": svc,
                "operation": op,
                "count": len(durs),
                "errors": d["errors"],
                "p50_ms": round(durs[len(durs) // 2], 1),
                "p95_ms": round(durs[min(len(durs) - 1, int(len(durs) * 0.95))], 1),
                "kinds": sorted(d["kinds"]),
                "db": d.get("db", False),
            }
        )
    stats.sort(key=lambda s: (-s["errors"], -s["p95_ms"]))
    slow_examples.sort(key=lambda s: -s["duration_ms"])
    return {"trace_count": len(traces), "operations": stats[:25], "slowest": slow_examples[:5]}
