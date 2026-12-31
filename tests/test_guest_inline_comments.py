import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fakes import KeyedRunner

from sandboxsh.config import load_config
from sandboxsh.incus import Incus

GUEST = Path(__file__).parents[1] / "guest"
CHECKER = GUEST / "inline-comments.py"
EXTENSION = GUEST / "sandboxsh-inline-comments.js"


@pytest.fixture
def checker(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    script = tmp_path / CHECKER.name
    script.write_text(
        CHECKER.read_text()
        .replace("/usr/bin/python3 -I", sys.executable)
        .replace("Path.home()", f"Path({str(tmp_path)!r})")
    )
    script.chmod(0o755)
    return script


def hook(checker, event="PreToolUse", **fields):
    payload = {"hook_event_name": event, "cwd": os.getcwd(), "session_id": "claude", **fields}
    result = subprocess.run([checker], text=True, input=json.dumps(payload), capture_output=True)
    assert result.returncode in (0, 2), result.stderr
    return result


@pytest.mark.parametrize(
    "name,source",
    [
        ("with spaces.py", '\nurl = "https://example.org"  # why\n'),
        ("main.ts", "let x = 1; // why\nlet y = /* note */ 2;\n"),
        ("run.sh", "#!/bin/bash\necho ok # why"),
        ("run", "#!/usr/bin/env python3\nx = 1 # why\n"),
        ("query.sql", "\nselect 1; -- why\n"),
        ("site.css", "\np { /* https://example.org */ color: red; /* why */ }\n"),
        ("site.ini", "\nport = 8080 # why\n"),
        ("site.ini", "\nport = 8080 ; why\n"),
        ("site.ini", "\nuse = egg:waitress#main # why\n"),
        ("run.sh", "\necho $name#main # why\n"),
        ("site.toml", "\nport = 8080# why\n"),
        ("module.py", "\nimport os  # noqa: F401 why\n"),
        ("module.py", "\nimport os  # noqa # why\n"),
        ("module.py", "\nimport os  # why # noqa: F401\n"),
    ],
)
def test_claude_blocks_write_before_disk_change_without_git(checker, name, source):
    result = hook(checker, tool_name="Write", tool_input={"file_path": name, "content": source})
    assert result.returncode == 2
    assert f"{name}:2: inline comment without a URL" in result.stderr
    assert not Path(name).exists()


@pytest.mark.parametrize(
    "name,source",
    [
        (
            "module.py",
            '# standalone\ntext = """example\nvalue # not a comment\n"""\nx = 1 # https://a.org',
        ),
        ("main.js", 'const path = "//file"; // see HTTP://example.org\n'),
        ("run.sh", '#!/bin/bash\necho "${value#prefix}" "$#"\n'),
        ("main.c", "#include <stdio.h>\nint x; /* see\n https://example.org */\n"),
        ("query.sql", "select 1; /* http://example.org */\n"),
        ("README.md", "```sh\ncommand # example\n```\n"),
        ("site.ini", "[server:main]\nuse = egg:waitress#main\npath = a;b\n"),
        ("site.ini", "use = egg:waitress#main # see https://example.org\n"),
        ("run.sh", "echo $name#main ; echo done\n"),
        ("Dockerfile", "ENV APP=waitress#main\n"),
        ("module.py", "import os  # noqa\nimport re  #noqa:F401\n"),
        ("module.py", "from a import *  # NOQA: F403, E501\nimport b  # noqa: E402 PLC0415\n"),
    ],
)
def test_claude_allows_urls_standalone_comments_and_literals(checker, name, source):
    result = hook(checker, tool_name="Write", tool_input={"file_path": name, "content": source})
    assert result.returncode == 0, result.stderr


def test_claude_checks_the_resulting_file_not_just_the_fragment(checker):
    path = Path("demo.py")
    path.write_text('legacy = 1 # existing\nx = "value"\ny = value\n')
    data = {
        "file_path": str(path.resolve()),
        "old_string": "value",
        "new_string": "value # no",
        "replace_all": True,
    }
    result = hook(checker, tool_name="Edit", tool_input=data)
    assert result.returncode == 2
    assert "demo.py:3:" in result.stderr
    assert "demo.py:2:" not in result.stderr
    assert "demo.py:1:" not in result.stderr
    data["new_string"] = "value # see https://example.org"
    assert hook(checker, tool_name="Edit", tool_input=data).returncode == 0


def git(*args):
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        capture_output=True,
        check=True,
    )


