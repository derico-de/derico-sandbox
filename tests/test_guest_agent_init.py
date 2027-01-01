import json
import shutil
import subprocess
from pathlib import Path

import pytest


def link_host_instructions_function() -> str:
    agent_init = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()
    start = agent_init.index("link_host_instructions() {")
    end = agent_init.index("\n}\n", start) + len("\n}\n")
    return agent_init[start:end]


def run_link(tmp_path: Path, host_instructions: Path, target: Path) -> None:
    script = tmp_path / "link.sh"
    script.write_text(
        "set -eu\n"
        # The guest runs this as root; the test only cares about the links.
        "chown() { :; }\n"
        f'host_instructions="{host_instructions}"\n'
        f"{link_host_instructions_function()}"
        f'link_host_instructions "{target}"\n'
    )
    subprocess.run(["sh", str(script)], check=True, capture_output=True, text=True)


def test_host_agents_md_is_linked_into_an_agent_configuration(tmp_path: Path) -> None:
    host = tmp_path / "host-instructions" / "AGENTS.md"
    host.parent.mkdir()
    host.write_text("# rules\n")
    target = tmp_path / "home" / ".claude" / "CLAUDE.md"
    target.parent.mkdir(parents=True)

    run_link(tmp_path, host, target)

    assert target.is_symlink()
    assert target.read_text() == "# rules\n"


def test_a_file_written_inside_the_sandbox_keeps_priority(tmp_path: Path) -> None:
    host = tmp_path / "host-instructions" / "AGENTS.md"
    host.parent.mkdir()
    host.write_text("# host\n")
    target = tmp_path / "home" / ".agents" / "AGENTS.md"
    target.parent.mkdir(parents=True)
    target.write_text("# sandbox\n")

    run_link(tmp_path, host, target)

    assert not target.is_symlink()
    assert target.read_text() == "# sandbox\n"


def test_a_link_to_a_removed_host_file_is_cleaned_up(tmp_path: Path) -> None:
    host = tmp_path / "host-instructions" / "AGENTS.md"
    target = tmp_path / "home" / ".agents" / "AGENTS.md"
    target.parent.mkdir(parents=True)
    target.symlink_to(host)

    run_link(tmp_path, host, target)

    assert not target.exists()
    assert not target.is_symlink()


def test_an_unrelated_link_survives_a_missing_host_file(tmp_path: Path) -> None:
    host = tmp_path / "host-instructions" / "AGENTS.md"
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("# other\n")
    target = tmp_path / "home" / ".agents" / "AGENTS.md"
    target.parent.mkdir(parents=True)
    target.symlink_to(elsewhere)

    run_link(tmp_path, host, target)

    assert target.is_symlink()
    assert target.read_text() == "# other\n"


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required in the guest")
@pytest.mark.parametrize(
    "existing",
    [
        {},
        {"autoCompactEnabled": False, "autoCompactWindow": 1_000_000},
        {"autoCompactEnabled": True, "autoCompactWindow": 160_000},
        {"autoCompactEnabled": True, "autoCompactWindow": 260_000},
        {"model": "claude-fable-5-1[1m]", "autoCompactWindow": 260_000},
        {"env": {"CUSTOM": "kept"}, "statusLine": {"type": "command", "command": "custom"}},
    ],
)
def test_claude_compaction_uses_defaults_without_losing_settings(
    existing: dict,
) -> None:
    source = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()
    marker = "printf '%s' \"$existing\" | jq --arg statusline \"$statusline\" '\n"
    settings_filter = source.split(marker, 1)[1].split("' > \"$tmp\"", 1)[0]

    for _ in range(2):
        result = subprocess.run(
            ["jq", "--arg", "statusline", "/agent-creds/claude/statusline.sh", settings_filter],
            input=json.dumps(existing),
            capture_output=True,
            text=True,
            check=True,
        )
        written = json.loads(result.stdout)
        assert "autoCompactEnabled" not in written
        assert "autoCompactWindow" not in written
        assert written.get("model") == existing.get("model")
        assert written.get("env") == existing.get("env")
        assert written["statusLine"] == existing.get(
            "statusLine", {"type": "command", "command": "/agent-creds/claude/statusline.sh"}
        )
        assert written["permissions"]["defaultMode"] == "bypassPermissions"
        assert written["sandbox"] == {"enabled": False, "failIfUnavailable": False}
        existing = written


