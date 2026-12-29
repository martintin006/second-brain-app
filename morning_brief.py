"""Thin wrapper retrocompatibile: delega il briefing mattutino a brain.heartbeat."""
import sys
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from brain.config import (  # noqa: E402
    MORNING_BRIEF_LOCK,
    acquire_single_instance_lock,
    setup_logger,
)
from brain.google_tools import _get_gmail_accounts, list_events, search_emails  # noqa: E402
from brain.heartbeat import (  # noqa: E402
    build_fallback_brief,
    collect_morning_context as _hb_collect_morning_context,
    load_heartbeat_state,
    run_morning_brief_phase,
    save_heartbeat_state,
)
from brain.queue_tools import check_local_queue  # noqa: E402

logger = setup_logger("morning-brief")


def collect_morning_context(now_dt: datetime | None = None) -> dict:
    """Wrapper retrocompatibile che espone i riferimenti patchabili dai test esistenti."""
    return _hb_collect_morning_context(
        now_dt=now_dt,
        list_events_fn=list_events,
        get_gmail_accounts_fn=_get_gmail_accounts,
        search_emails_fn=search_emails,
        check_local_queue_fn=check_local_queue,
    )


def run_morning_brief() -> dict:
    state = load_heartbeat_state()
    res = run_morning_brief_phase(state=state, context_fn=collect_morning_context)
    save_heartbeat_state(state)
    return res


def main() -> None:
    lock_fh = acquire_single_instance_lock(MORNING_BRIEF_LOCK, logger, exit_on_fail=False)
    if lock_fh is None:
        logger.warning("Istanza morning_brief già in esecuzione, uscita.")
        return
    try:
        logger.info("=== Avvio briefing mattutino (wrapper brain.heartbeat) ===")
        run_morning_brief()
    finally:
        lock_fh.close()


if __name__ == "__main__":
    main()


__all__ = [
    "collect_morning_context",
    "build_fallback_brief",
    "run_morning_brief",
    "main",
]
