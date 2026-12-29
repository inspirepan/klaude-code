"""Export static Python declarations for the native implementation. Development only."""

import json
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from klaude_code.agent import agent_profile, system_prompt
from klaude_code.agent.attachments.autonomy import AUTONOMY_REMINDER
from klaude_code.cli import skill_guide
from klaude_code.prompts import attachments, sub_agents
from klaude_code.protocol import sub_agent
from klaude_code.skill import builtin_sync, prompt_templates
from klaude_code.tool import BashTool, agent_tool, get_registry

ROOT = Path(__file__).resolve().parents[3]
ASSETS = ROOT / "src/klaude_code"
TARGET = ROOT / "blood/prompts"


def literal(name: str, value: object) -> str:
    body = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    assert '"##' not in body
    return f'priv const PROMPT_{name}: str = r##"{body}"##'


def export_schemas() -> list[str]:
    result: dict[str, object] = {}
    with patch.object(agent_tool, "_agent_description", return_value=""):
        for name, tool in get_registry().items():
            schema = tool.schema().model_dump(mode="json", exclude_none=True)
            schema["input_schema"] = schema.pop("parameters")
            resource = Path(*tool.__module__.split(".")[1:]).with_suffix(".md")
            if (ASSETS / resource).is_file():
                del schema["description"]
                schema["resource"] = str(resource)
            result[name] = schema
    return [
        literal("SCHEMAS", result),
        literal("PROFILES", [asdict(profile) for profile in sub_agent.iter_sub_agent_profiles()]),
        literal("VANILLA_TOOLS", agent_profile.VANILLA_TOOLS),
        literal("BASE_TOOLS", agent_profile.MAIN_AGENT_COMMON_BASE_TOOLS),
        literal("PATCH_TOOLS", agent_profile.MAIN_AGENT_APPLY_PATCH_DIFF_TOOLS),
        literal("EDIT_TOOLS", agent_profile.MAIN_AGENT_EDIT_WRITE_DIFF_TOOLS),
        literal("COMMON_TOOLS", agent_profile.MAIN_AGENT_COMMON_TOOLS),
        literal("BUNDLES", builtin_sync._NAMES),
        literal("LIST_ARGS", BashTool.BashArguments(command="").model_dump(exclude_none=True)),
        literal("INVOCATION_RE", "(?s)" + prompt_templates._TEMPLATE_INVOCATION_RE.pattern),
        literal("PLACEHOLDER_RE", prompt_templates._PLACEHOLDER_RE.pattern),
    ]


def export_text() -> list[str]:
    with (
        patch.object(skill_guide, "build_agent_inventory", return_value=[]),
        patch.object(skill_guide, "build_model_inventory", return_value=[]),
    ):
        guide = skill_guide.build_agent_guide(None)
    head, tail = guide.split("\n\n\n## Available models\n\n\n")
    strategy = system_prompt.build_dynamic_tool_strategy_prompt(
        [get_registry()[name].schema() for name in ("MessagePeer",)]
    )
    with patch.object(agent_tool, "_agent_description", return_value=""):
        delegated = system_prompt.build_dynamic_tool_strategy_prompt([get_registry()["Agent"].schema()])
    return [
        literal("GUIDE_HEAD", head),
        literal("GUIDE_TAIL", tail),
        literal("COMMANDS", system_prompt.COMMAND_DESCRIPTIONS),
        literal("VANILLA_SYSTEM", agent_profile.VANILLA_SYSTEM_PROMPT),
        literal("FALLBACK_DECISION_TREE", agent_tool._FALLBACK_MODEL_DECISION_TREE),
        literal("AUTONOMY", AUTONOMY_REMINDER),
        literal("PEER_INST", strategy.splitlines()[-1]),
        literal("BACKGROUND_INST", delegated.splitlines()[-1]),
        *(
            literal(name, value)
            for name, value in vars(system_prompt).items()
            if name.endswith("_INST") and isinstance(value, str)
        ),
        *(
            literal(name, value)
            for name, value in vars(sub_agents).items()
            if name.endswith("_PROMPT") and isinstance(value, str)
        ),
        *(
            literal(name, value)
            for name, value in vars(attachments).items()
            if name.isupper() and isinstance(value, str) and not name.startswith("PASTE_")
        ),
    ]


def main() -> None:
    for filename, data in (
        ("declarations.blood", export_schemas()),
        ("text.blood", export_text()),
    ):
        header = "// Generated from Python declarations by tests/blood/prompts/export_data.py.\nnamespace prompts"
        (TARGET / filename).write_text("\n\n".join([header, *data]) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