def agent_init_function(name: str) -> str:
    agent_init = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()
    start = agent_init.index(f"{name}() {{")
    end = agent_init.index("\n}\n", start) + len("\n}\n")
    return agent_init[start:end]


def run_link_skills(tmp_path: Path, roots: list[Path], target_dir: Path) -> None:
    script = tmp_path / "link-skills.sh"
    root_args = " ".join(f'"{root}"' for root in roots)
    calls = "".join(f'link_skills "{root}" "{target_dir}"\n' for root in roots)
    script.write_text(
        "set -eu\n"
        # The guest runs this as root; the test only cares about the links.
        'install() { mkdir -p "${@: -1}"; }\n'
        "chown() { :; }\n"
        f"{agent_init_function('clean_skill_links')}"
        f"{agent_init_function('link_skills')}"
        f'clean_skill_links "{target_dir}" {root_args}\n'
        f"{calls}"
    )
    subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)


def make_skill(root: Path, source: str, name: str) -> Path:
    skill = root / source / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n")
    return skill


def test_skills_from_the_host_and_the_image_are_linked_into_one_directory(
    tmp_path: Path,
) -> None:
    host = tmp_path / "host-skills"
    image = tmp_path / "image-skills"
    make_skill(host, "claude", "grilling")
    make_skill(image, "pstack", "unslop")
    make_skill(image, "pstack", "bro")
    target_dir = tmp_path / "home" / ".claude" / "skills"

    run_link_skills(tmp_path, [host, image], target_dir)

    assert sorted(path.name for path in target_dir.iterdir()) == ["bro", "grilling", "unslop"]
    assert (target_dir / "unslop").is_symlink()
    assert (target_dir / "unslop" / "SKILL.md").read_text() == "---\nname: unslop\n---\n"


def test_ui_demo_image_skill_is_linked_into_claude_and_pi(tmp_path: Path) -> None:
    image = tmp_path / "image-skills"
    skill = make_skill(image, "ecc", "ui-demo")

    for relative_dir in (".claude/skills", ".agents/skills"):
        target_dir = tmp_path / "home" / relative_dir
        run_link_skills(tmp_path, [image], target_dir)
        assert (target_dir / "ui-demo").readlink() == skill


def test_a_skill_installed_inside_the_sandbox_keeps_priority(tmp_path: Path) -> None:
    image = tmp_path / "image-skills"
    make_skill(image, "pstack", "unslop")
    target_dir = tmp_path / "home" / ".claude" / "skills"
    own = target_dir / "unslop"
    own.mkdir(parents=True)
    (own / "SKILL.md").write_text("mine\n")

    run_link_skills(tmp_path, [image], target_dir)

    assert not own.is_symlink()
    assert (own / "SKILL.md").read_text() == "mine\n"


def test_a_host_skill_wins_over_an_image_skill_of_the_same_name(tmp_path: Path) -> None:
    host = tmp_path / "host-skills"
    image = tmp_path / "image-skills"
    host_skill = make_skill(host, "agents", "unslop")
    make_skill(image, "pstack", "unslop")
    target_dir = tmp_path / "home" / ".agents" / "skills"

    # agent-init links the host root first, exactly as ordered here.
    run_link_skills(tmp_path, [host, image], target_dir)

    assert (target_dir / "unslop").readlink() == host_skill


def test_a_stale_image_skill_link_can_be_replaced_by_a_host_skill(tmp_path: Path) -> None:
    host = tmp_path / "host-skills"
    image = tmp_path / "image-skills"
    host_skill = make_skill(host, "agents", "closeout")
    target_dir = tmp_path / "home" / ".agents" / "skills"
    target_dir.mkdir(parents=True)
    (target_dir / "closeout").symlink_to(image / "pstack" / "closeout")

    run_link_skills(tmp_path, [host, image], target_dir)

    assert (target_dir / "closeout").readlink() == host_skill


def test_a_link_to_a_removed_skill_is_cleaned_up(tmp_path: Path) -> None:
    image = tmp_path / "image-skills"
    make_skill(image, "pstack", "bro")
    target_dir = tmp_path / "home" / ".vibe" / "skills"
    target_dir.mkdir(parents=True)
    (target_dir / "unslop").symlink_to(image / "pstack" / "unslop")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (target_dir / "other").symlink_to(elsewhere)
    (target_dir / "other-missing").symlink_to(tmp_path / "missing")

    run_link_skills(tmp_path, [image], target_dir)

    assert not (target_dir / "unslop").is_symlink()
    assert (target_dir / "bro").is_symlink()
    # Valid and dangling links outside the managed roots are left alone.
    assert (target_dir / "other").is_symlink()
    assert (target_dir / "other-missing").is_symlink()


