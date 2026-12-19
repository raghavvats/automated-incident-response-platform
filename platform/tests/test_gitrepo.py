from irp.gitrepo import LocalGitRepo, enclosing_functions, parse_unified_diff
from scenarios.catalog import CONFIG_FEE, PAYMENT_DISCOUNT

from tests.conftest import apply_step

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


def test_local_repo_history_and_changes(demo_repo):
    sha = apply_step(demo_repo, PAYMENT_DISCOUNT)
    apply_step(demo_repo, CONFIG_FEE)
    repo = LocalGitRepo(demo_repo)
    commits = repo.commits(limit=5)
    assert commits[1].sha == sha
    assert commits[1].files == ["services/payments/app.py"]
    assert commits[0].files == ["services/payments/config.yaml"]
    changes = repo.file_changes(sha)
    funcs = changes[0].functions
    assert "apply_discount" in funcs and "compute_charge" in funcs
    assert any("code.strip()" in t for t in changes[0].added_text)
    lines = (demo_repo / "services/payments/app.py").read_text().splitlines()
    strip_line = next(i for i, ln in enumerate(lines, 1) if "code.strip()" in ln)
    assert repo.blame_line("HEAD", "services/payments/app.py", strip_line) == sha
    import_line = next(i for i, ln in enumerate(lines, 1) if ln.startswith("import uuid"))
    assert repo.blame_line("HEAD", "services/payments/app.py", import_line) != sha
