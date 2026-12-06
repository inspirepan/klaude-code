import os
import shlex

from klaude_code.log import log_debug

_WILDCARD_CHARS = frozenset({"*", "?", "["})


class SafetyCheckResult:
    """Result of a safety check with detailed error information."""

    def __init__(self, is_safe: bool, error_msg: str = ""):
        self.is_safe = is_safe
        self.error_msg = error_msg


def _is_safe_delete_argv(
    argv: list[str],
    work_dir: str,
    *,
    command_name: str,
    check_recursive_targets: bool,
) -> SafetyCheckResult:
    """Validate operands for rm/trash stay within work_dir without dangerous patterns."""
    workspace_root = os.path.realpath(work_dir)
    recursive = False
    end_of_opts = False
    operands: list[str] = []

    for arg in argv[1:]:
        if not end_of_opts and arg == "--":
            end_of_opts = True
            continue
        if not end_of_opts and arg.startswith("-") and arg != "-":
            if check_recursive_targets and (
                arg == "--recursive" or (not arg.startswith("--") and any(ch in ("r", "R") for ch in arg[1:]))
            ):
                recursive = True
            continue
        operands.append(arg)

    for op in operands:
        if os.path.isabs(op):
            return SafetyCheckResult(False, f"{command_name}: Absolute path not allowed: '{op}'")
        if op.startswith("~") or "/~/" in op or "~/" in op:
            return SafetyCheckResult(False, f"{command_name}: Tilde expansion not allowed: '{op}'")
        if any(c in op for c in _WILDCARD_CHARS):
            return SafetyCheckResult(False, f"{command_name}: Wildcards not allowed: '{op}'")
        if op.endswith("/"):
            return SafetyCheckResult(False, f"{command_name}: Trailing slash not allowed: '{op}'")

        op_abs = os.path.realpath(os.path.join(work_dir, op))
        try:
            if os.path.commonpath([op_abs, workspace_root]) != workspace_root:
                return SafetyCheckResult(False, f"{command_name}: Path escapes workspace: '{op}' -> '{op_abs}'")
        except Exception as e:
            return SafetyCheckResult(False, f"{command_name}: Path resolution failed for '{op}': {e}")

        if check_recursive_targets and recursive:
            op_lpath = os.path.join(work_dir, op)
            if not os.path.exists(op_lpath):
                return SafetyCheckResult(False, f"{command_name} -r: Target does not exist: '{op}'")
            if os.path.islink(op_lpath):
                return SafetyCheckResult(False, f"{command_name} -r: Cannot delete symlink recursively: '{op}'")

    return SafetyCheckResult(True)


def _is_safe_argv(argv: list[str], work_dir: str) -> SafetyCheckResult:
    if not argv:
        return SafetyCheckResult(False, "Empty command")

    cmd0 = argv[0]
    if cmd0 == "rm":
        return _is_safe_delete_argv(argv, work_dir, command_name="rm", check_recursive_targets=True)
    if cmd0 == "trash":
        return _is_safe_delete_argv(argv, work_dir, command_name="trash", check_recursive_targets=False)

    return SafetyCheckResult(True)


def is_safe_command(command: str, *, work_dir: str) -> SafetyCheckResult:
    """Determine if a command is safe enough to run.

    Only rm and trash commands are checked for safety. All other commands
    are allowed by default.
    """
    try:
        argv = shlex.split(command, posix=True)
    except ValueError as e:
        log_debug(f"command_safety: unparseable command treated as safe: {e}")
        return SafetyCheckResult(True)

    if not argv:
        return SafetyCheckResult(False, "Empty command")

    return _is_safe_argv(argv, work_dir)
