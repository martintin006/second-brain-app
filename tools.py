"""Facade retrocompatibile che espone gli strumenti e gli helper del package brain."""
from brain.config import DRY_RUN, MAX_ATTACHMENT_MB
from brain.google_tools import (
    GoogleTokenExpiredError,
    exec_create_event,
    exec_delete_event,
    exec_update_event,
)
from brain.memory_tools import (
    exec_delete_file,
    exec_undo,
    prepare_undo,
    save_attachment_to_repo,
)
from brain.queue_tools import (
    check_local_queue,
    claim_next_task,
    clear_pending_tasks,
    complete_task,
    enqueue_local_task,
)
from brain.registry import ALL_TOOLS, TOOL_MAP
from brain.security import is_note_tainted, mark_note_tainted, secure_write_text

__all__ = [
    "ALL_TOOLS",
    "TOOL_MAP",
    "DRY_RUN",
    "MAX_ATTACHMENT_MB",
    "GoogleTokenExpiredError",
    "exec_create_event",
    "exec_delete_event",
    "exec_update_event",
    "exec_delete_file",
    "exec_undo",
    "prepare_undo",
    "save_attachment_to_repo",
    "check_local_queue",
    "claim_next_task",
    "clear_pending_tasks",
    "complete_task",
    "enqueue_local_task",
    "is_note_tainted",
    "mark_note_tainted",
    "secure_write_text",
]
