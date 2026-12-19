"""Slack delivery of incident briefs, with a local preview mode when Slack is not configured."""

from __future__ import annotations

from sqlalchemy import select

from irp.models import Report


def build_blocks(data: dict, dashboard_url: str = "http://localhost:3000") -> list[dict]:
    top = data["hypotheses"][0] if data.get("hypotheses") else None
    commits = data.get("suspect_commits", [])[:3]
    impact = {m["name"]: m for m in data.get("impact", [])}
    lines = []
    for key in ("failed_requests", "unique_users_affected", "duration"):
        if key in impact:
            m = impact[key]
            lines.append(f"*{key.replace('_', ' ')}*: {m['value']} {m['unit']} _({m['kind']})_")
    blocks = [
        {"type": "header", "text": {"type": "plain_text",
                                    "text": f":rotating_light: {data['incident_id']} [{data['severity']}]"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": data["executive_summary"][:2900]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines) or "impact pending"}},
    ]
    if top:
        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": f"*Leading hypothesis* ({top['support']} support): {top['statement']}"}})
    if commits:
        txt = "\n".join(f"{c['rank']}. `{c['short_sha']}` {c['title']} (score {c['score']:.2f})" for c in commits)
        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": f"*Suspect commits* (relative scores, not probabilities)\n{txt}"}})
    blocks.append({"type": "context", "elements": [{
        "type": "mrkdwn",
        "text": f"Remediation requires human approval. <{dashboard_url}/incidents/{data['incident_id']}|Open in dashboard>"}]})
    return blocks


def publish_latest_brief(ctx, channel: str | None = None) -> dict:
    settings = ctx.backends.settings
    channel = channel or settings.slack_channel or None
    with ctx.backends.session_factory() as s:
        report = s.scalars(
            select(Report).where(Report.incident_id == ctx.incident.id, Report.kind == "brief")
            .order_by(Report.id.desc())
        ).first()
        if report is None:
            return {"delivered": False, "mode": "none", "channel": channel, "detail": "no brief generated yet"}
        blocks = build_blocks(report.data)
        if settings.slack_bot_token and channel:
            try:
                from slack_sdk import WebClient

                resp = WebClient(token=settings.slack_bot_token).chat_postMessage(
                    channel=channel, text=report.data["executive_summary"][:300], blocks=blocks)
                report.delivery = {"mode": "slack", "channel": channel, "ts": resp.get("ts")}
                return {"delivered": True, "mode": "slack", "channel": channel, "detail": f"ts={resp.get('ts')}"}
            except Exception as exc:  # noqa: BLE001 - delivery failure must not fail the investigation
                report.delivery = {"mode": "slack_failed", "channel": channel, "error": str(exc), "payload": blocks}
                return {"delivered": False, "mode": "slack_failed", "channel": channel, "detail": str(exc)}
        report.delivery = {"mode": "preview", "channel": channel, "payload": blocks}
        return {"delivered": False, "mode": "preview", "channel": channel,
                "detail": "Slack not configured; preview stored with the report"}
