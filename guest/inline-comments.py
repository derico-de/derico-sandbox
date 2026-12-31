#!/usr/bin/python3 -I
"""Shared Pi and Claude Code tool gate and end-of-turn check."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from importlib.util import find_spec
from itertools import islice
from pathlib import Path

WRITE_TOOLS = {"write", "edit", "Write", "Edit", "MultiEdit"}
SHELL_TOOLS = {"bash", "Bash"}


def is_gate(event):
    """Whether a failure blocks the tool call. Shell calls are recorded, never blocked."""
    return event["hook_event_name"] == "PreToolUse" and event.get("tool_name") not in SHELL_TOOLS


if not find_spec("pygments") and os.geteuid() != 0:
    tools = Path.home() / ".local/share/uv/tools/pytest/lib"
    sys.path.extend(map(str, tools.glob("python*/site-packages")))

try:
    from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
    from pygments.token import Comment
    from pygments.util import ClassNotFound, shebang_matches
except ImportError:
    print("sandboxsh: inline comment check requires python3-pygments in this VM.", file=sys.stderr)
    sys.exit(2 if is_gate(json.load(sys.stdin)) else 1)


URL = re.compile(r"\bhttps?://[\w\[]", re.IGNORECASE)
# Linters only honour noqa directives on the line they apply to. Added prose is still a comment.
NOQA = re.compile(r"#\s*noqa(?::\s*[A-Z]+\d+(?:[,\s]+[A-Z]+\d+)*)?", re.IGNORECASE)
# These lexers also report markers inside values, e.g. "use = egg:waitress#main".
SPACED_MARKERS = {
    "INI": re.compile(r"\s[#;]"),
    "Bash": re.compile(r"\s#"),
    "Docker": re.compile(r"\s#"),
}


def tokens(lexer, source):
    """Some lexers (e.g. Rust and SQL) split a single block comment into tokens."""
    block = []
    for kind, text in lexer.get_tokens(source):
        if kind in Comment.Multiline and (block or text.startswith("/*")):
            block.append(text)
            if text.endswith("*/"):
                yield kind, "".join(block)
                block.clear()
        else:
            yield kind, text
    if block:
        yield Comment.Multiline, "".join(block)


def comment_text(lexer, text, previous):
    """Return the comment in a token, or "" if its marker belongs to a value.

    INI, shell and Docker comments need whitespace before the marker. For
    example, "#main # why" after "egg:waitress" contains only the comment "# why".
    """
    marker = SPACED_MARKERS.get(lexer.name)
    if not marker or not previous.strip():
        return text
    match = marker.search(text)
    return text[match.start() :] if match else ""


def inline_comments(lexer, source):
    line = 1
    code = set()
    comments = set()
    previous = ""
    for kind, text in tokens(lexer, source):
        if kind in Comment and kind not in Comment.Preproc and kind not in Comment.PreprocFile:
            comment = comment_text(lexer, text, previous)
            allowed = URL.search(comment) or NOQA.fullmatch(comment.strip())
            if comment and not allowed:
                comments.add(line)
                comments.add(line + text.rstrip("\n").count("\n"))
        elif text.strip():
            code.update(line + i for i, part in enumerate(text.split("\n")) if part.strip())
        line += text.count("\n")
        previous = text[-1:] or previous
    return code & comments


def lexer_for(path, text):
    if path.suffix.lower() in {".md", ".markdown", ".rst", ".txt"}:
        return None
    try:
        return get_lexer_for_filename(str(path), stripnl=False)
    except ClassNotFound:
        if not path.suffix and text.startswith("#!"):
            for pattern, name in [
                (r"python[\d.]*", "python"),
                (r"(ba|da|z|k)?sh", "bash"),
                ("node(js)?", "javascript"),
                ("ruby", "ruby"),
            ]:
                if shebang_matches(text, pattern):
                    return get_lexer_by_name(name, stripnl=False)
    return None


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def findings(path, text):
    """Fingerprint offending lines, not their positions or the rest of the file."""
    lexer = lexer_for(path, text)
    if not lexer or "\0" in text:
        return {}
    lines = text.split("\n")
    return {n: digest(lines[n - 1]) for n in sorted(inline_comments(lexer, text))}


def introduced(path, text, previous):
    allowed = Counter(previous)
    for line, fingerprint in findings(path, text).items():
        if allowed[fingerprint]:
            allowed[fingerprint] -= 1
        else:
            yield f"{path}:{line}: inline comment without a URL"


def proposed(tool, data, original):
    if tool.lower() == "write":
        return data["content"].replace("\r\n", "\n")
    edits = data.get("edits", [data])
    if tool == "edit":
        replacements = []
        for edit in edits:
            old = edit["oldText"].replace("\r\n", "\n")
            if not old or original.count(old) != 1:
                raise ValueError("Use unique, exact oldText for each edit.")
            start = original.index(old)
            replacements.append((start, start + len(old), edit["newText"].replace("\r\n", "\n")))
        for start, end, new in sorted(replacements, reverse=True):
            original = original[:start] + new + original[end:]
    else:
        for edit in edits:
            old = edit["old_string"].replace("\r\n", "\n")
            new = edit["new_string"].replace("\r\n", "\n")
            if not old:
                original = new
            elif old not in original:
                raise ValueError("Use exact old_string for this edit.")
            else:
                original = original.replace(old, new, -1 if edit.get("replace_all") else 1)
    return original


def written_path(event):
    data = event["tool_input"]
    name = data["path"].removeprefix("@") if event["tool_name"].islower() else data["file_path"]
    return Path(name).expanduser()


def state_file(event):
    return Path.home() / ".cache/sandboxsh/comments" / digest(event["session_id"])


def file_time(root):
    """The current time as the checkout's disk sees it, which may be the host's clock."""
    git_dir = Path(root, ".git")
    with tempfile.TemporaryFile(dir=git_dir if git_dir.is_dir() else root) as probe:
        return os.fstat(probe.fileno()).st_ctime_ns


def record(event):
    """Note what this session writes: the file of a write tool, the time span of a shell call."""
    state = state_file(event)
    if not state.exists():
        return
    if event["tool_name"] in WRITE_TOOLS:
        entry = {"file": os.path.realpath(written_path(event))}
    else:
        root = json.loads(state.read_text())[0]
        entry = {event["hook_event_name"]: event["tool_use_id"], "at": file_time(root)}
    with state.with_suffix(".edits").open("a") as edits:
        edits.write(json.dumps(entry) + "\n")


def written_by_session(edits):
    """Whether this session wrote a path, going by what `record` noted."""
    files, started, spans = set(), {}, []
    for line in edits.read_text().splitlines() if edits.exists() else ():
        entry = json.loads(line)
        if "file" in entry:
            files.add(entry["file"])
        elif "PreToolUse" in entry:
            started[entry["PreToolUse"]] = entry["at"]
        else:
            # A call that another hook refused never ran, and has a start but no end.
            call = entry.get("PostToolUse") or entry.get("PostToolUseFailure")
            if call in started:
                spans.append((started.pop(call), entry["at"]))

    def written(path):
        changed = path.stat().st_ctime_ns
        return os.path.realpath(path) in files or any(a <= changed <= b for a, b in spans)

    return written


def check_tool(event):
    tool = event["tool_name"]
    if tool not in WRITE_TOOLS:
        return
    data = event["tool_input"]
    path = written_path(event)
    if path.exists() and not path.is_file():
        raise ValueError("Not a regular file.")
    if path.suffix and not lexer_for(path, ""):
        return
    original = path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""
    updated = proposed(tool, data, original)
    yield from introduced(path, updated, findings(path, original).values())


def git(*args):
    return subprocess.check_output(
        ["git", "-c", "core.fsmonitor=false", *args],
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        timeout=10,
    )


def changed_files(base, wanted=lambda path: True):
    if base:
        tracked = git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", base, "--")
    else:
        tracked = git("ls-files", "--cached", "-z")
    others = git("ls-files", "--others", "--exclude-standard", "-z")
    for name in sorted(set((tracked + others).split(b"\0")) - {b""}):
        path = Path(os.fsdecode(name))
        if path.parts[0] == "var" or path.is_symlink() or not path.is_file():
            continue
        if path.suffix and not lexer_for(path, ""):
            continue
        if not wanted(path):
            continue
        yield path, path.read_text(encoding="utf-8-sig", errors="replace")


def check_turn(event):
    """Catch shell-generated edits, even if committed before the agent finishes."""
    state = state_file(event)
    edits = state.with_suffix(".edits")
    if event["hook_event_name"] == "UserPromptSubmit":
        state.unlink(missing_ok=True)
        edits.unlink(missing_ok=True)
        try:
            root = os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))
        except subprocess.CalledProcessError:
            return
        os.chdir(root)
        try:
            base = git("rev-parse", "--verify", "HEAD").decode().strip()
        except subprocess.CalledProcessError:
            base = None
        dirty = {
            str(path): list(findings(path, text).values()) for path, text in changed_files(base)
        }
        state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        state.write_text(json.dumps([root, base, dirty]))
    elif state.exists():
        root, base, dirty = json.loads(state.read_text())
        state.unlink()
        written = written_by_session(edits)
        edits.unlink(missing_ok=True)
        if event.get("stop_hook_active"):
            return
        os.chdir(root)
        for path, text in changed_files(base, written):
            previous = dirty.get(str(path))
            if previous is None and base:
                try:
                    old = git("cat-file", "blob", f"{base}:{path}")
                except subprocess.CalledProcessError:
                    old = b""
                previous = findings(path, old.decode("utf-8-sig", errors="replace")).values()
            yield from introduced(path, text, previous or ())


def main():
    event = json.load(sys.stdin)
    tool = event.get("tool_name")
    gate = is_gate(event)
    try:
        os.chdir(event["cwd"])
        if tool in SHELL_TOOLS:
            record(event)
            return
        errors = check_tool(event) if gate else check_turn(event)
        messages = list(islice(errors, 25))
        # The content passed, so a failure to record it must not block the tool.
        gate = gate and bool(messages)
        if tool in WRITE_TOOLS and not messages:
            record(event)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"sandboxsh: could not check inline comments: {error}", file=sys.stderr)
        sys.exit(2 if gate else 1)
    if not messages:
        return
    print(*messages, sep="\n", file=sys.stderr)
    print(
        "sandboxsh: remove the comment, put it on its own line, or cite an HTTP(S) URL.",
        file=sys.stderr,
    )
    sys.exit(2)


if __name__ == "__main__":
    main()
