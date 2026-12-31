Run a non-interactive command in a fresh shell at the session working directory. Returns stdout/stderr or a ManageShell task ID after wait_ms. Direct calls without a task manager wait to finish and reject explicit background mode. The hard timeout still applies in the background.

Keep independent commands separate. Prefer rg for searches and stream progress from long scripts. For rm and trash use relative paths resolving inside the workspace without ~, wildcards or trailing slashes. Recursive rm requires an existing non-symlink target.
