"""Test-only stand-ins for telemetry backends, the chat model, embeddings and Slack."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime

from irp.agent.llm import LLMReply, ToolCall, Usage
from irp.db import EMBEDDING_DIM

SVC_RE = re.compile(r'service="([^"]+)"')
WIN_RE = re.compile(r"\[(\d+)([smh])\]")
UNIT = {"s": 1, "m": 60, "h": 3600}


class FakeProm:
    """Each service has a baseline and, optionally, a degraded regime starting at `fault_at`."""

    def __init__(self, rps: float = 8.0):
        self.rps = rps
        self.services: dict[str, dict] = {}
        self.episodes: dict[str, list[tuple[float, float, float, float]]] = {}

    def set(self, service: str, base_err=0.0, base_p95=0.05, fault_at: datetime | None = None,
            fault_err=0.0, fault_p95=None):
        self.services[service] = {"base_err": base_err, "base_p95": base_p95, "fault_at": fault_at,
                                  "fault_err": fault_err, "fault_p95": fault_p95 or base_p95}

    def episode(self, service: str, start: datetime, end: datetime, err: float, p95: float = 0.05):
        """A temporary degraded regime that ends, e.g. a bad deploy later replaced."""
        self.episodes.setdefault(service, []).append((start.timestamp(), end.timestamp(), err, p95))

    def _state(self, svc: str, t: float) -> tuple[float, float]:
        s = self.services.get(svc)
        if s is None:
            return 0.0, 0.05
        for start, end, err, p95 in self.episodes.get(svc, []):
            if start <= t < end:
                return err, p95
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


class FakeEmbedder:
    """Hashed bag-of-words vectors: enough for retrieval plumbing tests, not semantics."""

    name = "test-hashing"

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vec = [0.0] * EMBEDDING_DIM
            for w in re.findall(r"[a-z0-9_]+", text.lower()):
                vec[int(hashlib.md5(w.encode()).hexdigest(), 16) % EMBEDDING_DIM] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


class FakeSlack:
    def __init__(self, fail: bool = False):
        self.fail = fail
        self.posts: list[dict] = []

    def chat_postMessage(self, **kwargs):
        if self.fail:
            raise RuntimeError("channel_not_found")
        self.posts.append(kwargs)
        return {"ok": True, "ts": f"{len(self.posts)}.0001"}


class FakeChat:
    """Plays the role of the tool-calling model with a fixed investigation policy: gather
    telemetry, rank commits, read the top diff, finish. Narrative requests get a short summary."""

    model = "fake-model"

    def __init__(self):
        self.usage = Usage()
        self.turn = 0

    def _reply(self, calls: list[tuple[str, dict]], content: str | None = None) -> LLMReply:
        self.usage.add(self.model, 100, 20)
        tcs = [ToolCall(f"call{self.turn}_{i}", name, args) for i, (name, args) in enumerate(calls)]
        raw = {"role": "assistant", "content": content, "tool_calls": [
            {"id": t.id, "type": "function", "function": {"name": t.name, "arguments": json.dumps(t.arguments)}}
            for t in tcs]}
        return LLMReply(content=content, tool_calls=tcs, raw_message=raw, tokens=120)

    def chat(self, messages, tools=None, json_mode=False) -> LLMReply:
        if json_mode:
            self.usage.add(self.model, 100, 40)
            return LLMReply(content=json.dumps({"executive_summary": "Summary from the model [E1].",
                                                "commit_explanations": {}}), tokens=140)
        incident = json.loads(messages[1]["content"].split("\n", 1)[1])
        svc = incident["service"]
        self.turn += 1
        if self.turn == 1:
            return self._reply([
                ("get_service_metrics", {"service": svc}),
                ("search_logs", {"service": svc}),
                ("retrieve_distributed_traces", {"service": svc}),
                ("get_service_dependencies", {"service": svc}),
                ("get_recent_deployments", {"lookback_minutes": 30}),
                ("get_commit_history", {"lookback_minutes": 60}),
                ("rank_suspect_commits", {}),
            ], "Gathering telemetry and ranking recent deployments.")
        if self.turn == 2:
            for m in messages:
                if m.get("role") == "tool" and '"ranked"' in m["content"]:
                    top = re.search(r'"ranked": \[\{"rank": 1, "sha": "([0-9a-f]+)"', m["content"])
                    if top:
                        return self._reply([("get_commit_diff", {"sha": top.group(1)})])
        return self._reply([("finish", {"summary": "evidence gathered"})])
