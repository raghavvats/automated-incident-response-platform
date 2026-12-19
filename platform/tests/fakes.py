"""In-memory stand-ins for Prometheus, Loki and Jaeger used by unit and end-to-end tests."""

from __future__ import annotations

import re
from datetime import datetime

SVC_RE = re.compile(r'service="([^"]+)"')
WIN_RE = re.compile(r"\[(\d+)([smh])\]")
UNIT = {"s": 1, "m": 60, "h": 3600}


class FakeProm:
    """Each service has a baseline and, optionally, a degraded regime starting at `fault_at`."""

    def __init__(self, rps: float = 8.0):
        self.rps = rps
        self.services: dict[str, dict] = {}

    def set(self, service: str, base_err=0.0, base_p95=0.05, fault_at: datetime | None = None,
            fault_err=0.0, fault_p95=None):
        self.services[service] = {"base_err": base_err, "base_p95": base_p95, "fault_at": fault_at,
                                  "fault_err": fault_err, "fault_p95": fault_p95 or base_p95}

    def _state(self, svc: str, t: float) -> tuple[float, float]:
        s = self.services.get(svc)
        if s is None:
            return 0.0, 0.05
        if s["fault_at"] is not None and t >= s["fault_at"].timestamp():
            return s["fault_err"], s["fault_p95"]
        return s["base_err"], s["base_p95"]

    def _avg_err(self, svc: str, end: float, w: float) -> float:
        n = max(1, int(w))
        return sum(self._state(svc, end - w + i * w / n)[0] for i in range(n)) / n

    def _eval(self, expr: str, at: float) -> float | None:
        m = SVC_RE.search(expr)
        if not m or m.group(1) not in self.services:
            return None
        svc = m.group(1)
        wm = WIN_RE.search(expr)
        w = int(wm.group(1)) * UNIT[wm.group(2)] if wm else 60
        if "histogram_quantile" in expr:
            return self._state(svc, at)[1]
        err = self._avg_err(svc, at, w)
        if expr.count("increase(") == 2 and ") / " in expr:
            return err
        total = self.rps * w
        val = total * err if '5..' in expr else total
        if expr.rstrip().endswith("/ 60"):
            val /= 60
        elif expr.rstrip().endswith("/ 300"):
            val /= 300
        return val

    def scalar(self, expr: str, at: datetime | None = None):
        return self._eval(expr, (at or datetime.now()).timestamp())

    def query(self, expr: str, at: datetime | None = None):
        v = self.scalar(expr, at)
        return [({}, v)] if v is not None else []

    def query_range(self, expr: str, start: datetime, end: datetime, step: float = 5):
        pts = []
        t = start.timestamp()
        while t <= end.timestamp():
            v = self._eval(expr, t)
            if v is not None:
                pts.append((t, v))
            t += step
        return [({}, pts)] if pts else []


class FakeLoki:
    def __init__(self):
        self.entries: dict[str, list[dict]] = {}
        self.metric_values: dict[str, float] = {}

    def add(self, service: str, entry: dict, count: int = 1, ts: datetime | None = None):
        for i in range(count):
            e = dict(entry, service=service)
            e["_ts_ns"] = int(((ts or datetime.now()).timestamp() + i * 0.1) * 1e9)
            self.entries.setdefault(service, []).append(e)

    def query_logs(self, logql: str, start, end, limit=500, direction="backward"):
        svc = SVC_RE.search(logql).group(1)
        want_error = 'level="error"' in logql
        rows = [e for e in self.entries.get(svc, []) if not want_error or e.get("level") == "error"]
        return rows[:limit]

    def query_metric(self, logql: str, at):
        if "by (endpoint)" in logql:
            return [({"endpoint": "/api/checkout"}, self.metric_values.get("failed", 0))]
        if logql.startswith("count("):
            key = "users_failed" if "status >= 500" in logql else "users_all"
        else:
            key = "failed" if "status >= 500" in logql else "total"
        return [({}, self.metric_values.get(key, 0))]


class FakeJaeger:
    def __init__(self, traces=None, deps=None):
        self._traces = traces or []
        self._deps = deps or []

    def traces(self, service, start, end, limit=40, tags=None, min_duration=None):
        return self._traces

    def dependencies(self, end, lookback_s):
        return self._deps
