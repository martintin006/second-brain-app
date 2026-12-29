"""CLI standalone per sincronizzazione recente, backfill storico 5 anni e ricalcolo PMC GoldenCheetah."""
import argparse
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from brain.config import (  # noqa: E402
    CONFIG_DIR,
    GARMIN_BACKFILL_YEARS,
    acquire_single_instance_lock,
    setup_logger,
)
from brain.garmin_tools import (  # noqa: E402
    garmin_get_status,
    recompute_pmc_and_write_wellness,
    run_backfill,
    sync_recent_days,
)

logger = setup_logger("garmin-sync")
LOCK_PATH = CONFIG_DIR / "garmin_sync.lock"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Secondo Cervello — Sync & Backfill Garmin Connect")
    parser.add_argument("--days", type=int, default=2, help="Giorni recenti da sincronizzare (default: 2).")
    parser.add_argument("--backfill", action="store_true", help="Avvia backfill storico cronologico riprendibile.")
    parser.add_argument(
        "--years",
        type=int,
        default=GARMIN_BACKFILL_YEARS,
        help=f"Anni di storico per il backfill (default: {GARMIN_BACKFILL_YEARS}).",
    )
    parser.add_argument("--start-date", default=None, help="Data iniziale backfill YYYY-MM-DD (sovrascrive --years).")
    parser.add_argument("--end-date", default=None, help="Data finale backfill YYYY-MM-DD (default: oggi).")
    parser.add_argument("--reset-checkpoint", action="store_true", help="Ignora checkpoint backfill precedente.")
    parser.add_argument("--recompute-pmc", action="store_true", help="Ricalcola tutta la serie PMC dai soli dati locali.")
    parser.add_argument("--status", action="store_true", help="Mostra stato attuale Garmin & GoldenCheetah.")
    parser.add_argument("--dry-run", action="store_true", help="Simula senza effettuare chiamate API né scritture.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.status:
        print(garmin_get_status())
        return 0

    lock_fh = acquire_single_instance_lock(LOCK_PATH, logger, exit_on_fail=False)
    if lock_fh is None:
        logger.warning("Un'altra istanza garmin_sync.py è già in esecuzione, uscita.")
        return 0

    try:
        if args.recompute_pmc:
            res = recompute_pmc_and_write_wellness()
            print(f"PMC ricalcolato: {res['days']} giorni (ultimo: {res['latest_date']}).")
            return 0

        if args.backfill:
            res = run_backfill(
                years=args.years,
                start_date=args.start_date,
                end_date=args.end_date,
                reset_checkpoint=args.reset_checkpoint,
                dry_run=args.dry_run,
            )
            if args.dry_run:
                print(
                    f"[DRY-RUN] Mesi totali: {res['total_months']} | "
                    f"Da processare: {len(res['pending_months'])}"
                )
            else:
                print(
                    f"Backfill completato | mesi elaborati: {len(res['processed_months'])} | "
                    f"già completati (saltati): {len(res['skipped_months'])} | "
                    f"attività salvate: {res['total_activities']}"
                )
            return 0

        if args.dry_run:
            print(f"[DRY-RUN] Sincronizzerei gli ultimi {args.days} giorni da Garmin Connect.")
            return 0

        res = sync_recent_days(days_back=args.days)
        print(
            f"Sync Garmin completato: {res['synced_days']} giorni, "
            f"{res['activities_count']} attività (ultimo: {res['latest_date']})."
        )
        return 0
    except Exception:
        logger.exception("Errore durante garmin_sync.py")
        return 1
    finally:
        lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