def test_stop_detects_new_shell_changes_without_flagging_dirty_or_committed_baseline(checker):
    git("init", "-q")
    path = Path("a.py")
    path.write_text("x = 1 # legacy\n")
    git("add", ".")
    git("commit", "-m", "existing")
    Path("dirty.py").write_text("x = 2 # unrelated\n")
    assert hook(checker, "UserPromptSubmit").returncode == 0
    # The Stop check only inspects files this session wrote. Simulate the Bash
    # call that modifies them so record() notes the time span.
    assert hook(checker, "PreToolUse", tool_name="Bash", tool_use_id="call-1").returncode == 0
    path.write_text("x = 1 # legacy\ny = 2 # new\n")
    git("commit", "-am", "made during request")
    Path("new.js").write_text("var x; // new\n")
    assert hook(checker, "PostToolUse", tool_name="Bash", tool_use_id="call-1").returncode == 0
    result = hook(checker, "Stop")
    assert result.returncode == 2
    assert "a.py:2:" in result.stderr and "new.js:1:" in result.stderr
    assert "a.py:1:" not in result.stderr and "dirty.py" not in result.stderr
    assert hook(checker, "Stop").returncode == 0
    assert hook(checker, "UserPromptSubmit").returncode == 0
    Path("other.py").write_text("x = 3 # no\n")
    assert hook(checker, "Stop", stop_hook_active=True).returncode == 0


def test_pi_extension_blocks_writes_and_batched_edits_and_requests_one_correction(checker):
    git("init", "-q")
    Path("demo.py").write_text("x = 1 # existing\ny = 2\nz = 3\n")
    extension = checker.with_suffix(".mjs")
    extension.write_text(
        EXTENSION.read_text().replace("/opt/sandboxsh/comments/inline-comments.py", str(checker))
    )
    program = r"""
import assert from 'node:assert/strict';
import { writeFileSync } from 'node:fs';
const handlers = {};
const ctx = { cwd: process.cwd(), sessionManager: { getSessionId: () => 'test' } };
const {default: load} = await import(process.argv[1]);
load({on: (name, callback) => handlers[name] = callback});
const call = (toolName, input) => handlers.tool_call({toolName, input}, ctx);
const bashCall = (toolCallId) => handlers.tool_call({toolName: 'bash', input: {}, toolCallId}, ctx);
const bashResult = (toolCallId) => handlers.tool_result({toolName: 'bash', toolCallId}, ctx);
await handlers.before_agent_start({}, ctx);
assert.equal(await call('read', {}), undefined);
assert.equal((await call('write', {path: 'x.js', content: 'a(); // no'})).block, true);
assert.equal(await call('write', {path: 'x.js', content: 'a(); // https://a.org'}), undefined);
const edits = [{oldText: 'y = 2', newText: 'z = 3'}, {oldText: 'z = 3', newText: 'v = 4 # no'}];
const rejected = await call('edit', {path: '@demo.py', edits});
assert.equal(rejected.block, true);
assert.match(rejected.reason, /demo.py:3:/);
edits[1].newText = 'v = 4';
assert.equal(await call('edit', {path: 'demo.py', edits}), undefined);
// The settle check only inspects files written during recorded tool calls.
await bashCall('call-1');
writeFileSync('generated.py', 'x = 1 # no');
await bashResult('call-1');
const result = await handlers.agent_before_settle({entries: ['other']}, ctx);
assert.equal(result.continue, true);
assert.equal(result.entries[0], 'other');
assert.match(result.entries[1].content, /generated.py:1:/);
assert.equal(await handlers.agent_before_settle({entries: []}, ctx), undefined);
"""
    subprocess.run(["node", "--input-type=module", "-e", program, str(extension)], check=True)


