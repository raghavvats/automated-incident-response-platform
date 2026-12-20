from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from irp import db

CHARGE_GO = """package main

import (
	"errors"
	"strings"
)

type ChargeRequest struct {
	Amount   int
	Discount *string
}

func computeCharge(req ChargeRequest) (int, error) {
	amount := req.Amount
	if req.Discount != nil {
		amount = applyDiscount(amount, *req.Discount)
	}
	if amount < 0 {
		return 0, errors.New("negative amount")
	}
	return amount, nil
}

func applyDiscount(amount int, code string) int {
	code = strings.TrimSpace(code)
	if code == "SAVE10" {
		return amount * 9 / 10
	}
	return amount
}

func roundCents(amount int) int {
	return amount
}
"""

FILES = {
    "go.mod": "module example.com/shop\n\ngo 1.26\n",
    "services/payments/charge.go": CHARGE_GO,
    "services/orders/payments_client.go": (
        "package main\n\nfunc chargePayment(amount int) error {\n\treturn callPayments(amount)\n}\n"),
    "services/inventory/catalog.go": (
        "package main\n\nfunc listCatalog() []string {\n\treturn []string{\"a\", \"b\"}\n}\n"),
    "services/gateway/cache.go": (
        "package main\n\nconst cacheTTLSeconds = 30\n\nfunc cacheKey(path string) string {\n\treturn path\n}\n"),
    "libs/platform/httpx/client.go": (
        "package httpx\n\nconst defaultTimeoutMs = 2000\n\nfunc Do() error {\n\treturn nil\n}\n"),
}


@pytest.fixture
def session_factory(tmp_path):
    db.init_engine(f"sqlite:///{tmp_path / 'irp.db'}")
    db.create_all()
    return db.session_scope


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def go_repo(tmp_path):
    """A small Go monorepo: services/<name>/ plus shared libs/."""
    repo = tmp_path / "target-repo"
    for path, text in FILES.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial import")
    return repo


def commit_edit(repo: Path, path: str, old: str, new: str, message: str, author: str = "Dev <dev@example.com>") -> str:
    p = repo / path
    text = p.read_text()
    assert old in text, f"anchor missing in {path}"
    p.write_text(text.replace(old, new, 1))
    _git(repo, "add", "-A")
    name, email = author.rsplit(" <", 1)
    _git(repo, "-c", f"user.name={name}", "-c", f"user.email={email.rstrip('>')}", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def line_of(repo: Path, path: str, needle: str) -> int:
    return next(i for i, ln in enumerate((repo / path).read_text().splitlines(), 1) if needle in ln)
