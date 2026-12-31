import os
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).parents[1]
INSTALLER = ROOT / "install-share-skills.sh"


def test_install_share_skills(tmp_path: Path) -> None:
    skills = tmp_path / "host skills"
    result = subprocess.run([INSTALLER, skills], check=True, capture_output=True, text=True)
    assert "needs the handoff skill" in result.stderr

    handoff = skills / "handoff" / "SKILL.md"
    handoff.parent.mkdir()
    handoff.write_text("Existing handoff instructions\n")
    result = subprocess.run([INSTALLER, skills], check=True, capture_output=True, text=True)
    assert not result.stderr
    assert handoff.read_text() == "Existing handoff instructions\n"
    for name in ("handoff2share", "load-shared-asset"):
        installed = skills / name / "SKILL.md"
        assert installed.read_bytes() == (ROOT / "skills" / name / "SKILL.md").read_bytes()
        assert installed.read_text().startswith(f"---\nname: {name}\n")
        assert list(installed.parent.iterdir()) == [installed]


def skill_command(name: str) -> str:
    """Exercise the command the agent actually gets from the skill."""
    skill = (ROOT / "skills" / name / "SKILL.md").read_text()
    return skill.split("```bash\n", 1)[1].split("```", 1)[0].strip()


def test_writer_distinguishes_the_writable_mount_from_the_shared_view(tmp_path: Path) -> None:
    mounts = tmp_path / "mountinfo"
    mounts.write_text(
        "1 0 0:1 / / rw - rootfs rootfs rw\n"
        "2 1 0:2 / /shared-assets ro - virtiofs shares ro\n"
        "3 2 0:3 / /shared-assets/acme rw - virtiofs acme rw\n"
    )
    command = shlex.split(skill_command("handoff2share"))
    result = subprocess.run(
        [*command, "--tab-file", mounts], check=True, capture_output=True, text=True
    )
    assert result.stdout.splitlines() == ["/shared-assets ro", "/shared-assets/acme rw"]

    mounts.write_text("1 0 0:1 / / rw - rootfs rootfs rw\n")
    missing = subprocess.run([*command, "--tab-file", mounts], capture_output=True, text=True)
    assert missing.returncode == 1
    assert not missing.stdout


def test_picker_orders_sandboxes_by_latest_handoff_only(tmp_path: Path) -> None:
    share = tmp_path / "shared-assets"
    for name, mtime in (
        ("other/HANDOFF.md", 10),
        ("api/handoff-recent.md", 30),
        ("api/handoff-z.md", 20),
        ("docs.site/CMFCore-161-handoff.md", 40),
        ("docs.site/notes.md", 50),
        ("empty/notes.md", 60),
        ("empty/subfolder/handoff-ignored.md", 70),
        ("handoff-no-sandbox.md", 80),
    ):
        path = share / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        os.utime(path, (mtime, mtime))
    (share / "alias").symlink_to(share / "api")
    (share / "api/handoff-link.md").symlink_to(share / "empty/notes.md")
    os.utime(share / "api", (100, 100))

    command = skill_command("load-shared-asset").replace("/shared-assets", "./shared-assets")
    result = subprocess.run(
        ["bash", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    rows = [line.split(maxsplit=2) for line in result.stdout.splitlines()]
    assert [(number, path) for number, _, path in rows] == [
        ("1", "docs.site/CMFCore-161-handoff.md"),
        ("2", "api/handoff-recent.md"),
        ("3", "other/HANDOFF.md"),
    ]
