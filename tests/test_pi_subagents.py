import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def test_image_installs_subagents_with_pi_15_background_runner_support() -> None:
    stage = (ROOT / "guest/stages/50-agents.sh").read_text()
    assert "pi install npm:pi-subagents@^0.86.0\n" in stage


def test_installed_subagents_resolve_managed_pi_background_dependencies() -> None:
    agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
    subagents = Path(
        os.environ.get("PI_SUBAGENTS_DIR", agent_dir / "npm/node_modules/pi-subagents")
    )
    aliases = subagents / "src/runs/background/runner-aliases.js"
    version_file = agent_dir / "install/current-version"
    if shutil.which("node") is None or not aliases.is_file() or not version_file.is_file():
        pytest.skip("Managed Pi, pi-subagents and Node.js are required")
    pi_root = (
        agent_dir
        / "install/releases"
        / version_file.read_text().strip()
        / "node_modules/@earendil-works/pi-coding-agent"
    )
    result = subprocess.run(
        ["node", "--input-type=module"],
        input=(
            'import assert from "node:assert/strict";\n'
            f"import {{ resolveHostPeerAliases }} from {json.dumps(aliases.resolve().as_uri())};\n"
            f"const result = resolveHostPeerAliases({json.dumps(str(pi_root))});\n"
            "assert.deepEqual(result.missing, []);\n"
            'for (const name of ["@earendil-works/pi-agent-core", '
            '"@earendil-works/pi-coding-agent", "@earendil-works/pi-ai"]) {\n'
            '  assert.ok(result.aliases[name], `Missing host alias: ${name}`);\n'
            "}\n"
        ),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
