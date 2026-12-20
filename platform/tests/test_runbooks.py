from pathlib import Path

from irp.runbooks.chunker import chunk_runbook, load_runbooks
from irp.runbooks.store import index_runbooks, search_runbooks

from tests.fakes import FakeEmbedder

RUNBOOKS = Path(__file__).resolve().parents[2] / "runbooks"


def test_chunker_splits_on_h2_and_keeps_metadata():
    text = "---\nid: rb\ntitle: RB\nservices: [orders]\n---\n# RB\n\nintro\n\n## Symptoms\n\nslow\n\n## Fix\n\n- do x\n"
    chunks = chunk_runbook(text, "fallback")
    assert [c.section for c in chunks] == ["Overview", "Symptoms", "Fix"]
    assert chunks[1].citation == "rb#symptoms"
    assert chunks[0].services == ["orders"]


def test_all_runbooks_parse_and_are_service_agnostic():
    chunks = load_runbooks(RUNBOOKS)
    ids = {c.runbook_id for c in chunks}
    assert {"errors-after-release", "config-validation", "api-contract-breaks", "latency-regression",
            "database-slowdown", "dependency-timeouts", "deployment-rollback", "edge-5xx-triage",
            "resource-saturation"} <= ids
    assert all(c.services == ["*"] for c in chunks)


def test_service_filter_keeps_matching_and_wildcard_runbooks(session_factory, tmp_path):
    (tmp_path / "a.md").write_text("---\nid: a\ntitle: A\nservices: [orders]\n---\n# A\n\n## S\n\norders slow\n")
    (tmp_path / "b.md").write_text("---\nid: b\ntitle: B\nservices: [payments]\n---\n# B\n\n## S\n\norders slow\n")
    (tmp_path / "c.md").write_text("---\nid: c\ntitle: C\nservices: [\"*\"]\n---\n# C\n\n## S\n\nanything\n")
    emb = FakeEmbedder()
    with session_factory() as s:
        index_runbooks(s, tmp_path, emb)
        results = search_runbooks(s, "orders slow", emb, ["orders"], k=5)
    assert results[0]["service_filter_applied"]
    assert {r["runbook_id"] for r in results} == {"a", "c"}


def test_reindex_is_incremental(session_factory):
    emb = FakeEmbedder()
    with session_factory() as s:
        index_runbooks(s, RUNBOOKS, emb)
    with session_factory() as s:
        assert index_runbooks(s, RUNBOOKS, emb)["embedded"] == 0
