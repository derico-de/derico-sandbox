import os
import subprocess
import sys
from pathlib import Path

import pytest
from fakes import KeyedRunner

from sandboxsh.config import load_config
from sandboxsh.incus import Incus

GUEST = Path(__file__).parents[1] / "guest"
HOOK = GUEST / "pre-commit.py"


@pytest.fixture
def git(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)

    def run(*args, check=True):
        return subprocess.run(["git", *args], capture_output=True, text=True, check=check)

    run("init", "-q")
    run("config", "user.name", "Test")
    run("config", "user.email", "test@example.org")
    run("config", "commit.gpgsign", "false")
    run("config", "core.hooksPath", ".git/hooks")
    hook = Path(".git/hooks/pre-commit")
    hook.write_text(HOOK.read_text().replace("/usr/bin/python3 -I", sys.executable))
    hook.chmod(0o755)
    return run


def test_rejects_only_inline_comments_and_checks_the_url_in_each_comment(git):
    Path("with spaces.py").write_text('\nurl = "https://example.org"  # why\n')
    Path("main.ts").write_text("let x = 1; // why\nlet y = /* note */ 2;\n")
    Path("run.sh").write_text("#!/bin/bash\necho ok # why")
    Path("run").write_text("#!/usr/bin/env python3\nx = 1 # why\n")
    Path("query.sql").write_text("select 1; -- why\n")
    Path("site.css").write_text("p { /* https://example.org */ color: red; /* why */ }\n")
    git("add", ".")
    result = git("commit", "-m", "blocked", check=False)
    assert result.returncode == 1
    for location in (
        "with spaces.py:2",
        "main.ts:1",
        "main.ts:2",
        "run.sh:2",
        "run:2",
        "query.sql:1",
        "site.css:1",
    ):
        assert f"{location}: inline comment without a URL" in result.stderr


def test_allows_urls_standalone_comments_and_literals(git):
    Path("module.py").write_text(
        '# standalone\ntext = """example\nvalue # not a comment\n"""\nx = 1 # see https://a.org/1\n'
    )
    Path("main.js").write_text('const path = "//file"; // see HTTP://example.org\n')
    Path("run.sh").write_text('#!/bin/bash\necho "${value#prefix}" "$#"\n')
    Path("main.c").write_text("#include <stdio.h>\nint x; /* see\n https://example.org */\n")
    Path("query.sql").write_text("select 1; /* http://example.org */\n")
    Path("README.md").write_text("```sh\ncommand # example\n```\n")
    Path("image.py").write_bytes(b"\0x = 1 # binary\n")
    Path("link.py").symlink_to("x = 1 # symlink")
    git("add", ".")
    git("commit", "-m", "allowed")


def test_only_staged_changed_lines_count_even_across_a_rename(git):
    original = "old = 1 # legacy comment\nunchanged = 2\n"
    Path("old.py").write_text(original)
    git("add", ".")
    git("commit", "--no-verify", "-m", "existing code")
    git("mv", "old.py", "new.py")
    path = Path("new.py")
    path.write_text(original + "new = 3\n")
    git("add", ".")
    path.write_text(original + "new = 3 # unstaged\n")
    git("commit", "-m", "clean index")
    git("add", ".")
    path.write_text(original + "new = 3\n")
    result = git("commit", "-m", "dirty index", check=False)
    assert result.returncode == 1
    assert "new.py:3: inline comment" in result.stderr
    assert "new.py:1:" not in result.stderr


def test_image_and_persistent_vm_install_the_same_executable_hook(tmp_path):
    assert "python3-pygments" in (GUEST / "stages/10-base.sh").read_text()
    finalize = (GUEST / "stages/90-finalize.sh").read_text()
    assert "install -m 0755 /root/pre-commit.py /etc/git-hooks/pre-commit" in finalize
    config = tmp_path / ".sandboxsh.json"
    config.write_text('{"name":"demo","dirs":["."]}')
    runner = KeyedRunner()
    Incus(runner).sync_pre_commit(load_config(config))
    script = runner.operations()[0][-1].replace("/etc/git-hooks", str(tmp_path / "hooks"))
    hook = tmp_path / "hooks/pre-commit"

    def sync():
        return subprocess.run(
            ["bash", "-c", script],
            input=runner.kwargs[0]["input_text"],
            capture_output=True,
            text=True,
            check=True,
        )

    sync()
    assert os.access(hook, os.X_OK)
    assert hook.read_bytes() == HOOK.read_bytes()
    hook.write_text("# Managed by sandboxsh\nold version\n")
    sync()
    assert hook.read_bytes() == HOOK.read_bytes()
    hook.write_text("custom hook\n")
    assert "leaving custom" in sync().stdout
    assert hook.read_text() == "custom hook\n"
