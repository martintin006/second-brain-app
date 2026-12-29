"""Thin wrapper retrocompatibile: delega la manutenzione notturna a brain.heartbeat."""
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from brain.config import (  # noqa: E402
    CONFIG_DIR,
    acquire_single_instance_lock,
    setup_logger,
)
from brain.heartbeat import (  # noqa: E402
    load_heartbeat_state,
    run_nightly_tidy_phase,
    save_heartbeat_state,
)

logger = setup_logger("nightly-tidy")
LOCK_PATH = CONFIG_DIR / "nightly_tidy.lock"


def run_nightly_tidy() -> dict:
    state = load_heartbeat_state()
    res = run_nightly_tidy_phase(state=state)
    save_heartbeat_state(state)
    return res


def main() -> None:
    lock_fh = acquire_single_instance_lock(LOCK_PATH, logger, exit_on_fail=False)
    if lock_fh is None:
        logger.warning("Istanza nightly_tidy già in esecuzione, uscita.")
        return
    try:
        logger.info("=== Avvio riordino notturno (wrapper brain.heartbeat) ===")
        run_nightly_tidy()
    finally:
        lock_fh.close()


if __name__ == "__main__":
    main()
