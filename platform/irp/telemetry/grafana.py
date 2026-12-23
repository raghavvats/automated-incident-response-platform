"""Grafana HTTP API proxy and OpenSearch log client.

Allows the platform to query Prometheus, OpenSearch (Lucene logs), and Jaeger through Grafana's
datasource proxy (`/api/datasources/proxy/uid/{uid}/...`) or directly against OpenSearch.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import httpx

from irp.telemetry.clients import JaegerClient, PrometheusClient, TelemetryUnavailable

_SVC_RE = re.compile(r'service="([^"]+)"')
_LEVEL_RE = re.compile(r'level="([^"]+)"')
_CONTAINS_RE = re.compile(r'\|=\s*"([^"]+)"')


class OpenSearchLogClient:
    """Read-only OpenSearch log client compatible with the platform's LokiClient interface.

    Supports both direct OpenSearch URLs (`http://opensearch:9200`) and Grafana datasource proxy
    URLs (`http://grafana/api/datasources/proxy/uid/{uid}`). Records the last Lucene query so
    callers can cite it in evidence.
    """

    def __init__(
        self,
        base_url: str,
        index: str = "*",
        auth: tuple[str, str] | None = None,
        timeout: float = 15,
    ):
        self.base = base_url.rstrip("/")
        self.index = index
        self.http = httpx.Client(timeout=timeout, auth=auth)
        self.last_lucene_query: str | None = None

    @staticmethod
    def logql_to_lucene(logql: str) -> str:
        """Translate the platform's simple LogQL selector into a Lucene query string."""
        parts: list[str] = []
        m_svc = _SVC_RE.search(logql)
        if m_svc:
            svc = m_svc.group(1)
            parts.append(f'(service.name:"{svc}" OR resource.service.name:"{svc}" OR service:"{svc}")')
        m_lvl = _LEVEL_RE.search(logql)
        if m_lvl:
            lvl = m_lvl.group(1)
            parts.append(f'(severity_text:{lvl.upper()} OR level:{lvl} OR severity:{lvl})')
        m_has = _CONTAINS_RE.search(logql)
        if m_has:
            parts.append(f'"{m_has.group(1)}"')
        return " AND ".join(parts) if parts else "*"

    def query_logs_lucene(
        self,
        lucene: str,
        start: datetime,
        end: datetime,
        limit: int = 500,
        direction: str = "backward",
    ) -> list[dict]:
        self.last_lucene_query = lucene
        order = "desc" if direction == "backward" else "asc"
        body = {
            "size": limit,
            "sort": [{"@timestamp": {"order": order, "unmapped_type": "date"}}],
            "query": {
                "bool": {
                    "must": [{"query_string": {"query": lucene}}],
                    "filter": [
                        {
                            "range": {
                                "@timestamp": {
                                    "gte": start.astimezone(timezone.utc).isoformat(),
                                    "lte": end.astimezone(timezone.utc).isoformat(),
                                }
                            }
                        }
                    ],
                }
            },
        }
        try:
            resp = self.http.post(f"{self.base}/{self.index}/_search", json=body)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise TelemetryUnavailable(f"opensearch: {exc}") from exc
        hits = resp.json().get("hits", {}).get("hits", [])
        entries: list[dict] = []
        for h in hits:
            src = h.get("_source") or {}
            doc = _normalize_opensearch_doc(src)
            entries.append(doc)
        return entries

    def query_logs(
        self,
        logql: str,
        start: datetime,
        end: datetime,
        limit: int = 500,
        direction: str = "backward",
    ) -> list[dict]:
        lucene = self.logql_to_lucene(logql)
        return self.query_logs_lucene(lucene, start, end, limit=limit, direction=direction)

    def query_metric(self, logql: str, at: datetime) -> list[tuple[dict, float]]:
        # OpenSearch does not execute LogQL metric queries; callers handle empty/unavailable gracefully.
        return []


def _normalize_opensearch_doc(src: dict) -> dict:
    """Map common OpenTelemetry / OpenSearch log fields onto the platform's expected keys."""
    ts_raw = src.get("@timestamp") or src.get("time") or src.get("timestamp")
    ts_ns = 0
    if isinstance(ts_raw, str):
        try:
            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            ts_ns = int(dt.timestamp() * 1e9)
        except ValueError:
            ts_ns = 0
    resource = src.get("resource") if isinstance(src.get("resource"), dict) else {}
    attrs = src.get("attributes") if isinstance(src.get("attributes"), dict) else {}
    service = (
        src.get("service")
        or (src.get("service.name") if isinstance(src.get("service.name"), str) else None)
        or resource.get("service.name")
        or "unknown"
    )
    level = (
        src.get("level")
        or src.get("severity_text")
        or src.get("severity")
        or "info"
    )
    msg = src.get("msg") or src.get("body") or src.get("message") or ""
    exc = (
        src.get("exception")
        or attrs.get("exception.type")
        or (src.get("error") if isinstance(src.get("error"), str) else None)
    )
    stack = src.get("stacktrace") or attrs.get("exception.stacktrace") or ""
    out = dict(src)
    out.update(
        {
            "_ts_ns": ts_ns,
            "service": service,
            "level": str(level).lower(),
            "msg": str(msg),
        }
    )
    if exc:
        out["exception"] = str(exc)
    if stack:
        out["stacktrace"] = str(stack)
    return out


class GrafanaClient:
    """Discovers Prometheus, OpenSearch, and Jaeger datasources behind a Grafana instance."""

    def __init__(self, base_url: str, user: str = "admin", password: str = "admin", timeout: float = 15):
        self.base = base_url.rstrip("/")
        self.auth = (user, password)
        self.timeout = timeout
        self.http = httpx.Client(timeout=timeout, auth=self.auth)

    def datasources(self) -> list[dict]:
        try:
            resp = self.http.get(f"{self.base}/api/datasources")
            resp.raise_for_status()
            return list(resp.json())
        except httpx.HTTPError as exc:
            raise TelemetryUnavailable(f"grafana datasources: {exc}") from exc

    def _find_uid(self, kind_substrings: tuple[str, ...]) -> str | None:
        for ds in self.datasources():
            ds_type = str(ds.get("type", "")).lower()
            ds_name = str(ds.get("name", "")).lower()
            if any(k in ds_type or k in ds_name for k in kind_substrings):
                return ds.get("uid")
        return None

    def _proxy_url(self, uid: str) -> str:
        return f"{self.base}/api/datasources/proxy/uid/{uid}"

    def prometheus_client(self) -> PrometheusClient | None:
        uid = self._find_uid(("prometheus",))
        if not uid:
            return None
        client = PrometheusClient(self._proxy_url(uid), timeout=self.timeout)
        client.http = httpx.Client(timeout=self.timeout, auth=self.auth)
        return client

    def opensearch_client(self) -> OpenSearchLogClient | None:
        uid = self._find_uid(("opensearch", "elasticsearch"))
        if not uid:
            return None
        return OpenSearchLogClient(self._proxy_url(uid), auth=self.auth, timeout=self.timeout)

    def jaeger_client(self) -> JaegerClient | None:
        uid = self._find_uid(("jaeger",))
        if not uid:
            return None
        client = JaegerClient(self._proxy_url(uid), timeout=self.timeout)
        client.http = httpx.Client(timeout=self.timeout, auth=self.auth)
        return client
