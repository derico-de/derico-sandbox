import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

AGENT_INIT = Path(__file__).parents[1] / "guest" / "agent-init.sh"
MODEL = "mistral/mistral-large-4"
pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required in the guest")


def configure(settings: Path, function: str = "configure_pi_mistral") -> None:
    source = AGENT_INIT.read_text()
    start = source.index(f"{function}() {{")
    end = source.index("\n}\n", start) + len("\n}\n")
    script = (
        "set -euo pipefail\n"
        'install() { if [ "$1" = "-d" ]; then shift 7; command mkdir -p "$@"; '
        'else shift 6; command install -m 0600 "$@"; fi; }\n'
        + source[start:end]
        + f'\n{function} "$1"\n'
    )
    subprocess.run(["bash", "-c", script, "bash", str(settings)], check=True, capture_output=True)


@pytest.mark.parametrize("state_dir", ["shared/pi/agent", "home/.pi/agent"])
@pytest.mark.parametrize("enabled", [None, [], ["openai/*"], [MODEL]])
def test_native_mistral_defaults_preserve_startup_and_other_models(
    tmp_path: Path, state_dir: str, enabled: list[str] | None
) -> None:
    settings = tmp_path / state_dir / "settings.json"
    settings.parent.mkdir(parents=True)
    original = {
        "defaultProvider": "openai",
        "defaultModel": "gpt-5.4",
        "theme": "dark",
        "modelThinkingLevels": {"openai/gpt-5.4": "low"},
        "compaction": {
            "enabled": False,
            "reserveTokens": 16384,
            "modelOverrides": {"openai/gpt-5.4": {"reserveTokens": 840000}},
        },
    }
    if enabled is not None:
        original["enabledModels"] = enabled
    settings.write_text(json.dumps(original))
    credentials = settings.parent / "auth.json"
    credentials.write_text('{"mistral":{"type":"api_key","key":"test-secret"}}')
    original_credentials = credentials.read_bytes()

    configure(settings)
    first = settings.read_bytes()
    configure(settings)

    expected = json.loads(json.dumps(original))
    expected["modelThinkingLevels"][MODEL] = "high"
    expected["compaction"]["modelOverrides"][MODEL] = {"reserveTokens": 262144}
    if enabled and MODEL not in enabled:
        expected["enabledModels"].append(MODEL)
    assert json.loads(settings.read_text()) == expected
    assert settings.read_bytes() == first
    assert credentials.read_bytes() == original_credentials
    assert not (settings.parent / "models.json").exists()
    assert settings.stat().st_mode & 0o777 == 0o600


