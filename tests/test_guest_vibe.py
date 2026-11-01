import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def configure_models(config: Path) -> None:
    source = (ROOT / "guest" / "agent-init.sh").read_text()
    start = source.index("configure_vibe_models() {")
    end = source.index("\n}\n", start) + len("\n}\n")
    script = (
        "set -euo pipefail\n"
        "HOME_DEV=/home/dev\n"
        'runuser() { shift 4; python3 "$@"; }\n'
        + source[start:end]
        + '\nconfigure_vibe_models "$1"\n'
    )
    subprocess.run(["bash", "-c", script, "bash", str(config)], check=True, capture_output=True)


def test_image_installs_an_updated_vibe_and_checks_its_version() -> None:
    source = (ROOT / "guest" / "stages" / "50-agents.sh").read_text()

    assert 'tool install --upgrade --python 3.12 "mistral-vibe>=3.0.4"\nvibe --version' in source


@pytest.mark.parametrize("state_dir", ["shared/vibe", "home/.vibe"])
def test_models_are_available_in_fresh_shared_and_local_state(
    tmp_path: Path, state_dir: str
) -> None:
    config = tmp_path / state_dir / "config.toml"

    configure_models(config)

    data = tomllib.loads(config.read_text())
    assert "active_model" not in data
    models = {model["alias"]: model for model in data["models"]}
    assert set(models) == {"zai-glm-5-3", "mistral-large-4"}
    for alias, model in models.items():
        assert model["name"] == alias
        assert model["provider"] == "mistral"
        assert model["max_context_length"] == 1_048_576
        assert model["thinking"] in model["thinking_levels"]
        assert model["thinking_levels"] == ["low", "high", "max"]
    assert models["zai-glm-5-3"]["supports_images"] is False
    assert models["mistral-large-4"]["supports_images"] is True
    assert config.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mapping", [False, True])
def test_existing_models_settings_comments_and_credentials_are_preserved(
    tmp_path: Path, mapping: bool
) -> None:
    config = tmp_path / "config.toml"
    original = '# keep this comment\nactive_model = "custom"\ntheme = "light"\n'
    heading = '[models."custom"]' if mapping else "[[models]]"
    original += f'{heading}\nname = "custom-api-id"\nalias = "custom"\nprovider = "private"\n'
    config.write_text(original)
    credentials = tmp_path / ".env"
    credentials.write_text("MISTRAL_API_KEY=test-secret\n")

    configure_models(config)
    first = config.read_bytes()
    configure_models(config)

    assert config.read_bytes() == first
    assert config.read_text().startswith(original)
    assert credentials.read_text() == "MISTRAL_API_KEY=test-secret\n"
    data = tomllib.loads(config.read_text())
    assert data["active_model"] == "custom"
    assert data["theme"] == "light"
    models = data["models"]
    entries = list(models.values()) if mapping else models
    assert len(entries) == 3
    assert entries[0]["name"] == "custom-api-id"


@pytest.mark.parametrize("alias", ["zai-glm-5-3", "mistral-large-4"])
def test_user_overrides_of_the_new_models_are_not_overwritten(tmp_path: Path, alias: str) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'[[models]]\nname = "private-api-id"\nalias = {json.dumps(alias)}\nprovider = "private"\n'
    )

    configure_models(config)

    models = tomllib.loads(config.read_text())["models"]
    assert len(models) == 2
    assert models[0]["name"] == "private-api-id"
    assert models[0]["provider"] == "private"


@pytest.mark.parametrize(
    "models",
    ['models = []', 'models = {custom = {name = "custom", provider = "private"}}'],
)
def test_inline_model_configuration_can_be_extended(tmp_path: Path, models: str) -> None:
    pytest.importorskip("tomli_w")
    config = tmp_path / "config.toml"
    config.write_text(f'theme = "light"\n{models}\n')

    configure_models(config)
    first = config.read_bytes()
    configure_models(config)

    assert config.read_bytes() == first
    data = tomllib.loads(config.read_text())
    assert data["theme"] == "light"
    entries = data["models"]
    if isinstance(entries, dict):
        assert entries["custom"] == {"name": "custom", "provider": "private"}
        assert "zai-glm-5-3" in entries
        assert "mistral-large-4" in entries
    else:
        assert {model["alias"] for model in entries} == {"zai-glm-5-3", "mistral-large-4"}


@pytest.mark.parametrize("alias", ["zai-glm-5-3", "mistral-large-4"])
def test_models_can_be_selected_by_the_installed_vibe(tmp_path: Path, alias: str) -> None:
    schema = pytest.importorskip("vibe.core.config.vibe_schema")
    harness = pytest.importorskip("vibe.core.config.harness_files")
    config = tmp_path / "config.toml"
    configure_models(config)
    data = tomllib.loads(config.read_text())
    data["active_model"] = alias

    harness.init_harness_files_manager()
    try:
        loaded = schema.VibeConfigSchema.model_validate(data)
    finally:
        harness.reset_harness_files_manager()

    assert alias in loaded.available_models()
    assert loaded.get_active_model().name == alias
    assert loaded.get_active_provider().api_base == "https://api.mistral.ai/v1"
    assert loaded.get_active_provider().api_key_env_var == "MISTRAL_API_KEY"
    assert not loaded.validation_warnings


def test_invalid_toml_is_not_overwritten(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("active_model = [invalid\n")

    configure_models(config)

    assert config.read_text() == "active_model = [invalid\n"


def test_config_symlink_is_preserved(tmp_path: Path) -> None:
    target = tmp_path / "shared" / "config.toml"
    target.parent.mkdir()
    target.write_text("# shared\n")
    config = tmp_path / "config.toml"
    config.symlink_to(target)

    configure_models(config)

    assert config.is_symlink()
    assert len(tomllib.loads(target.read_text())["models"]) == 2
    assert os.listdir(target.parent) == ["config.toml"]
