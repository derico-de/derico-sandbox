#!/usr/bin/python3 -I
# Managed by sandboxsh
"""Reject inline comments without a URL in staged code."""

import os
import re
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

if not find_spec("pygments") and os.geteuid() != 0:
    # Images predating python3-pygments already ship it in the dev user's pytest tool.
    tools = Path.home() / ".local/share/uv/tools/pytest/lib"
    sys.path.extend(map(str, tools.glob("python*/site-packages")))

try:
    from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
    from pygments.token import Comment
    from pygments.util import ClassNotFound, shebang_matches
except ImportError:
    sys.exit("sandboxsh: inline comment check requires python3-pygments in this VM.")

URL = re.compile(r"\bhttps?://[\w\[]", re.IGNORECASE)
HUNK = re.compile(rb"^@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def git(*args):
    return subprocess.check_output(["git", *args])


def staged_files():
    raw = git(
        "diff",
        "--cached",
        "--raw",
        "--no-abbrev",
        "-z",
        "--find-renames",
        "--diff-filter=AMRT",
        "--no-ext-diff",
        "--no-textconv",
    )
    fields = iter(raw.rstrip(b"\0").split(b"\0"))
    for header in fields:
        if not header:
            continue
        before, after, old, new, status = header.split()
        path = next(fields)
        if status.startswith(b"R"):
            path = next(fields)
        if after.startswith(b"100") and old != new:
            yield os.fsdecode(path), old if before.startswith(b":100") else None, new


def added_lines(old, new):
    patch = git(
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--text",
        "--unified=0",
        "--inter-hunk-context=0",
        old,
        new,
    )
    lines = set()
    for start, count in HUNK.findall(patch):
        lines.update(range(int(start), int(start) + int(count or 1)))
    return lines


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


def inline_comments(lexer, source):
    line = 1
    code = set()
    comments = set()
    for kind, text in tokens(lexer, source):
        if kind in Comment and kind not in Comment.Preproc and kind not in Comment.PreprocFile:
            if not URL.search(text):
                comments.add(line)
                comments.add(line + text.rstrip("\n").count("\n"))
        elif text.strip():
            code.update(line + i for i, part in enumerate(text.split("\n")) if part.strip())
        line += text.count("\n")
    return code & comments


def violations(path, old, new):
    suffix = Path(path).suffix.lower()
    if suffix in {".md", ".markdown", ".rst", ".txt"}:
        return set()
    try:
        lexer = get_lexer_for_filename(path, stripnl=False)
    except ClassNotFound:
        if suffix:
            return set()
        lexer = None

    source = git("cat-file", "blob", new)
    if b"\0" in source:
        return set()
    text = source.decode("utf-8", errors="replace")
    if lexer is None:
        for pattern, name in [
            (r"python[\d.]*", "python"),
            (r"(ba|da|z|k)?sh", "bash"),
            ("node(js)?", "javascript"),
            ("ruby", "ruby"),
        ]:
            if shebang_matches(text, pattern):
                lexer = get_lexer_by_name(name, stripnl=False)
                break
        else:
            return set()
    lines = inline_comments(lexer, text)
    return lines & added_lines(old, new) if lines and old else lines


def main():
    rejected = False
    for path, old, new in staged_files():
        for line in sorted(violations(path, old, new)):
            print(f"{path}:{line}: inline comment without a URL", file=sys.stderr)
            rejected = True
    if rejected:
        sys.exit("sandboxsh: remove the comment, put it on its own line, or cite an HTTP(S) URL.")


if __name__ == "__main__":
    main()
