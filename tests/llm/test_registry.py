import subprocess
import sys

from klaude_code.auth.chatgpt import ChatGPTAuthError, ChatGPTTokenManager
from klaude_code.llm.openai_compatible import OpenAICompatibleClient
from klaude_code.llm.openai_responses import ResponsesClient


def test_lazy_package_exports_remain_accessible() -> None:
    assert OpenAICompatibleClient.__name__ == "OpenAICompatibleClient"
    assert ResponsesClient.__name__ == "ResponsesClient"
    assert ChatGPTAuthError.__name__ == "ChatGPTAuthError"
    assert ChatGPTTokenManager.__name__ == "ChatGPTTokenManager"


def test_concurrent_protocol_loading_does_not_deadlock() -> None:
    """Loading interdependent protocols concurrently in fresh worker threads must not deadlock."""
    script = """
import concurrent.futures
import importlib
from klaude_code.llm.registry import _REGISTRY, _load_protocol
from klaude_code.protocol.llm_param import LLMClientProtocol

protocols = list(LLMClientProtocol)

def load_protocol(protocol):
    _load_protocol(protocol)
    return protocol

def load_stream():
    return importlib.import_module("klaude_code.llm.openai_compatible.stream")

with concurrent.futures.ThreadPoolExecutor(max_workers=len(protocols) + 1) as pool:
    futures = [pool.submit(load_protocol, p) for p in protocols]
    futures.append(pool.submit(load_stream))
    for fut in futures:
        fut.result()

assert set(_REGISTRY) >= set(protocols)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_concurrent_auth_chatgpt_submodule_imports_do_not_deadlock() -> None:
    """Importing auth.chatgpt package and submodules concurrently must not deadlock."""
    script = """
import concurrent.futures
import importlib

targets = [
    "klaude_code.auth.chatgpt",
    "klaude_code.auth.chatgpt.exceptions",
    "klaude_code.auth.chatgpt.token_manager",
    "klaude_code.auth.chatgpt.oauth",
]
with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
    futures = [pool.submit(importlib.import_module, target) for target in targets]
    for fut in futures:
        fut.result()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_runtime_deferred_packages_avoid_eager_submodule_imports() -> None:
    """Packages left unloaded after startup must not eagerly import own submodules in __init__.py."""
    script = """
import ast
import sys
from pathlib import Path

import klaude_code.app.runtime
import klaude_code.cli.main
import klaude_code.tui.runner

src_root = Path(klaude_code.__file__).resolve().parent
offenders = []
for init in sorted(src_root.rglob("__init__.py")):
    pkg = ".".join(("klaude_code", *init.parent.relative_to(src_root).parts))
    if pkg in sys.modules:
        continue
    tree = ast.parse(init.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and (
            node.level > 0 or (node.module is not None and node.module.startswith(pkg + "."))
        ):
            offenders.append(pkg)
            break
assert not offenders, f"Deferred packages eagerly import submodules in __init__.py: {offenders}"
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
