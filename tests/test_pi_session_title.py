import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
GUEST = ROOT / "guest"


def test_title_install_upgrades_footer_once(tmp_path: Path) -> None:
    agent = tmp_path / "Pi agent"
    extensions = agent / "extensions"
    extensions.mkdir(parents=True)
    installed = extensions / "session-summary.ts"
    installed.write_text("// old footer\n")
    for _ in range(2):
        subprocess.run(
            [ROOT / "install-pi-session-title.sh"],
            env={**os.environ, "PI_CODING_AGENT_DIR": str(agent)},
            cwd=tmp_path,
            check=True,
        )
    assert installed.read_bytes() == (GUEST / "session-summary.js").read_bytes()
    assert (extensions / "session-summary.ts.~1~").read_text() == "// old footer\n"
    assert len(list(extensions.iterdir())) == 2


def test_guest_boot_installs_same_title_extension() -> None:
    assert "/root/session-summary.js /opt/sandboxsh/pi/" in (
        GUEST / "stages/90-finalize.sh"
    ).read_text()
    init = (GUEST / "agent-init.sh").read_text()
    assert "/opt/sandboxsh/pi/session-summary.js" in init
    assert '"$HOME_DEV/.pi/agent/extensions/session-summary.ts"' in init


@pytest.mark.skipif(shutil.which("pi") is None, reason="Pi CLI is required")
def test_title_with_pi_renderers(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "pi", "--offline", "--no-session", "--no-approve", "--no-extensions",
            "--no-skills", "--no-prompt-templates", "--no-themes", "--no-context-files", "--no-mcp",
            "--extension", ROOT / "tests/pi-session-title.js", "--print", "/check-title",
        ],
        env={**os.environ, "PI_CODING_AGENT_DIR": str(tmp_path), "PI_TELEMETRY": "0"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "Session title checks passed" in result.stdout + result.stderr, result.stderr
