from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))  # make the `scenarios` package importable

from irp import db  # noqa: E402


@pytest.fixture
def session_factory(tmp_path):
    db.init_engine(f"sqlite:///{tmp_path / 'irp.db'}")
    db.create_all()
    return db.session_scope


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def demo_repo(tmp_path):
    """A real Git repo seeded with the demo services, like `python -m scenarios bootstrap`."""
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    shutil.copytree(ROOT / "services", repo / "services", ignore=shutil.ignore_patterns("__pycache__", ".deployed"))
    (repo / ".gitattributes").write_text("*.py diff=python\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "baseline")
    return repo


def apply_step(repo: Path, step) -> str:
    for e in step.edits:
        p = repo / e.path
        text = p.read_text()
        assert e.old in text, f"anchor missing for {step.id} in {e.path}"
        p.write_text(text.replace(e.old, e.new, 1))
    _git(repo, "add", "-A")
    name, email = step.author.rsplit(" <", 1)
    _git(repo, "-c", f"user.name={name}", "-c", f"user.email={email.rstrip('>')}", "commit", "-q", "-m", step.message)
    return _git(repo, "rev-parse", "HEAD")