def register_chrome_devtools_mcp_function() -> str:
    agent_init = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()
    start = agent_init.index("register_chrome_devtools_mcp() {")
    end = agent_init.index("\n}\n", start) + len("\n}\n")
    return agent_init[start:end]


def run_register(tmp_path: Path, config: Path, *, browser: bool = True) -> None:
    script = tmp_path / "register.sh"
    stubs = (
        # `command -v` finds shell functions, so these stand in for the binaries
        # the golden image installs.
        "chrome-devtools-mcp() { :; }\ngoogle-chrome() { :; }\n"
        if browser
        else "PATH=/nonexistent\n"
    )
    script.write_text(
        "set -eu\n"
        # The guest runs this as root; the test only cares about the JSON.
        'install() { while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; }\n'
        f"{stubs}"
        f"{register_chrome_devtools_mcp_function()}"
        f'register_chrome_devtools_mcp "{config}"\n'
    )
    subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)


needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required in the guest")


def configure_pi_package_manager_function() -> str:
    agent_init = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()
    start = agent_init.index("configure_pi_package_manager() {")
    end = agent_init.index("\n}\n", start) + len("\n}\n")
    return agent_init[start:end]


@needs_jq
def test_pi_uses_pnpm_without_discarding_existing_settings(tmp_path: Path) -> None:
    settings = tmp_path / ".pi" / "agent" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"theme": "dark", "npmCommand": ["npm"]}))
    script = tmp_path / "configure-pi.sh"
    script.write_text(
        "set -eu\n"
        "install() {\n"
        '  if [ "$1" = "-d" ]; then mkdir -p "${@: -1}"; return; fi\n'
        '  while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"\n'
        "}\n"
        f"{configure_pi_package_manager_function()}"
        f'configure_pi_package_manager "{settings}"\n'
    )

    subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)

    written = json.loads(settings.read_text())
    assert written["npmCommand"] == ["pnpm"]
    assert written["theme"] == "dark"


@needs_jq
@pytest.mark.parametrize("package", ["remote-pi", "@janvitos/pi-better-prompt"])
@pytest.mark.parametrize("declaration", ["missing", "unrelated", "plain", "pinned", "filtered"])
@pytest.mark.parametrize("installed", [True, False])
def test_pi_package_is_registered_only_when_seeded_without_replacing_custom_settings(
    tmp_path: Path, package: str, declaration: str, installed: bool
) -> None:
    source = f"npm:{package}"
    packages = {
        "missing": [],
        "unrelated": ["npm:pi-subagents", f"{source}-extra"],
        "plain": [source],
        "pinned": [f"{source}@0.7.0"],
        "filtered": [{"source": f"{source}@0.7.0", "extensions": []}],
    }[declaration]
    settings = tmp_path / "settings.json"
    existing = {"theme": "dark", "packages": packages} if packages else {"theme": "dark"}
    settings.write_text(json.dumps(existing))
    package_dir = tmp_path / "node_modules" / package
    if installed:
        package_dir.mkdir(parents=True)
        (package_dir / "package.json").write_text(json.dumps({"name": package}))
    script = tmp_path / "configure-pi-package.sh"
    script.write_text(
        "set -eu\n"
        'install() { while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; }\n'
        f"{agent_init_function('configure_pi_seeded_package')}"
        f'configure_pi_seeded_package "{settings}" "{package_dir}" "{source}"\n'
    )

    for _ in range(2):
        subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)

    expected = dict(existing)
    if installed and declaration in {"missing", "unrelated"}:
        expected["packages"] = [*packages, source]
    assert json.loads(settings.read_text()) == expected


@pytest.mark.parametrize("package", ["remote-pi", "@janvitos/pi-better-prompt"])
def test_seeded_pi_packages_are_registered_at_boot(package: str) -> None:
    source = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()

    assert (
        'configure_pi_seeded_package "$HOME_DEV/.pi/agent/settings.json" \\\n'
        f'    "$HOME_DEV/.pi/agent/npm/node_modules/{package}" "npm:{package}"'
    ) in source


