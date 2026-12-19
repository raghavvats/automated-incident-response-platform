"""Heading-aware markdown chunking for runbooks."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)


@dataclass
class Chunk:
    runbook_id: str
    runbook_title: str
    section: str
    anchor: str
    services: list[str]
    content: str

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()

    @property
    def citation(self) -> str:
        return f"{self.runbook_id}#{self.anchor}"


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def parse_runbook(text: str, fallback_id: str) -> tuple[dict, str]:
    m = FRONT_MATTER_RE.match(text)
    if not m:
        return {"id": fallback_id, "title": fallback_id, "services": ["*"]}, text
    meta = yaml.safe_load(m.group(1)) or {}
    meta.setdefault("id", fallback_id)
    meta.setdefault("services", ["*"])
    return meta, text[m.end():]


def chunk_runbook(text: str, fallback_id: str, max_chars: int = 1800) -> list[Chunk]:
    meta, body = parse_runbook(text, fallback_id)
    title = meta.get("title") or fallback_id
    h1 = re.search(r"^# (.+)$", body, re.M)
    if h1:
        title = meta.get("title") or h1.group(1).strip()
    sections: list[tuple[str, list[str]]] = [("Overview", [])]
    for line in body.splitlines():
        if line.startswith("## "):
            sections.append((line[3:].strip(), []))
        elif line.startswith("# "):
            continue
        else:
            sections[-1][1].append(line)
    chunks = []
    for heading, lines in sections:
        content = "\n".join(lines).strip()
        if not content:
            continue
        # split very long sections on paragraph boundaries
        parts, buf = [], ""
        for para in content.split("\n\n"):
            if buf and len(buf) + len(para) > max_chars:
                parts.append(buf)
                buf = ""
            buf = f"{buf}\n\n{para}" if buf else para
        parts.append(buf)
        for i, part in enumerate(parts):
            anchor = slugify(heading) + (f"-{i + 1}" if len(parts) > 1 else "")
            chunks.append(
                Chunk(
                    runbook_id=meta["id"],
                    runbook_title=title,
                    section=heading,
                    anchor=anchor,
                    services=list(meta.get("services", ["*"])),
                    content=f"{title} / {heading}\n\n{part}",
                )
            )
    return chunks


def load_runbooks(directory: Path) -> list[Chunk]:
    chunks: list[Chunk] = []
    for path in sorted(Path(directory).glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        chunks.extend(chunk_runbook(path.read_text(), path.stem))
    return chunks
