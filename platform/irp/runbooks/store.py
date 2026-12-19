"""Runbook indexing and semantic retrieval (pgvector on PostgreSQL)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Float, delete, or_, select
from sqlalchemy.orm import Session

from irp.models import RunbookChunk
from irp.runbooks.chunker import load_runbooks
from irp.runbooks.embedder import cosine


def index_runbooks(session: Session, directory: Path, embedder) -> dict:
    chunks = load_runbooks(directory)
    existing = {
        (r.runbook_id, r.anchor): r
        for r in session.scalars(select(RunbookChunk)).all()
    }
    wanted = {(c.runbook_id, c.anchor) for c in chunks}
    stale = [r for key, r in existing.items() if key not in wanted]
    for r in stale:
        session.delete(r)
    todo = [
        c for c in chunks
        if (r := existing.get((c.runbook_id, c.anchor))) is None
        or r.content_hash != c.content_hash
        or r.embedding_model != embedder.name
    ]
    if todo:
        vectors = embedder.embed([c.content for c in todo])
        for c, vec in zip(todo, vectors):
            row = existing.get((c.runbook_id, c.anchor)) or RunbookChunk(runbook_id=c.runbook_id, anchor=c.anchor)
            row.runbook_title = c.runbook_title
            row.section = c.section
            row.services = "," + ",".join(c.services) + ","
            row.content = c.content
            row.content_hash = c.content_hash
            row.embedding_model = embedder.name
            row.embedding = vec
            session.add(row)
    session.flush()
    return {"chunks": len(chunks), "embedded": len(todo), "removed": len(stale), "model": embedder.name}


def clear_index(session: Session) -> None:
    session.execute(delete(RunbookChunk))


def search_runbooks(
    session: Session, query: str, embedder, services: list[str] | None = None, k: int = 4
) -> list[dict]:
    qvec = embedder.embed([query])[0]

    def run(filter_services: bool) -> list[tuple[RunbookChunk, float]]:
        stmt = select(RunbookChunk).where(RunbookChunk.embedding_model == embedder.name)
        if filter_services and services:
            conds = [RunbookChunk.services.like(f"%,{s},%") for s in services]
            conds.append(RunbookChunk.services.like("%,*,%"))
            stmt = stmt.where(or_(*conds))
        bind = session.get_bind()
        if bind.dialect.name == "postgresql":
            dist = RunbookChunk.embedding.op("<=>", return_type=Float)(qvec)
            rows = session.execute(stmt.add_columns(dist.label("d")).order_by(dist).limit(k)).all()
            return [(r[0], 1.0 - float(r[1])) for r in rows]
        rows = session.scalars(stmt).all()
        scored = sorted(((r, cosine(qvec, r.embedding)) for r in rows), key=lambda t: -t[1])
        return scored[:k]

    results = run(True)
    filtered = True
    if not results:
        results, filtered = run(False), False
    return [
        {
            "citation": f"{r.runbook_id}#{r.anchor}",
            "runbook_id": r.runbook_id,
            "runbook_title": r.runbook_title,
            "section": r.section,
            "services": [s for s in r.services.strip(",").split(",") if s],
            "similarity": round(sim, 4),
            "content": r.content,
            "service_filter_applied": filtered,
        }
        for r, sim in results
    ]
