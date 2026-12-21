"""Read-only access to commit history and diffs (local Git or GitHub REST API)."""

from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
GO_FUNC_RE = re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*[\[(]")


@dataclass
class CommitInfo:
    sha: str
    author: str
    email: str
    authored_at: datetime
    message: str
    files: list[str] = field(default_factory=list)

    @property
    def short(self) -> str:
        return self.sha[:8]

    @property
    def title(self) -> str:
        return self.message.splitlines()[0] if self.message else ""


@dataclass
class FileChange:
    path: str
    added_lines: list[int] = field(default_factory=list)  # new-side line numbers
    removed_lines: list[int] = field(default_factory=list)  # old-side line numbers
    added_text: list[str] = field(default_factory=list)
    removed_text: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)  # enclosing functions of changed lines


def parse_unified_diff(diff: str) -> list[FileChange]:
    changes: list[FileChange] = []
    cur: FileChange | None = None
    old_no = new_no = 0
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            cur = None
            continue
        if line.startswith("+++ "):
            path = line[4:].strip()
            if path == "/dev/null":
                continue
            path = path[2:] if path.startswith("b/") else path
            cur = FileChange(path=path)
            changes.append(cur)
            continue
        if line.startswith("--- "):
            pending_old = line[4:].strip()
            if pending_old != "/dev/null":
                old_path = pending_old[2:] if pending_old.startswith("a/") else pending_old
                cur = FileChange(path=old_path)
                changes.append(cur)
            continue
        m = HUNK_RE.match(line)
        if m:
            old_no = int(m.group(1))
            new_no = int(m.group(3))
            continue
        if cur is None:
            continue
        if line.startswith("+"):
            cur.added_lines.append(new_no)
            cur.added_text.append(line[1:])
            new_no += 1
        elif line.startswith("-"):
            cur.removed_lines.append(old_no)
            cur.removed_text.append(line[1:])
            old_no += 1
        elif line.startswith(" "):
            old_no += 1
            new_no += 1
    # "--- a/x" followed by "+++ b/x" creates two entries for the same file; merge them.
    merged: dict[str, FileChange] = {}
    for ch in changes:
        if ch.path in merged:
            tgt = merged[ch.path]
            tgt.added_lines += ch.added_lines
            tgt.removed_lines += ch.removed_lines
            tgt.added_text += ch.added_text
            tgt.removed_text += ch.removed_text
        else:
            merged[ch.path] = ch
    return list(merged.values())


def _python_spans(source: str) -> list[tuple[int, int, str]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return [
        (node.lineno, getattr(node, "end_lineno", node.lineno), node.name)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _go_spans(source: str) -> list[tuple[int, int, str]]:
    """Top-level Go funcs and methods; gofmt closes them with '}' at column 0."""
    spans = []
    lines = source.splitlines()
    for i, text in enumerate(lines):
        m = GO_FUNC_RE.match(text)
        if not m:
            continue
        end = i
        if not text.rstrip().endswith("}"):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("}")), len(lines) - 1)
        spans.append((i + 1, end + 1, m.group(1)))
    return spans


SPAN_PARSERS = {".py": _python_spans, ".go": _go_spans}


def enclosing_functions(source: str, lines: list[int], path: str = "x.py") -> list[str]:
    parser = SPAN_PARSERS.get(Path(path).suffix)
    if parser is None:
        return []
    spans = parser(source)
    found: list[str] = []
    for ln in lines:
        # innermost function containing the line
        best = None
        for start, end, name in spans:
            if start <= ln <= end and (best is None or start >= best[0]):
                best = (start, end, name)
        if best and best[2] not in found:
            found.append(best[2])
    return found


class LocalGitRepo:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _git(self, *args: str) -> str:
        res = subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
        return res.stdout

    def available(self) -> bool:
        return (self.path / ".git").exists()

    def commits(
        self, since: datetime | None = None, until: datetime | None = None, paths: list[str] | None = None,
        limit: int = 50,
    ) -> list[CommitInfo]:
        # --all: deployable commits may live on release branches, not only on HEAD
        args = ["log", "--all", f"-n{limit}", "--name-only", "--format=%x1e%H%x1f%an%x1f%ae%x1f%aI%x1f%B%x1f"]
        if since:
            args.append(f"--since={since.isoformat()}")
        if until:
            args.append(f"--until={until.isoformat()}")
        if paths:
            args += ["--", *paths]
        out = self._git(*args)
        commits = []
        for rec in out.split("\x1e"):
            if not rec.strip():
                continue
            parts = rec.split("\x1f")
            sha, author, email, date, message, files = parts[0], parts[1], parts[2], parts[3], parts[4], parts[5]
            commits.append(
                CommitInfo(
                    sha=sha.strip(),
                    author=author,
                    email=email,
                    authored_at=datetime.fromisoformat(date),
                    message=message.strip(),
                    files=[f for f in files.strip().splitlines() if f],
                )
            )
        return commits

    def commit(self, sha: str) -> CommitInfo:
        out = self._git("show", "-s", "--format=%H%x1f%an%x1f%ae%x1f%aI%x1f%B", sha)
        sha_full, author, email, date, message = out.split("\x1f", 4)
        files = self._git("show", "--name-only", "--format=", sha).split()
        return CommitInfo(sha_full.strip(), author, email, datetime.fromisoformat(date), message.strip(), files)

    def diff(self, sha: str) -> str:
        return self._git("show", "--format=", "-U0", "--no-color", sha)

    def file_at(self, sha: str, path: str) -> str | None:
        try:
            return self._git("show", f"{sha}:{path}")
        except RuntimeError:
            return None

    def revision_at(self, when: datetime) -> str | None:
        out = self._git("rev-list", "-1", f"--before={when.isoformat()}", "HEAD").strip()
        return out or None

    def contains(self, rev: str, sha: str) -> bool | None:
        """Whether `rev` includes commit `sha` in its history; None when it cannot be determined."""
        res = subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", str(self.path), "merge-base", "--is-ancestor", sha, rev],
            capture_output=True, text=True, check=False,
        )
        return {0: True, 1: False}.get(res.returncode)

    def blame_line(self, rev: str, path: str, line: int) -> str | None:
        try:
            out = self._git("blame", "--porcelain", "-L", f"{line},{line}", rev, "--", path)
        except RuntimeError:
            return None
        return out.split(" ", 1)[0] if out else None

    def file_changes(self, sha: str) -> list[FileChange]:
        changes = parse_unified_diff(self.diff(sha))
        for ch in changes:
            if Path(ch.path).suffix in SPAN_PARSERS:
                src = self.file_at(sha, ch.path)
                if src:
                    lines = ch.added_lines or ch.removed_lines
                    ch.functions = enclosing_functions(src, lines, ch.path)
                    if not ch.added_lines and ch.removed_lines:
                        # pure deletion: look the removed lines up in the parent version
                        parent = self.file_at(f"{sha}^", ch.path)
                        if parent:
                            ch.functions = enclosing_functions(parent, ch.removed_lines, ch.path)
        return changes


