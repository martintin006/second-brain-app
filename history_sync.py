"""
Entrypoint CLI pianificato via crond (es. 02:15) sull'HONOR 90 per acquisire
silenziosamente la cronologia Opera (Syncthing) e Google Takeout (Drive).

Rispetta la Regola del Silenzio Intelligente: invia una notifica Telegram
silenziosa SOLO in caso di errore critico (es. token.json scaduto).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]

from brain.history_tools import HistorySyncCriticalError, sync_history


def _setup_logging(config_dir: Path) -> logging.Logger:
    config_dir.mkdir(parents=True, exist_ok=True)
    log_path = config_dir / "history_sync.log"

    # Rotazione leggera oltre 1 MB
    if log_path.exists() and log_path.stat().st_size > 1_048_576:
        backup_log = config_dir / "history_sync.log.1"
        try:
            log_path.replace(backup_log)
        except OSError:
            pass

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    return logging.getLogger("history_sync")


def _notify_critical_error(message: str, logger: logging.Logger) -> None:
    """Invia un avviso silenzioso su Telegram solo in caso di errore critico."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = (
        os.getenv("WORKER_CHAT_ID", "").strip()
        or os.getenv("ALLOWED_USER_ID", "").strip()
    )
    thread_id = os.getenv("WORKER_THREAD_ID", "").strip()

    if not token or not chat_id:
        logger.warning("Impossibile inviare alert Telegram: TELEGRAM_BOT_TOKEN o chat_id mancanti.")
        return

    try:
        import requests

        payload: dict[str, object] = {
            "chat_id": int(chat_id),
            "text": f"⚠️ Secondo Cervello — Errore critico History Sync:\n{message}",
            "disable_notification": True,
        }
        if thread_id and chat_id.startswith("-"):
            payload["message_thread_id"] = int(thread_id)

        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=15,
        )
    except Exception as exc:
        logger.error("Invio notifica errore Telegram fallito: %s", exc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sincronizzazione cronologia web Secondo Cervello")
    parser.add_argument(
        "--no-distill",
        action="store_true",
        help="Aggiorna solo web_history/YYYY-MM.md senza accodare pagine al Cuoco locale",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Esegue parsing e filtri senza scrivere file su disco",
    )
    args = parser.parse_args()

    config_dir = Path(
        os.getenv("CONFIG_DIR", str(Path.home() / "second-brain-config"))
    ).expanduser().resolve()
    if load_dotenv is not None and (config_dir / ".env").exists():
        load_dotenv(config_dir / ".env", override=False)

    logger = _setup_logging(config_dir)

    lock_path = config_dir / "history_sync.lock"
    lock_fh = lock_path.open("w", encoding="utf-8")
    try:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.info("Un'altra istanza di history_sync.py è già in esecuzione. Uscita.")
                return 0

        summary = sync_history(distill=not args.no_distill, dry_run=args.dry_run)
        logger.info(
            "History sync completato | opera_raw=%d | takeout_raw=%d (zip=%d) | nuove_uniche=%d | righe_scritte=%d | distill_accodate=%d | dry_run=%s",
            summary["opera_raw"],
            summary["takeout_raw"],
            summary["takeout_archives"],
            summary["unique_new"],
            summary["written_rows"],
            summary["distilled_queued"],
            summary["dry_run"],
        )
        return 0
    except HistorySyncCriticalError as crit_exc:
        logger.error("Errore critico history_sync: %s", crit_exc)
        _notify_critical_error(str(crit_exc), logger)
        return 2
    except Exception as exc:
        logger.exception("Errore imprevisto durante history_sync: %s", exc)
        return 1
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())