def run_configure_pi_package_filters(tmp_path: Path, settings: Path) -> None:
    script = tmp_path / "configure-pi-filters.sh"
    script.write_text(
        "set -eu\n"
        'install() { while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; }\n'
        f"{agent_init_function('configure_pi_package_filters')}"
        f'configure_pi_package_filters "{settings}"\n'
    )
    subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)


@needs_jq
def test_the_sideshow_package_loads_without_its_bundled_skill(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps({"theme": "dark", "packages": ["npm:pi-subagents", "npm:sideshow"]})
    )

    run_configure_pi_package_filters(tmp_path, settings)

    written = json.loads(settings.read_text())
    assert written["packages"] == [
        "npm:pi-subagents",
        {"source": "npm:sideshow", "skills": ["skills/**", "!skills/sideshow/**"]},
    ]
    assert written["theme"] == "dark"


@needs_jq
def test_an_already_filtered_sideshow_package_is_left_alone(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    packages = [{"source": "npm:sideshow", "skills": [], "extensions": ["extensions/*"]}]
    settings.write_text(json.dumps({"packages": packages}))

    run_configure_pi_package_filters(tmp_path, settings)

    assert json.loads(settings.read_text())["packages"] == packages


@needs_jq
@pytest.mark.parametrize("source", ["npm:sideshow@0.14.0", "npm:sideshow@latest"])
@pytest.mark.parametrize("filtered", [False, True])
def test_versioned_sideshow_keeps_extensions_and_noncolliding_skills(
    tmp_path: Path, source: str, filtered: bool
) -> None:
    settings = tmp_path / "settings.json"
    declaration = (
        {"source": source, "extensions": ["extensions/*"], "skills": ["skills/**"]}
        if filtered else source
    )
    settings.write_text(json.dumps({"packages": [declaration]}))

    for _ in range(2):
        run_configure_pi_package_filters(tmp_path, settings)

    package = json.loads(settings.read_text())["packages"][0]
    assert package["source"] == source
    assert package["skills"] == ["skills/**", "!skills/sideshow/**"]
    if filtered:
        assert package["extensions"] == ["extensions/*"]


@needs_jq
def test_settings_without_packages_survive_the_filter_pass(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"npmCommand": ["pnpm"]}))

    run_configure_pi_package_filters(tmp_path, settings)

    assert json.loads(settings.read_text()) == {"npmCommand": ["pnpm"]}


@needs_jq
@pytest.mark.parametrize("package", ["remote-pi", "pi-codex-status"])
@pytest.mark.parametrize("linked", [False, True])
def test_pi_host_dependencies_become_wildcard_peers(
    tmp_path: Path, package: str, linked: bool
) -> None:
    modules = tmp_path / "node_modules"
    actual = modules / ".pnpm" / package / "node_modules" / package if linked else modules / package
    actual.mkdir(parents=True)
    if linked:
        (modules / package).symlink_to(actual, target_is_directory=True)
    manifest = actual / "package.json"
    dependencies = {
        "remote-pi": ["@earendil-works/pi-coding-agent", "@earendil-works/pi-tui", "typebox"],
        "pi-codex-status": ["@mariozechner/pi-tui"],
    }[package]
    manifest.write_text(json.dumps({
        "name": package,
        "dependencies": {**dict.fromkeys(dependencies, "^0.79.0"), "ws": "^8"},
        "peerDependencies": {"custom-peer": "^1"},
        "pi": {"extensions": ["dist/index.js"]},
    }))
    script = tmp_path / "configure-pi-peers.sh"
    script.write_text(
        "set -eu\n"
        'install() { while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; }\n'
        f"{agent_init_function('configure_pi_extension_peers')}"
        f'configure_pi_extension_peers "{modules}"\n'
    )

    for _ in range(2):
        subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)

    written = json.loads(manifest.read_text())
    assert written["dependencies"] == {"ws": "^8"}
    assert written["peerDependencies"] == {"custom-peer": "^1", **dict.fromkeys(dependencies, "*")}
    assert written["pi"] == {"extensions": ["dist/index.js"]}
    if linked:
        assert (modules / package).is_symlink()