def test_explicit_mistral_tuning_is_preserved(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    original = {
        "modelThinkingLevels": {MODEL: "low"},
        "compaction": {"modelOverrides": {MODEL: {"reserveTokens": 0, "keepRecentTokens": 5000}}},
    }
    settings.write_text(json.dumps(original))

    configure(settings)

    assert json.loads(settings.read_text()) == original


@pytest.mark.parametrize("content", ["{}", '{"compaction": {"enabled": true}}'])
def test_missing_model_settings_are_initialized(tmp_path: Path, content: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(content)

    configure(settings)

    data = json.loads(settings.read_text())
    assert data["modelThinkingLevels"][MODEL] == "high"
    assert data["compaction"]["modelOverrides"][MODEL]["reserveTokens"] == 262144
    assert "enabledModels" not in data
    assert "defaultModel" not in data
    assert "defaultProvider" not in data


def test_invalid_settings_are_not_overwritten(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("{invalid\n")

    configure(settings)

    assert settings.read_text() == "{invalid\n"


def test_missing_settings_are_not_created(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"

    configure(settings)

    assert not settings.exists()


def test_shared_settings_symlink_is_preserved(tmp_path: Path) -> None:
    target = tmp_path / "shared.json"
    target.write_text("{}")
    settings = tmp_path / "settings.json"
    settings.symlink_to(target)

    configure(settings)

    assert settings.is_symlink()
    assert json.loads(target.read_text())["modelThinkingLevels"][MODEL] == "high"


@pytest.mark.parametrize("state_dir", ["shared/pi/agent", "home/.pi/agent"])
@pytest.mark.parametrize("existing", [False, True])
def test_eu_endpoint_preserves_models_and_credentials(
    tmp_path: Path, state_dir: str, existing: bool
) -> None:
    models = tmp_path / state_dir / "models.json"
    models.parent.mkdir(parents=True)
    original = {
        "providers": {
            "openai": {"baseUrl": "https://proxy.example/v1"},
            "mistral": {
                "baseUrl": "https://api.mistral.ai/v1",
                "apiKey": "$MISTRAL_API_KEY",
                "modelOverrides": {"mistral-large-4": {"maxTokens": 32768}},
                "models": [
                    {"id": "custom", "baseUrl": "https://api.mistral.ai/v1"},
                    {"id": "other"},
                    {
                        "id": "compatible",
                        "api": "openai-completions",
                        "baseUrl": "https://api.mistral.ai/v1",
                    },
                ],
            },
        },
    }
    if existing:
        models.write_text(json.dumps(original))
    credentials = models.parent / "auth.json"
    credentials.write_text('{"mistral":{"type":"api_key","key":"test-secret"}}')
    original_credentials = credentials.read_bytes()

    configure(models, "configure_pi_mistral_endpoint")
    first = models.read_bytes()
    configure(models, "configure_pi_mistral_endpoint")

    expected = original if existing else {"providers": {"mistral": {}}}
    expected["providers"]["mistral"]["baseUrl"] = "https://api.eu.mistral.ai"
    if existing:
        expected["providers"]["mistral"]["models"][0]["baseUrl"] = "https://api.eu.mistral.ai"
        expected["providers"]["mistral"]["models"][2]["baseUrl"] = "https://api.eu.mistral.ai/v1"
    assert json.loads(models.read_text()) == expected
    assert models.read_bytes() == first
    assert credentials.read_bytes() == original_credentials
    assert models.stat().st_mode & 0o777 == 0o600


def test_eu_endpoint_creates_missing_agent_directory(tmp_path: Path) -> None:
    models = tmp_path / "agent" / "models.json"

    configure(models, "configure_pi_mistral_endpoint")

    assert json.loads(models.read_text()) == {
        "providers": {"mistral": {"baseUrl": "https://api.eu.mistral.ai"}}
    }


@pytest.mark.parametrize("content", ["{invalid\\n", "[]", "null"])
def test_eu_endpoint_does_not_overwrite_invalid_models(tmp_path: Path, content: str) -> None:
    models = tmp_path / "models.json"
    models.write_text(content)

    configure(models, "configure_pi_mistral_endpoint")

    assert models.read_text() == content


def test_eu_endpoint_preserves_models_symlink(tmp_path: Path) -> None:
    target = tmp_path / "shared.json"
    target.write_text("{}")
    models = tmp_path / "models.json"
    models.symlink_to(target)

    configure(models, "configure_pi_mistral_endpoint")

    assert models.is_symlink()
    assert json.loads(target.read_text())["providers"]["mistral"]["baseUrl"] == (
        "https://api.eu.mistral.ai"
    )


def test_eu_endpoint_preserves_openai_compatible_provider(tmp_path: Path) -> None:
    models = tmp_path / "models.json"
    models.write_text(json.dumps({"providers": {"mistral": {"api": "openai-completions"}}}))

    configure(models, "configure_pi_mistral_endpoint")

    assert json.loads(models.read_text())["providers"]["mistral"]["baseUrl"] == (
        "https://api.eu.mistral.ai/v1"
    )


def test_native_pi_requests_eu_v1_without_duplicate_path(tmp_path: Path) -> None:
    agent_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi/agent"))
    version_file = agent_dir / "install/current-version"
    if shutil.which("node") is None or not version_file.is_file():
        pytest.skip("Managed Pi and Node.js are required")
    pi_ai = (
        agent_dir / "install/releases" / version_file.read_text().strip()
        / "node_modules/@earendil-works/pi-ai/dist"
    )
    models = tmp_path / "models.json"
    configure(models, "configure_pi_mistral_endpoint")
    base_url = json.loads(models.read_text())["providers"]["mistral"]["baseUrl"]
    native_api = json.dumps((pi_ai / "api/mistral-conversations.js").as_uri())
    catalog = json.dumps((pi_ai / "providers/mistral.models.js").as_uri())
    result = subprocess.run(
        ["node", "--input-type=module"],
        input=(
            'import assert from "node:assert/strict";\n'
            f"import {{ stream }} from {native_api};\n"
            f"import {{ MISTRAL_MODELS }} from {catalog};\n"
            'const model = {...MISTRAL_MODELS["mistral-large-4"], '
            f'provider: "mistral", baseUrl: {json.dumps(base_url)}}};\n'
            "let requestUrl;\n"
            "await stream(model, {messages: []}, {apiKey: 'test-key', fetch: async (url) => {\n"
            "  requestUrl = String(url);\n"
            "  return new Response('test response', {status: 401});\n"
            "}}).result();\n"
            "assert.equal(requestUrl, 'https://api.eu.mistral.ai/v1/chat/completions');\n"
        ),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_mistral_setup_runs_after_pi_settings_exist() -> None:
    source = AGENT_INIT.read_text()
    assert source.index('configure_pi_package_manager "$HOME_DEV/.pi/agent/settings.json"') < (
        source.index('configure_pi_mistral "$HOME_DEV/.pi/agent/settings.json"')
    )
    assert 'configure_pi_mistral_endpoint "$HOME_DEV/.pi/agent/models.json"' in source