@pytest.mark.parametrize("shared", [False, True])
def test_sync_installs_both_harnesses_idempotently_without_replacing_user_hooks(tmp_path, shared):
    finalize = (GUEST / "stages/90-finalize.sh").read_text()
    assert "python3-pygments" in (GUEST / "stages/10-base.sh").read_text()
    assert "/etc/git-hooks/pre-commit" not in finalize
    assert (
        "/opt/sandboxsh/comments/inline-comments-init.sh" in (GUEST / "agent-init.sh").read_text()
    )
    home = tmp_path / "dev"
    home.mkdir()
    if shared:
        for agent in ("pi", "claude"):
            target = tmp_path / agent
            target.mkdir()
            (home / f".{agent}").symlink_to(target)
    settings = home / ".claude/settings.json"
    settings.parent.mkdir(exist_ok=True)
    existing = {"hooks": [{"type": "command", "command": "custom"}]}
    settings.write_text(json.dumps({"model": "custom", "hooks": {"Stop": [existing]}}))
    config = tmp_path / ".sandboxsh.json"
    config.write_text('{"name":"demo","dirs":["."]}')
    runner = KeyedRunner()
    Incus(runner).sync_comment_check(load_config(config))
    operation = runner.operations()[0]
    bundle = json.loads(runner.kwargs[0]["input_text"])
    assert all(f"/root/{name}" in finalize for name in bundle)
    directory = tmp_path / "installed"
    legacy = tmp_path / "pre-commit"
    legacy.write_text("my hook")
    script = (
        operation[5]
        .replace("/opt/sandboxsh/comments", str(directory))
        .replace("/etc/git-hooks/pre-commit", str(legacy))
        .replace("runuser -u dev -- ", "")
    )
    installer = "inline-comments-init.sh"
    bundle[installer] = (
        bundle[installer]
        .replace("$HOME", str(home))
        .replace("/opt/sandboxsh/comments", str(directory))
    )
    for _ in range(2):
        subprocess.run(
            ["bash", "-c", script, *operation[6:]], input=json.dumps(bundle), text=True, check=True
        )
    assert legacy.read_text() == "my hook"
    assert (home / ".pi/agent/extensions" / EXTENSION.name).read_text() == EXTENSION.read_text()
    assert os.access(directory / CHECKER.name, os.X_OK)
    result = json.loads(settings.read_text())
    assert result["model"] == "custom"
    assert result["hooks"]["Stop"][0] == existing
    assert result["hooks"]["PreToolUse"][0]["matcher"] == "^(Write|Edit|MultiEdit)$"
    # PreToolUse has separate groups per matcher; each must register the checker once.
    for group in result["hooks"]["PreToolUse"]:
        commands = [h["command"] for h in group["hooks"]]
        assert commands.count(str(directory / CHECKER.name)) == 1
    matchers = {g["matcher"] for g in result["hooks"]["PreToolUse"] if g.get("matcher")}
    assert "^(Write|Edit|MultiEdit)$" in matchers
    assert "^Bash$" in matchers
    # Bash result hooks are registered once each.
    for event in ("PostToolUse", "PostToolUseFailure"):
        groups = [g for g in result["hooks"].get(event, []) if g.get("matcher") == "^Bash$"]
        assert len(groups) == 1
        commands = [h["command"] for h in groups[0]["hooks"]]
        assert commands.count(str(directory / CHECKER.name)) == 1
    for event in ("UserPromptSubmit", "Stop"):
        commands = [h["command"] for group in result["hooks"][event] for h in group["hooks"]]
        assert commands.count(str(directory / CHECKER.name)) == 1