@pytest.mark.parametrize("local_directory", [False, True])
def test_pi_legacy_impeccable_link_uses_the_cross_agent_copy(
    tmp_path: Path, local_directory: bool
) -> None:
    home = tmp_path / "home"
    canonical = home / ".agents" / "skills" / "impeccable"
    canonical.mkdir(parents=True)
    (canonical / "SKILL.md").write_text("current skill\n")
    legacy = home / ".claude" / "skills" / "impeccable"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("old skill\n")
    link = home / ".pi" / "agent" / "skills" / "impeccable"
    link.parent.mkdir(parents=True)
    if local_directory:
        link.mkdir()
        (link / "SKILL.md").write_text("local skill\n")
    else:
        link.symlink_to(legacy)
    script = tmp_path / "configure-pi-skills.sh"
    script.write_text(
        "set -eu\nchown() { :; }\n"
        f"{agent_init_function('configure_pi_skill_links')}"
        f'configure_pi_skill_links "{home}"\n'
    )

    for _ in range(2):
        subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)

    if local_directory:
        assert not link.is_symlink()
        assert (link / "SKILL.md").read_text() == "local skill\n"
    else:
        assert link.resolve() == canonical.resolve()
    assert (legacy / "SKILL.md").read_text() == "old skill\n"


def run_configure_pi_build_scripts(tmp_path: Path, workspace: Path) -> None:
    script = tmp_path / "configure-pi-builds.sh"
    script.write_text(
        "set -eu\n"
        "install() {\n"
        '  if [ "$1" = "-d" ]; then mkdir -p "${@: -1}"; return; fi\n'
        '  while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"\n'
        "}\n"
        f"{agent_init_function('configure_pi_build_scripts')}"
        f'configure_pi_build_scripts "{workspace}"\n'
    )
    subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)


def test_pi_extensions_may_run_build_scripts_on_a_volume_seeded_by_an_older_image(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / ".pi" / "agent" / "npm" / "pnpm-workspace.yaml"
    workspace.parent.mkdir(parents=True)
    # pnpm 12 leaves this behind after refusing an install.
    workspace.write_text("allowBuilds:\n  esbuild: set this to true or false\n")

    run_configure_pi_build_scripts(tmp_path, workspace)

    assert workspace.read_text() == (
        "allowBuilds:\n  esbuild: set this to true or false\ndangerouslyAllowAllBuilds: true\n"
    )


def test_a_build_policy_disabled_inside_the_sandbox_is_re_enabled(tmp_path: Path) -> None:
    workspace = tmp_path / ".pi" / "agent" / "npm" / "pnpm-workspace.yaml"
    workspace.parent.mkdir(parents=True)
    workspace.write_text("dangerouslyAllowAllBuilds: false\n")

    run_configure_pi_build_scripts(tmp_path, workspace)

    assert workspace.read_text() == "dangerouslyAllowAllBuilds: true\n"


def test_a_missing_extension_tree_gets_the_build_policy(tmp_path: Path) -> None:
    workspace = tmp_path / ".pi" / "agent" / "npm" / "pnpm-workspace.yaml"

    run_configure_pi_build_scripts(tmp_path, workspace)

    assert workspace.read_text() == "dangerouslyAllowAllBuilds: true\n"


@needs_jq
def test_chrome_devtools_is_registered_as_a_headless_user_scope_mcp_server(
    tmp_path: Path,
) -> None:
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"numStartups": 3}))

    run_register(tmp_path, config)

    written = json.loads(config.read_text())
    server = written["mcpServers"]["chrome-devtools"]
    assert server["command"] == "chrome-devtools-mcp"
    assert "--headless" in server["args"]
    assert "--isolated" in server["args"]
    # Unrelated Claude Code state survives the rewrite.
    assert written["numStartups"] == 3


@needs_jq
def test_a_server_configured_inside_the_sandbox_keeps_priority(tmp_path: Path) -> None:
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"mcpServers": {"chrome-devtools": {"command": "my-own-chrome"}}}))

    run_register(tmp_path, config)

    written = json.loads(config.read_text())
    assert written["mcpServers"]["chrome-devtools"] == {"command": "my-own-chrome"}


@needs_jq
def test_a_missing_configuration_file_is_created(tmp_path: Path) -> None:
    config = tmp_path / ".claude.json"

    run_register(tmp_path, config)

    assert "chrome-devtools" in json.loads(config.read_text())["mcpServers"]


def test_an_image_without_chrome_registers_nothing(tmp_path: Path) -> None:
    config = tmp_path / ".claude.json"

    run_register(tmp_path, config, browser=False)

    assert not config.exists()


