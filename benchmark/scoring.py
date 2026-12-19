"""Pure scoring functions for benchmark runs (unit-tested; no I/O)."""

from __future__ import annotations

import statistics


def rank_of(sha: str | None, ranked_shas: list[str]) -> int | None:
    if sha is None:
        return None
    for i, s in enumerate(ranked_shas, 1):
        if s == sha:
            return i
    return None


def score_run(label: dict, culprit_sha: str | None, investigation: dict, incident: dict, brief: dict | None,
              k_runbooks: int = 4) -> dict:
    result = investigation.get("result") or {}
    ranking = result.get("ranking") or {}
    engine_shas = [c["sha"] for c in ranking.get("ranked", [])]
    baseline_shas = result.get("baseline_most_recent", [])
    # retrieval returns chunks; several may come from the same runbook
    runbooks = list(dict.fromkeys(r["runbook_id"] for r in result.get("runbooks", [])))[:k_runbooks]
    hyps = result.get("hypotheses", [])
    verdict = ranking.get("verdict")
    row = {
        "code_cause": label["code_cause"],
        "culprit_sha": culprit_sha,
        "incident_service": incident.get("service"),
        "verdict": verdict,
        "engine_rank": rank_of(culprit_sha, engine_shas),
        "baseline_rank": rank_of(culprit_sha, baseline_shas),
        "candidates": len(engine_shas),
        # The engine attributes only when it reports code_change_suspected; the naive
        # baseline always blames the most recent deployment if one exists.
        "engine_attributed": verdict == "code_change_suspected",
        "baseline_attributed": bool(baseline_shas),
        "runbook_top1": bool(runbooks) and runbooks[0] == label["expected_runbook"],
        "runbook_hit_at_k": label["expected_runbook"] in runbooks,
        "top_hypothesis_category": hyps[0]["category"] if hyps else None,
        "category_match": bool(hyps) and hyps[0]["category"] == label.get("expected_category"),
        "investigation_duration_s": investigation.get("duration_s"),
        "prompt_tokens": investigation.get("prompt_tokens", 0),
        "completion_tokens": investigation.get("completion_tokens", 0),
        "cost_usd": investigation.get("cost_usd", 0.0),
        "llm_mode": investigation.get("llm_mode"),
    }
    if brief and incident.get("started_at"):
        from datetime import datetime

        row["alert_to_brief_s"] = round(
            (datetime.fromisoformat(brief["created_at"]) - datetime.fromisoformat(incident["started_at"]))
            .total_seconds(), 1)
    return row


def aggregate(rows: list[dict]) -> dict:
    code = [r for r in rows if r["code_cause"]]
    noncode = [r for r in rows if not r["code_cause"]]

    def acc(key: str, n: int) -> float | None:
        if not code:
            return None
        return sum(1 for r in code if r[key] is not None and r[key] <= n) / len(code)

    def mrr(key: str) -> float | None:
        if not code:
            return None
        return sum(1 / r[key] if r[key] else 0.0 for r in code) / len(code)

    def rate(key: str, subset: list[dict]) -> float | None:
        return sum(1 for r in subset if r[key]) / len(subset) if subset else None

    durations = [r["investigation_duration_s"] for r in rows if r.get("investigation_duration_s") is not None]
    to_brief = [r["alert_to_brief_s"] for r in rows if r.get("alert_to_brief_s") is not None]
    return {
        "runs": len(rows),
        "code_cause_runs": len(code),
        "non_code_runs": len(noncode),
        "engine": {
            "top1": acc("engine_rank", 1),
            "top3": acc("engine_rank", 3),
            "mrr": mrr("engine_rank"),
            "code_cause_detection_rate": rate("engine_attributed", code),
            "false_attribution_rate_non_code": rate("engine_attributed", noncode),
        },
        "baseline_most_recent_deployment": {
            "top1": acc("baseline_rank", 1),
            "top3": acc("baseline_rank", 3),
            "mrr": mrr("baseline_rank"),
            "false_attribution_rate_non_code": rate("baseline_attributed", noncode),
        },
        "runbooks": {"top1": rate("runbook_top1", rows), "hit_at_k": rate("runbook_hit_at_k", rows)},
        "top_hypothesis_category_accuracy": rate("category_match", rows),
        "investigation_duration_s": {
            "mean": round(statistics.mean(durations), 2) if durations else None,
            "max": max(durations) if durations else None,
        },
        "alert_to_brief_s": {"mean": round(statistics.mean(to_brief), 1) if to_brief else None},
        "llm": {
            "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
            "completion_tokens": sum(r["completion_tokens"] for r in rows),
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
            "modes": sorted({r["llm_mode"] for r in rows if r.get("llm_mode")}),
        },
    }