class GitHubRepo(LocalGitRepo):
    """GitHub REST API adapter with the same read interface as LocalGitRepo."""

    def __init__(self, repo: str, token: str = ""):
        self.repo = repo
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.http = httpx.Client(base_url="https://api.github.com", headers=headers, timeout=20)

    def available(self) -> bool:
        return True

    def revision_at(self, when: datetime) -> str | None:
        return None

    def contains(self, rev: str, sha: str) -> bool | None:
        try:
            resp = self.http.get(f"/repos/{self.repo}/compare/{sha}...{rev}")
        except httpx.HTTPError:
            return None
        if resp.status_code != 200:
            return None
        return {"ahead": True, "identical": True, "behind": False, "diverged": False}.get(resp.json().get("status"))

    def blame_line(self, rev: str, path: str, line: int) -> str | None:
        return None  # REST API has no blame endpoint; the engine falls back to line proximity

    def commits(self, since=None, until=None, paths=None, limit: int = 50) -> list[CommitInfo]:
        params: dict = {"per_page": min(limit, 100)}
        if since:
            params["since"] = since.isoformat()
        if until:
            params["until"] = until.isoformat()
        if paths and len(paths) == 1:
            params["path"] = paths[0]
        resp = self.http.get(f"/repos/{self.repo}/commits", params=params)
        resp.raise_for_status()
        return [self.commit(c["sha"]) for c in resp.json()[:limit]]

    def commit(self, sha: str) -> CommitInfo:
        resp = self.http.get(f"/repos/{self.repo}/commits/{sha}")
        resp.raise_for_status()
        body = resp.json()
        author = body["commit"]["author"]
        return CommitInfo(
            sha=body["sha"],
            author=author["name"],
            email=author["email"],
            authored_at=datetime.fromisoformat(author["date"].replace("Z", "+00:00")),
            message=body["commit"]["message"],
            files=[f["filename"] for f in body.get("files", [])],
        )

    def diff(self, sha: str) -> str:
        resp = self.http.get(
            f"/repos/{self.repo}/commits/{sha}", headers={"Accept": "application/vnd.github.diff"}
        )
        resp.raise_for_status()
        return resp.text

    def file_at(self, sha: str, path: str) -> str | None:
        resp = self.http.get(
            f"/repos/{self.repo}/contents/{path}",
            params={"ref": sha},
            headers={"Accept": "application/vnd.github.raw"},
        )
        return resp.text if resp.status_code == 200 else None