def register_playwright_mcp_function() -> str:
    agent_init = (Path(__file__).parents[1] / "guest" / "agent-init.sh").read_text()
    start = agent_init.index("register_playwright_mcp() {")
    end = agent_init.index("\n}\n", start) + len("\n}\n")
    return agent_init[start:end]


def run_register_playwright(tmp_path: Path, config: Path, *, browser: bool = True) -> None:
    script = tmp_path / "register-playwright.sh"
    stubs = "playwright-mcp() { :; }\n" if browser else "PATH=/nonexistent\n"
    script.write_text(
        "set -eu\n"
        'install() { while [ $# -gt 2 ]; do shift; done; cp "$1" "$2"; }\n'
        f"{stubs}"
        f"{register_playwright_mcp_function()}"
        f'register_playwright_mcp "{config}"\n'
    )
    subprocess.run(["bash", str(script)], check=True, capture_output=True, text=True)


@needs_jq
def test_playwright_is_registered_as_a_headless_user_scope_mcp_server(tmp_path: Path) -> None:
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"mcpServers": {"chrome-devtools": {"command": "keep-me"}}}))

    run_register_playwright(tmp_path, config)

    servers = json.loads(config.read_text())["mcpServers"]
    assert servers["playwright"]["command"] == "playwright-mcp"
    assert servers["playwright"]["args"] == ["--headless", "--isolated"]
    # The browser registered before it survives the rewrite.
    assert servers["chrome-devtools"] == {"command": "keep-me"}


@needs_jq
def test_a_playwright_server_configured_inside_the_sandbox_keeps_priority(tmp_path: Path) -> None:
    config = tmp_path / ".claude.json"
    config.write_text(json.dumps({"mcpServers": {"playwright": {"command": "my-own-playwright"}}}))

    run_register_playwright(tmp_path, config)

    written = json.loads(config.read_text())
    assert written["mcpServers"]["playwright"] == {"command": "my-own-playwright"}


def test_an_image_without_playwright_registers_nothing(tmp_path: Path) -> None:
    config = tmp_path / ".claude.json"

    run_register_playwright(tmp_path, config, browser=False)

    assert not config.exists()


def run_seed(
    tmp_path: Path, seed: Path, target: Path, seed_id: str
) -> "subprocess.CompletedProcess[str]":
    script = tmp_path / "seed.sh"
    script.write_text(
        "set -euo pipefail\n"
        # The guest runs this as root; the test only cares about the copy.
        "chown() { :; }\n"
        f"{agent_init_function('seed_agent_state')}"
        f'seed_agent_state "{seed}" "{target}" "{seed_id}"\n'
    )
    return subprocess.run(["bash", str(script)], capture_output=True, text=True)


def make_seed(root: Path) -> Path:
    seed = root / "agent-seed" / "pi"
    (seed / "agent" / "npm").mkdir(parents=True)
    (seed / "agent" / "npm" / "package.json").write_text("{}\n")
    (seed / "agent" / "settings.json").write_text('{"npmCommand":["pnpm"]}\n')
    return seed


def test_installed_packages_are_copied_into_an_empty_volume(tmp_path: Path) -> None:
    seed = make_seed(tmp_path)
    target = tmp_path / "agent-creds" / "pi"
    target.mkdir(parents=True)

    result = run_seed(tmp_path, seed, target, "image-1")

    assert result.returncode == 0, result.stderr
    assert (target / "agent" / "npm" / "package.json").read_text() == "{}\n"
    assert (target / ".sandboxsh-seed").read_text() == "image-1\n"


def test_state_written_inside_the_sandbox_keeps_priority(tmp_path: Path) -> None:
    seed = make_seed(tmp_path)
    target = tmp_path / "agent-creds" / "pi"
    (target / "agent").mkdir(parents=True)
    (target / "agent" / "settings.json").write_text('{"theme":"dark"}\n')

    run_seed(tmp_path, seed, target, "image-1")

    assert (target / "agent" / "settings.json").read_text() == '{"theme":"dark"}\n'


def test_a_volume_already_seeded_by_this_image_is_not_copied_again(tmp_path: Path) -> None:
    seed = make_seed(tmp_path)
    target = tmp_path / "agent-creds" / "pi"
    target.mkdir(parents=True)
    (target / ".sandboxsh-seed").write_text("image-1\n")

    run_seed(tmp_path, seed, target, "image-1")

    assert not (target / "agent").exists()


