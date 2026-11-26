from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import BinaryIO

from .errors import CommandError, CommandTimeoutError


@dataclass(frozen=True)
class Result:
    stdout: str
    stderr: str
    returncode: int


class Runner:
    """Small subprocess seam used by the CLI and tests."""

    def run(
        self,
        command: Sequence[str],
        *,
        input_text: str | None = None,
        stdin: BinaryIO | None = None,
        check: bool = True,
        capture: bool = True,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> Result:
        args = [str(part) for part in command]
        try:
            completed = subprocess.run(
                args,
                input=input_text,
                stdin=stdin,
                text=True,
                capture_output=capture,
                check=False,
                env=env,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise CommandTimeoutError(args, exc.timeout) from exc
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if check and completed.returncode:
            raise CommandError(args, completed.returncode, stderr)
        return Result(stdout=stdout, stderr=stderr, returncode=completed.returncode)

    def exec(self, command: Sequence[str], *, env: Mapping[str, str] | None = None) -> None:
        """Replace sandboxsh with an interactive command."""
        import os

        args = [str(part) for part in command]
        os.execvpe(args[0], args, dict(env or os.environ))
