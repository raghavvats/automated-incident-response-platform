from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from irp.ingest.alertmanager import AMPayload, normalize, process_payload, transition
from irp.models import Alert, Incident
from irp.topology import Topology

TOPO = Topology(edges=[("gateway", "orders"), ("orders", "payments"), ("orders", "inventory"),
                       ("gateway", "inventory")])
T0 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc)


def am_alert(service, metric="error_rate", status="firing", fp=None, at=T0, value="0.4", severity="critical"):
    return {
        "status": status,
        "labels": {"alertname": "HighErrorRate" if metric == "error_rate" else "HighLatency",
                   "service": service, "severity": severity, "metric": metric},
        "annotations": {"summary": f"{service} is unhappy", "value": value, "threshold": "0.05"},
        "startsAt": at.isoformat(),
        "endsAt": (at + timedelta(minutes=5)).isoformat() if status == "resolved" else "0001-01-01T00:00:00Z",
        "fingerprint": fp or f"fp-{service}-{metric}",
    }


def payload(*alerts, status="firing"):
    return AMPayload(status=status, alerts=list(alerts))


def test_normalize_extracts_fields():
    na = normalize(payload(am_alert("payments")).alerts[0])
    assert na.service == "payments"
    assert na.metric == "error_rate"
    assert na.severity == "critical"
    assert na.value == 0.4 and na.threshold == 0.05
    assert na.ends_at is None  # Alertmanager's zero time means "still firing"


def test_new_alert_creates_incident(session_factory):
    with session_factory() as s:
        actions = process_payload(s, payload(am_alert("payments")), TOPO, baseline_lookup=lambda na: 0.01)
    assert actions[0]["action"] == "created"
    with session_factory() as s:
        inc = s.scalars(select(Incident)).one()
        assert inc.service == "payments"
        assert inc.baseline_value == 0.01
        assert inc.current_value == 0.4
        assert inc.status == "open"


def test_repeated_notification_is_deduplicated(session_factory):
    with session_factory() as s:
        process_payload(s, payload(am_alert("payments")), TOPO)
    with session_factory() as s:
        actions = process_payload(s, payload(am_alert("payments", value="0.6")), TOPO)
    assert actions[0]["action"] == "deduplicated"
    with session_factory() as s:
        assert s.scalars(select(Incident)).all().__len__() == 1
        alert = s.scalars(select(Alert)).one()
        assert alert.received_count == 2
        assert alert.value == 0.6


def test_related_alerts_correlate_and_primary_is_most_downstream(session_factory):
    with session_factory() as s:
        process_payload(s, payload(am_alert("gateway")), TOPO)
    with session_factory() as s:
        process_payload(s, payload(am_alert("orders", at=T0 + timedelta(seconds=5))), TOPO)
        actions = process_payload(s, payload(am_alert("payments", at=T0 + timedelta(seconds=10))), TOPO)
    assert actions[0]["action"] == "attached"
    with session_factory() as s:
        inc = s.scalars(select(Incident)).one()
        assert inc.service == "payments"
        assert set(inc.affected_services) == {"gateway", "orders", "payments"}
        assert len(inc.alerts) == 3


def test_alert_outside_window_opens_new_incident(session_factory):
    with session_factory() as s:
        process_payload(s, payload(am_alert("payments")), TOPO, correlation_window_s=60)
    with session_factory() as s:
        actions = process_payload(
            s, payload(am_alert("orders", at=T0 + timedelta(minutes=30))), TOPO, correlation_window_s=60)
    assert actions[0]["action"] == "created"


def test_all_alerts_resolved_resolves_incident(session_factory):
    with session_factory() as s:
        process_payload(s, payload(am_alert("payments"), am_alert("orders")), TOPO)
    with session_factory() as s:
        a1 = process_payload(s, payload(am_alert("payments", status="resolved")), TOPO)
        assert a1[0]["action"] == "alert_resolved"
        a2 = process_payload(s, payload(am_alert("orders", status="resolved")), TOPO)
        assert a2[0]["action"] == "incident_resolved"
    with session_factory() as s:
        inc = s.scalars(select(Incident)).one()
        assert inc.status == "resolved" and inc.resolved_at is not None


def test_lifecycle_transitions_are_validated(session_factory):
    import pytest

    with session_factory() as s:
        process_payload(s, payload(am_alert("payments")), TOPO)
    with session_factory() as s:
        inc = s.scalars(select(Incident)).one()
        transition(s, inc, "mitigated")
        transition(s, inc, "resolved")
        with pytest.raises(ValueError):
            transition(s, inc, "open")
