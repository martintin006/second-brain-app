from typing import Callable
from brain.code_tools import run_python_sandbox
from brain.export_tools import export_document
from brain.garmin_tools import (
    garmin_get_activity_detail,
    garmin_get_period_summary,
    garmin_get_status,
    garmin_sync_now,
)
from brain.google_tools import (
    create_draft,
    create_event,
    delete_event,
    list_events,
    list_labels,
    organize_email,
    read_drive_file,
    read_email,
    search_drive_files,
    search_emails,
    update_event,
)
from brain.memory_tools import delete_file, list_files, read_file, search_notes, write_file
from brain.queue_tools import check_local_queue, enqueue_local_task
from brain.web_tools import read_web_page, web_search


def search_vault(query: str, top_k: int = 5) -> str:
    """Esegue ricerca locale ibrida (SQLite FTS5 BM25 + TF-IDF) su vault_index.db e restituisce snippet ordinati."""
    from indexer import search_vault_tool
    return search_vault_tool(query=query, top_k=top_k)

ALL_TOOLS: list[Callable] = [
    list_files,
    search_notes,
    search_vault,
    read_file,
    write_file,
    delete_file,
    web_search,
    read_web_page,
    export_document,
    search_emails,
    read_email,
    list_labels,
    organize_email,
    create_draft,
    list_events,
    create_event,
    update_event,
    delete_event,
    search_drive_files,
    read_drive_file,
    run_python_sandbox,
    garmin_sync_now,
    garmin_get_status,
    garmin_get_period_summary,
    garmin_get_activity_detail,
    enqueue_local_task,
    check_local_queue,
]

TOOL_MAP: dict[str, Callable] = {fn.__name__: fn for fn in ALL_TOOLS}

WORKER_EXCLUDED_TOOLS = frozenset({"enqueue_local_task", "check_local_queue"})
WORKER_TOOLS: list[Callable] = [fn for fn in ALL_TOOLS if fn.__name__ not in WORKER_EXCLUDED_TOOLS]

CORE_TOOL_NAMES = frozenset({"list_files", "search_notes", "search_vault", "read_file", "write_file", "delete_file"})
WEB_TOOL_NAMES = frozenset({"web_search", "read_web_page"})
GMAIL_TOOL_NAMES = frozenset({"search_emails", "read_email", "list_labels", "organize_email", "create_draft"})
CAL_TOOL_NAMES = frozenset({"list_events", "create_event", "update_event", "delete_event"})
DRIVE_EXPORT_NAMES = frozenset({"search_drive_files", "read_drive_file", "export_document"})
CODE_TOOL_NAMES = frozenset({"run_python_sandbox"})
GARMIN_TOOL_NAMES = frozenset({
    "garmin_sync_now",
    "garmin_get_status",
    "garmin_get_period_summary",
    "garmin_get_activity_detail",
})
