from pathlib import Path

import pytest

from irp.runbooks.chunker import chunk_runbook, load_runbooks
from irp.runbooks.embedder import HashingEmbedder
from irp.runbooks.store import index_runbooks, search_runbooks

RUNBOOKS = Path(__file__).resolve().parents[2] / "runbooks"


def test_chunker_splits_on_h2_and_keeps_metadata():
    text = "---\nid: rb\ntitle: RB\nservices: [orders]\n---\n# RB\n\nintro\n\n## Symptoms\n\nslow\n\n## Fix\n\n- do x\n"
    chunks = chunk_runbook(text, "fallback")
    assert [c.section for c in chunks] == ["Overview", "Symptoms", "Fix"]
    assert chunks[1].citation == "rb#symptoms"
    assert chunks[0].services == ["orders"]


def test_all_runbooks_parse():
    chunks = load_runbooks(RUNBOOKS)
    ids = {c.runbook_id for c in chunks}
    assert {"payments-5xx", "config-validation", "api-contract-breaks", "latency-regression",
            "database-slowdown", "dependency-timeouts", "deployment-rollback"} <= ids


@pytest.mark.parametrize("query,service,expected", [
    ("payments AttributeError NoneType object has no attribute strip discount code", "payments", "payments-5xx"),
    ("ValueError could not convert string to float '2.9%' config fee_rate", "payments", "config-validation"),
    ("orders KeyError 'available' parsing inventory stock response field", "orders", "api-contract-breaks"),
    ("database span db.insert_order p95 900ms slow insert", "orders", "database-slowdown"),
    ("inventory timed out after 1.0s DownstreamError timeout", "inventory", "dependency-timeouts"),
])
def test_retrieval_with_service_filter(session_factory, query, service, expected):
    emb = HashingEmbedder()
    with session_factory() as s:
        stats = index_runbooks(s, RUNBOOKS, emb)
        assert stats["embedded"] == stats["chunks"]
        results = search_runbooks(s, query, emb, [service], k=4)
    assert results[0]["service_filter_applied"]
    assert expected in [r["runbook_id"] for r in results]
    assert all(service in r["services"] or "*" in r["services"] for r in results)


def test_reindex_is_incremental(session_factory):
    emb = HashingEmbedder()
    with session_factory() as s:
        index_runbooks(s, RUNBOOKS, emb)
    with session_factory() as s:
        assert index_runbooks(s, RUNBOOKS, emb)["embedded"] == 0
