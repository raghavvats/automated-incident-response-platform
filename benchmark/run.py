"""Repeatable benchmark over the injected failure scenarios.

For each scenario: reset the demo environment, replay the scenario timeline (distractor
commits + the fault), wait for Alertmanager -> platform -> investigation, then score the
result against ground truth that the platform never sees.

    python -m benchmark.run [--scenarios a,b] [--repeats 1] [--cooldown 150]
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import yaml

from benchmark.scoring import aggregate, score_run
from scenarios import cli as env
from scenarios.catalog import SCENARIOS

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"


def get(path: str):
    return env.http("GET", f"{env.PLATFORM_URL}/api{path}", timeout=20)


def wait_for_investigation(timeout_s: float) -> tuple[dict, dict]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        incidents = get("/incidents")
        for inc in incidents:
            try:
                inv = get(f"/incidents/{inc['id']}/investigation")
            except OSError:
                continue
            if inv["status"] in ("completed", "failed"):
                return inc, inv
        time.sleep(5)
    raise TimeoutError("no completed investigation before timeout")


def run_one(name: str, label: dict, args) -> dict:
    manifest_path = env.run(name, gap=args.gap, settle=args.settle, warmup=args.cooldown, chase=args.chase)
    manifest = json.loads(manifest_path.read_text())
    steps = {s["id"]: s for s in manifest["steps"]}
    culprit_sha = steps[label["culprit_step"]]["sha"] if label["culprit_step"] else None
    t0 = time.time()
    try:
        incident, inv = wait_for_investigation(args.timeout)
    except TimeoutError as exc:
        env.log(f"{name}: {exc}")
        return {"scenario": name, "run_id": manifest["run_id"], "error": str(exc), "code_cause": label["code_cause"]}
    reports = get(f"/incidents/{incident['id']}/reports")
    brief = next((r for r in reports if r["kind"] == "brief"), None)
    row = score_run(label, culprit_sha, inv, incident, brief, k_runbooks=args.k)
    row.update({"scenario": name, "run_id": manifest["run_id"], "incident_id": incident["id"],
                "waited_for_investigation_s": round(time.time() - t0, 1)})
    env.log(f"{name}: engine_rank={row['engine_rank']} baseline_rank={row['baseline_rank']} "
            f"verdict={row['verdict']} runbook_hit={row['runbook_hit_at_k']}")
    return row


def to_markdown(summary: dict, rows: list[dict], meta: dict) -> str:
    def f(v):
        return "n/a" if v is None else (f"{v:.2f}" if isinstance(v, float) else str(v))

    e, b = summary["engine"], summary["baseline_most_recent_deployment"]
    lines = [
        f"# Benchmark results: {meta['variant']} variant ({meta['finished_at']})", "",
        "Variant `standard`: unrelated deploys 30s apart before the fault and one ~40s after it. "
        "Variant `chaseNs`: the post-fault deploy lands N seconds after the fault, before alerts fire, "
        "so it is the most recent deploy when the incident opens.", "",
        f"Runs: {summary['runs']} ({summary['code_cause_runs']} code-caused, {summary['non_code_runs']} non-code). "
        f"LLM modes: {', '.join(summary['llm']['modes']) or 'n/a'}. Repeats per scenario: {meta['repeats']}.", "",
        "| Metric | Ranking engine | Most-recent-deployment baseline |", "|---|---|---|",
        f"| Top-1 commit accuracy (code-caused) | {f(e['top1'])} | {f(b['top1'])} |",
        f"| Top-3 commit accuracy (code-caused) | {f(e['top3'])} | {f(b['top3'])} |",
        f"| Mean reciprocal rank (code-caused) | {f(e['mrr'])} | {f(b['mrr'])} |",
        f"| False attribution rate (non-code) | {f(e['false_attribution_rate_non_code'])} | "
        f"{f(b['false_attribution_rate_non_code'])} |",
        f"| Code-cause detection rate (verdict) | {f(e['code_cause_detection_rate'])} | n/a |", "",
        f"- Runbook retrieval: top-1 {f(summary['runbooks']['top1'])}, hit@{meta['k']} {f(summary['runbooks']['hit_at_k'])}",
        f"- Top hypothesis category accuracy: {f(summary['top_hypothesis_category_accuracy'])}",
        f"- Investigation duration: mean {f(summary['investigation_duration_s']['mean'])}s, "
        f"max {f(summary['investigation_duration_s']['max'])}s; alert to brief mean "
        f"{f(summary['alert_to_brief_s']['mean'])}s (includes the configured investigation delay)",
        f"- LLM tokens: {summary['llm']['prompt_tokens']} prompt / {summary['llm']['completion_tokens']} completion, "
        f"cost ${summary['llm']['cost_usd']}", "",
        "| Scenario | Code cause | Engine rank | Baseline rank | Verdict | Top hypothesis | Runbook hit | Duration s |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if "error" in r:
            lines.append(f"| {r['scenario']} | {r['code_cause']} | error: {r['error']} | | | | | |")
            continue
        lines.append(
            f"| {r['scenario']} | {r['code_cause']} | {f(r['engine_rank'])} | {f(r['baseline_rank'])} | "
            f"{r['verdict']} | {r['top_hypothesis_category']} | {r['runbook_hit_at_k']} | "
            f"{f(r['investigation_duration_s'])} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scenarios", default=",".join(SCENARIOS))
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--gap", type=float, default=30)
    p.add_argument("--settle", type=float, default=40)
    p.add_argument("--cooldown", type=float, default=150, help="baseline traffic after reset before each run")
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--k", type=int, default=4)
    p.add_argument("--chase", type=float, default=None,
                   help="variant: deploy an unrelated commit this many seconds after the trigger, before alerts fire")
    args = p.parse_args()
    variant = "standard" if args.chase is None else f"chase{args.chase:g}s"
    labels = yaml.safe_load((ROOT / "labels.yaml").read_text())
    started = datetime.now(timezone.utc)
    rows = []
    for rep in range(args.repeats):
        for name in args.scenarios.split(","):
            env.log(f"=== {name} (repeat {rep + 1}/{args.repeats}) ===")
            rows.append(run_one(name, labels[name], args))
    env.reset()
    scored = [r for r in rows if "error" not in r]
    summary = aggregate(scored)
    meta = {"variant": variant, "started_at": started.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "repeats": args.repeats, "k": args.k, "args": vars(args), "errors": len(rows) - len(scored)}
    RESULTS.mkdir(exist_ok=True)
    stamp = f"{started:%Y%m%dT%H%M%SZ}-{variant}"
    (RESULTS / f"{stamp}.json").write_text(json.dumps({"meta": meta, "summary": summary, "runs": rows}, indent=2))
    md = to_markdown(summary, rows, meta)
    (RESULTS / f"{stamp}.md").write_text(md)
    (RESULTS / f"latest-{variant}.md").write_text(md)
    print(md)


if __name__ == "__main__":
    main()
