"""Thin read-only clients for Prometheus, Loki and Jaeger HTTP APIs."""

from __future__ import annotations

import json
import math
from datetime import datetime

import httpx


class TelemetryUnavailable(Exception):
    pass


def _ts(dt: datetime) -> float:
    return dt.timestamp()


class PrometheusClient:
    def __init__(self, base_url: str, timeout: float = 10):
        self.base = base_url.rstrip("/")
        self.http = httpx.Client(timeout=timeout)

    def _get(self, path: str, params: dict) -> dict:
        try:
            resp = self.http.get(f"{self.base}{path}", params=params)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise TelemetryUnavailable(f"prometheus: {exc}") from exc
        body = resp.json()
        if body.get("status") != "success":
            raise TelemetryUnavailable(f"prometheus: {body.get('error')}")
        return body["data"]

    def query(self, expr: str, at: datetime | None = None) -> list[tuple[dict, float]]:
        params = {"query": expr}
        if at is not None:
            params["time"] = _ts(at)
        data = self._get("/api/v1/query", params)
        out = []
        for row in data.get("result", []):
            val = float(row["value"][1])
            if not math.isnan(val):
                out.append((row["metric"], val))
        return out

    def scalar(self, expr: str, at: datetime | None = None) -> float | None:
        rows = self.query(expr, at)
        return rows[0][1] if rows else None

    def query_range(
        self, expr: str, start: datetime, end: datetime, step: float = 5
    ) -> list[tuple[dict, list[tuple[float, float]]]]:
        data = self._get(
            "/api/v1/query_range",
            {"query": expr, "start": _ts(start), "end": _ts(end), "step": step},
        )
        out = []
        for row in data.get("result", []):
            pts = [(float(t), float(v)) for t, v in row["values"] if not math.isnan(float(v))]
            out.append((row["metric"], pts))
        return out

    def label_values(self, label: str) -> list[str]:
        return list(self._get(f"/api/v1/label/{label}/values", {}))

    def metric_names(self) -> list[str]:
        return self.label_values("__name__")


class LokiClient:
    def __init__(self, base_url: str, timeout: float = 15):
        self.base = base_url.rstrip("/")
        self.http = httpx.Client(timeout=timeout)

    def _get(self, path: str, params: dict) -> dict:
        try:
            resp = self.http.get(f"{self.base}{path}", params=params)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise TelemetryUnavailable(f"loki: {exc}") from exc
        return resp.json()["data"]

    def query_logs(
        self, logql: str, start: datetime, end: datetime, limit: int = 500, direction: str = "backward"
    ) -> list[dict]:
        data = self._get(
            "/loki/api/v1/query_range",
            {
                "query": logql,
                "start": int(_ts(start) * 1e9),
                "end": int(_ts(end) * 1e9),
                "limit": limit,
                "direction": direction,
            },
        )
        entries = []
        for stream in data.get("result", []):
            for ts, line in stream.get("values", []):
                try:
                    doc = json.loads(line)
                except json.JSONDecodeError:
                    doc = {"msg": line}
                doc["_ts_ns"] = int(ts)
                doc.setdefault("service", stream["stream"].get("service"))
                entries.append(doc)
        entries.sort(key=lambda d: d["_ts_ns"], reverse=(direction == "backward"))
        return entries

    def query_metric(self, logql: str, at: datetime) -> list[tuple[dict, float]]:
        data = self._get("/loki/api/v1/query", {"query": logql, "time": int(_ts(at) * 1e9)})
        return [(row["metric"], float(row["value"][1])) for row in data.get("result", [])]


class JaegerClient:
    def __init__(self, base_url: str, timeout: float = 15):
        self.base = base_url.rstrip("/")
        self.http = httpx.Client(timeout=timeout)

    def _get(self, path: str, params: dict) -> list:
        try:
            resp = self.http.get(f"{self.base}{path}", params=params)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise TelemetryUnavailable(f"jaeger: {exc}") from exc
        return resp.json().get("data") or []

    def traces(
        self,
        service: str,
        start: datetime,
        end: datetime,
        limit: int = 40,
        tags: dict | None = None,
        min_duration: str | None = None,
    ) -> list[dict]:
        params = {
            "service": service,
            "start": int(_ts(start) * 1e6),
            "end": int(_ts(end) * 1e6),
            "limit": limit,
        }
        if tags:
            params["tags"] = json.dumps(tags)
        if min_duration:
            params["minDuration"] = min_duration
        return self._get("/api/traces", params)

    def dependencies(self, end: datetime, lookback_s: int) -> list[dict]:
        return self._get(
            "/api/dependencies", {"endTs": int(_ts(end) * 1000), "lookback": lookback_s * 1000}
        )
