"""Entrypoint unificato Heartbeat H24 invocabile da crond (ogni 30 min) o manualmente."""
import argparse
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from brain.config import (  # noqa: E402
    HEARTBEAT_LOCK_FILE,
    acquire_single_instance_lock,
    setup_logger,
)
from brain.heartbeat import (  # noqa: E402
    format_heartbeat_status,
    run_heartbeat,
    set_heartbeat_paused,
)

VALID_PHASES = (
    "nightly_garmin",
    "nightly_tidy",
    "weekly_backup",
    "morning_brief",
    "morning_garmin",
    "daytime_check",
)

logger = setup_logger("heartbeat-cli")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Secondo Cervello — Heartbeat unificato H24")
    parser.add_argument("--force", action="store_true", help="Ignora le finestre orarie e il cooldown 2h.")
    parser.add_argument(
        "--only",
        choices=VALID_PHASES,
        default=None,
        help="Esegue soltanto la fascia/routine indicata.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Simula senza scrivere stato o inviare notifiche.")
    parser.add_argument("--status", action="store_true", help="Mostra stato corrente dell'Heartbeat.")
    parser.add_argument("--pause", action="store_true", help="Sospende le esecuzioni automatiche.")
    parser.add_argument("--resume", action="store_true", help="Riattiva le esecuzioni automatiche.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.pause:
        set_heartbeat_paused(True)
        print("Heartbeat messo in pausa.")
        return 0
    if args.resume:
        set_heartbeat_paused(False)
        print("Heartbeat riattivato.")
        return 0
    if args.status:
        print(format_heartbeat_status())
        return 0

    lock_fh = acquire_single_instance_lock(HEARTBEAT_LOCK_FILE, logger, exit_on_fail=False)
    if lock_fh is None:
        logger.info("Un'altra istanza heartbeat.py è già attiva, uscita silenziosa.")
        return 0

    try:
        res = run_heartbeat(force=args.force, only=args.only, dry_run=args.dry_run)
        executed = res.get("executed") or []
        if executed:
            logger.info(f"Heartbeat completato | executed={executed}")
        return 0
    except Exception:
        logger.exception("Errore fatale durante il ciclo Heartbeat")
        return 1
    finally:
        lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