def test_a_new_image_seeds_its_added_packages(tmp_path: Path) -> None:
    seed = make_seed(tmp_path)
    (seed / "agent" / "npm" / "added.json").write_text("{}\n")
    target = tmp_path / "agent-creds" / "pi"
    target.mkdir(parents=True)
    (target / ".sandboxsh-seed").write_text("image-1\n")

    run_seed(tmp_path, seed, target, "image-2")

    assert (target / "agent" / "npm" / "added.json").read_text() == "{}\n"
    assert (target / ".sandboxsh-seed").read_text() == "image-2\n"


def test_new_seed_preserves_existing_package_links(tmp_path: Path) -> None:
    seed = make_seed(tmp_path)
    target = tmp_path / "agent-creds" / "pi"
    seed_modules = seed / "agent" / "npm" / "node_modules"
    modules = target / "agent" / "npm" / "node_modules"
    (target / "agent").mkdir(parents=True)
    (target / ".sandboxsh-seed").write_text("image-1\n")

    for package in ("pi-subagents", "pi-impeccable", "sideshow"):
        (seed_modules / package).mkdir(parents=True)
        (seed_modules / package / "package.json").write_text('{"version":"image"}\n')
        installed = modules / ".pnpm" / package
        installed.mkdir(parents=True)
        (installed / "package.json").write_text('{"version":"installed"}\n')
        (modules / package).symlink_to(Path(".pnpm") / package)

    (seed_modules / "new-package").mkdir()
    (seed_modules / "new-package" / "package.json").write_text("{}\n")

    result = run_seed(tmp_path, seed, target, "image-2")

    assert result.returncode == 0, result.stderr
    for package in ("pi-subagents", "pi-impeccable", "sideshow"):
        assert (modules / package).readlink() == Path(".pnpm") / package
        assert (modules / package / "package.json").read_text() == '{"version":"installed"}\n'
    assert (modules / "new-package" / "package.json").read_text() == "{}\n"
    assert (target / ".sandboxsh-seed").read_text() == "image-2\n"


def run_seed_with_failing_cp(
    tmp_path: Path, seed: Path, target: Path, errors: str
) -> "subprocess.CompletedProcess[str]":
    script = tmp_path / "failing-cp.sh"
    stub = "\n".join(f"  echo {error!r} >&2" for error in errors.splitlines())
    script.write_text(
        "set -euo pipefail\n"
        "chown() { :; }\n"
        "cp() {\n"
        f"{stub}\n"
        "  return 1\n"
        "}\n"
        f"{agent_init_function('seed_agent_state')}"
        f'seed_agent_state "{seed}" "{target}" "image-1"\n'
    )
    return subprocess.run(["bash", str(script)], capture_output=True, text=True)


def test_a_sandbox_losing_the_race_to_another_sandbox_still_boots(tmp_path: Path) -> None:
    # Two sandboxes share the volume and flock does not reach the host, so cp
    # finds a destination missing and then fails to create it. The content is
    # the same seed either way, so the boot must continue.
    seed = make_seed(tmp_path)
    target = tmp_path / "agent-creds" / "pi"
    target.mkdir(parents=True)

    result = run_seed_with_failing_cp(
        tmp_path,
        seed,
        target,
        "cp: cannot create regular file '/agent-creds/pi/./agent/npm/a.js': File exists\n"
        "cp: cannot create directory '/agent-creds/pi/./agent/npm/scss': File exists\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert (target / ".sandboxsh-seed").read_text() == "image-1\n"


def test_a_copy_error_fails_seeding_even_with_a_benign_collision(tmp_path: Path) -> None:
    seed = make_seed(tmp_path)
    target = tmp_path / "agent-creds" / "pi"
    target.mkdir(parents=True)
    write_error = "cp: error writing '/agent-creds/pi/./a': No space left on device\n"

    result = run_seed_with_failing_cp(
        tmp_path,
        seed,
        target,
        "cp: cannot overwrite non-directory '/agent-creds/pi/./link' "
        "with directory '/opt/sandboxsh/agent-seed/pi/./link'\n" + write_error,
    )

    assert result.returncode != 0
    assert result.stderr == write_error
    # A volume that was not seeded must not be stamped as seeded.
    assert not (target / ".sandboxsh-seed").exists()
