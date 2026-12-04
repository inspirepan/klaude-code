import asyncio
from pathlib import Path

import pytest
import yaml

from klaude_code.config import Config, load_config
from klaude_code.config import config as config_module
from klaude_code.protocol.models.cache_warming import CacheWarmingMode


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        ({}, "streaming"),
        ({"cache_warming": "off"}, "off"),
        ({"cache_warming": "streaming"}, "streaming"),
        ({"cache_warming": "always"}, "always"),
        ({"cache_warming": True}, "streaming"),
        ({"cache_warming": "typo"}, "streaming"),
        ({"cache_warming": {"bad": True}}, "streaming"),
        ({"cache_warming": None}, "streaming"),
    ],
)
def test_cache_warming_config_loads_and_merges(
    isolated_home: Path, setting: dict[str, object], expected: CacheWarmingMode
) -> None:
    assert config_module.config_path.is_relative_to(isolated_home)
    config_module.config_path.parent.mkdir(parents=True, exist_ok=True)
    config_module.config_path.write_text(yaml.safe_dump({"theme": "test", **setting}), encoding="utf-8")
    config = load_config()
    assert config.theme == "test"
    assert config.cache_warming == expected
    assert Config.model_validate(setting).cache_warming == expected


def test_unquoted_yaml_off_disables_cache_warming(isolated_home: Path) -> None:
    raw = "cache_warming: off\n"
    assert Config.model_validate(yaml.safe_load(raw)).cache_warming == "off"
    assert config_module.config_path.is_relative_to(isolated_home)
    config_module.config_path.parent.mkdir(parents=True, exist_ok=True)
    config_module.config_path.write_text(raw, encoding="utf-8")
    assert load_config().cache_warming == "off"


def test_config_save_preserves_cache_warming_mode(isolated_home: Path) -> None:
    assert config_module.config_path.is_relative_to(isolated_home)
    config = load_config()
    config.cache_warming = "always"
    asyncio.run(config.save())
    load_config.cache_clear()
    assert load_config().cache_warming == "always"
