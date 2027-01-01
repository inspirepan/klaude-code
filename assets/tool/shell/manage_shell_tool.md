Manage this session's background Bash tasks. List up to 20 rows. Pass task_id for wait, output or stop. Use list only for discovery. When blocked, wait instead of polling. Wait returns status only. Timeout or new input leaves the task running. Stop ends the process group and keeps output. Lost means process state unknown. Check effects before retrying.

Completion arrives at the next model step unless already read or stopped. Use complete reports directly. For long logs, use output and follow next_offset while truncated. Old logs can expire.
