import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


def test_installed_pi_resources_have_no_duplicate_skills_or_host_dependency_warnings() -> None:
    agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
    version_file = agent_dir / "install/current-version"
    if shutil.which("node") is None or not version_file.is_file():
        pytest.skip("Managed Pi and Node.js are required")
    core = (
        agent_dir / "install/releases" / version_file.read_text().strip()
        / "node_modules/@earendil-works/pi-coding-agent/dist/core"
    )
    loader_module = json.dumps((core / "resource-loader.js").as_uri())
    settings_module = json.dumps((core / "settings-manager.js").as_uri())
    result = subprocess.run(
        ["node", "--input-type=module"],
        input=(
            'import assert from "node:assert/strict";\n'
            'import { readFileSync, existsSync } from "node:fs";\n'
            'import { homedir } from "node:os";\n'
            'import { join } from "node:path";\n'
            f"import {{ DefaultResourceLoader }} from {loader_module};\n"
            f"import {{ SettingsManager }} from {settings_module};\n"
            f"const agentDir = {json.dumps(str(agent_dir))};\n"
            'const settings = JSON.parse(readFileSync(join(agentDir, "settings.json"), "utf8"));\n'
            'const targets = ["sideshow", "pi-impeccable", "remote-pi", "pi-codex-status"];\n'
            'settings.packages = (settings.packages ?? []).filter(entry => {\n'
            '  const source = typeof entry === "string" ? entry : entry.source;\n'
            '  return targets.some(name =>\n'
            '    (source === `npm:${name}` || source.startsWith(`npm:${name}@`))\n'
            '    && existsSync(join(agentDir, "npm/node_modules", name, "package.json")));\n'
            '});\n'
            'const loader = new DefaultResourceLoader({cwd: homedir(), agentDir,\n'
            '  settingsManager: SettingsManager.inMemory(settings, {projectTrusted: false}),\n'
            '  noContextFiles: true, noPromptTemplates: true, noThemes: true});\n'
            'await loader.reload();\n'
            'const canonical = join(homedir(), ".agents/skills/impeccable");\n'
            'if (existsSync(join(canonical, "SKILL.md"))) {\n'
            '  loader.extendResources({skillPaths: [\n'
            '    {path: canonical, metadata: {source: "test"}}]});\n'
            '}\n'
            'const collisions = loader.getSkills().diagnostics.filter(d =>\n'
            '  d.type === "collision" && ["impeccable", "sideshow"].includes(d.collision?.name));\n'
            'assert.deepEqual(collisions, []);\n'
            'const extensions = loader.getExtensions();\n'
            'assert.deepEqual(extensions.errors, []);\n'
            'assert.deepEqual((extensions.warnings ?? []).filter(w =>\n'
            '  w.warning.includes("Host-provided extension packages")), []);\n'
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
