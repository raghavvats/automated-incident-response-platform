from irp.gitrepo import LocalGitRepo, enclosing_functions, parse_unified_diff

from tests.conftest import CHARGE_GO, commit_edit, line_of

DIFF = """diff --git a/services/payments/app.py b/services/payments/app.py
index 1..2 100644
--- a/services/payments/app.py
+++ b/services/payments/app.py
@@ -10,2 +10,3 @@ def compute_charge(req):
-    fee = 1
+    fee = 2
+    extra = 3
@@ -40,0 +42,1 @@
+# tail
"""


def test_parse_unified_diff_tracks_line_numbers():
    changes = parse_unified_diff(DIFF)
    assert len(changes) == 1
    ch = changes[0]
    assert ch.path == "services/payments/app.py"
    assert ch.added_lines == [10, 11, 42]
    assert ch.removed_lines == [10]
    assert "    extra = 3" in ch.added_text


def test_enclosing_functions_innermost():
    src = "def outer():\n    def inner():\n        x = 1\n    y = 2\n"
    assert enclosing_functions(src, [3]) == ["inner"]
    assert enclosing_functions(src, [4]) == ["outer"]


def test_enclosing_functions_go():
    src = CHARGE_GO + "\nfunc (s *server) handle(w int) {\n\t_ = w\n}\n\nfunc Map[T any](x T) T { return x }\n"
    lines = src.splitlines()
    trim = next(i for i, ln in enumerate(lines, 1) if "TrimSpace" in ln)
    neg = next(i for i, ln in enumerate(lines, 1) if "negative amount" in ln)
    body = next(i for i, ln in enumerate(lines, 1) if ln == "\t_ = w")
    one_liner = next(i for i, ln in enumerate(lines, 1) if ln.startswith("func Map"))
    assert enclosing_functions(src, [trim, neg], "x/charge.go") == ["applyDiscount", "computeCharge"]
    assert enclosing_functions(src, [body, one_liner], "x/charge.go") == ["handle", "Map"]
    assert enclosing_functions(src, [3], "x/README.md") == []


def test_local_repo_history_and_changes(go_repo):
    sha = commit_edit(go_repo, "services/payments/charge.go", "if code == \"SAVE10\"",
                      "if code == \"SAVE10\" || code == \"SAVE15\"", "accept SAVE15 promotion")
    commit_edit(go_repo, "services/gateway/cache.go", "cacheTTLSeconds = 30", "cacheTTLSeconds = 60",
                "longer cache")
    repo = LocalGitRepo(go_repo)
    commits = repo.commits(limit=5)
    assert commits[1].sha == sha
    assert commits[1].files == ["services/payments/charge.go"]
    assert commits[0].files == ["services/gateway/cache.go"]
    changes = repo.file_changes(sha)
    assert changes[0].functions == ["applyDiscount"]
    changed = line_of(go_repo, "services/payments/charge.go", "SAVE15")
    assert repo.blame_line("HEAD", "services/payments/charge.go", changed) == sha
    untouched = line_of(go_repo, "services/payments/charge.go", "func computeCharge")
    assert repo.blame_line("HEAD", "services/payments/charge.go", untouched) != sha


def test_contains_follows_ancestry(go_repo):
    repo = LocalGitRepo(go_repo)
    first = commit_edit(go_repo, "services/gateway/cache.go", "cacheTTLSeconds = 30", "cacheTTLSeconds = 45", "ttl")
    second = commit_edit(go_repo, "services/inventory/catalog.go", '"a", "b"', '"a", "b", "c"', "catalog")
    base = repo.commit(f"{first}^").sha
    assert repo.contains(second, first) is True
    assert repo.contains(base, first) is False
    assert repo.contains(second, "0" * 40) is None
