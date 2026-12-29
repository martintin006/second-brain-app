import logging
import os
import sys
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

DEFAULT_CONFIG = Path(os.getenv("CONFIG_DIR", str(Path.home() / "second-brain-config"))).resolve()
load_dotenv(DEFAULT_CONFIG / ".env")

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"].strip()
MODEL_ID = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
FALLBACK_MODEL_ID = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite").strip()

REPO_DIR = Path(os.environ["REPO_DIR"]).resolve()
CONFIG_DIR = Path(os.environ["CONFIG_DIR"]).resolve()
OUTBOX_DIR = CONFIG_DIR / "outbox"

_raw_chats = os.getenv("ALLOWED_CHAT_IDS", "").strip()
ALLOWED_CHAT_IDS: set[int] = {
    int(cid.strip()) for cid in _raw_chats.split(",") if cid.strip()
}

_w_chat = os.getenv("WORKER_CHAT_ID", "").strip()
_w_thread = os.getenv("WORKER_THREAD_ID", "").strip()
WORKER_CHAT_ID: int | None = int(_w_chat) if _w_chat else None
WORKER_THREAD_ID: int | None = int(_w_thread) if _w_thread else None

_b_chat = os.getenv("BRIEF_CHAT_ID", "").strip()
_b_thread = os.getenv("BRIEF_THREAD_ID", "").strip()
if _b_chat:
    BRIEF_CHAT_ID: int = int(_b_chat)
    BRIEF_THREAD_ID: int | None = int(_b_thread) if _b_thread else None
elif WORKER_CHAT_ID is not None:
    BRIEF_CHAT_ID = WORKER_CHAT_ID
    BRIEF_THREAD_ID = int(_b_thread) if _b_thread else WORKER_THREAD_ID
else:
    BRIEF_CHAT_ID = ALLOWED_USER_ID
    BRIEF_THREAD_ID = int(_b_thread) if _b_thread else None

_a_chat = os.getenv("ALERT_CHAT_ID", "").strip()
_a_thread = os.getenv("ALERT_THREAD_ID", "").strip()
ALERT_CHAT_ID: int = int(_a_chat) if _a_chat else ALLOWED_USER_ID
ALERT_THREAD_ID: int | None = int(_a_thread) if _a_thread else None

BATTERY_TEMP_ALERT_C = float(os.getenv("BATTERY_TEMP_ALERT_C", "42.0"))
BATTERY_LOW_ALERT_PCT = int(os.getenv("BATTERY_LOW_ALERT_PCT", "30"))
ALERT_COOLDOWN_SECONDS = int(os.getenv("ALERT_COOLDOWN_SECONDS", "3600"))
ALERT_CHECK_INTERVAL_SECONDS = int(os.getenv("ALERT_CHECK_INTERVAL_SECONDS", "600"))

GEMINI_EMBEDDING_MODEL = os.getenv("GEMINI_EMBEDDING_MODEL", "text-embedding-004").strip()

LLAMA_URL = os.getenv("LLAMA_API_URL", "http://127.0.0.1:8080/v1/chat/completions").strip()
LLAMA_HEALTH_URL = os.getenv("LLAMA_HEALTH_URL", "http://127.0.0.1:8080/health").strip()

_mmproj_raw = os.getenv("LLAMA_MMPROJ_PATH", "").strip()
LLAMA_MMPROJ_PATH: Path | None = Path(_mmproj_raw).expanduser() if _mmproj_raw else None

WHISPER_BIN = Path(
    os.getenv("WHISPER_BIN", str(Path.home() / "whisper.cpp" / "build" / "bin" / "whisper-cli"))
).expanduser()
WHISPER_MODEL = Path(
    os.getenv("WHISPER_MODEL", str(Path.home() / "whisper.cpp" / "models" / "ggml-base.bin"))
).expanduser()

DRIVE_BACKUP_FOLDER = os.getenv("DRIVE_BACKUP_FOLDER", "SecondBrain-Backups").strip() or "SecondBrain-Backups"
BACKUP_MAX_LOCAL = max(1, int(os.getenv("BACKUP_MAX_LOCAL", "2")))
BACKUP_GIT_MAX_MB = float(os.getenv("BACKUP_GIT_MAX_MB", "50.0"))
LOG_ROTATE_MAX_BYTES = max(65536, int(os.getenv("LOG_ROTATE_MAX_BYTES", str(5 * 1024 * 1024))))

_cp_raw = os.getenv("ATHLETE_CP_W", "").strip()
ATHLETE_CP_W: float | None = float(_cp_raw) if _cp_raw else None
_lthr_raw = os.getenv("ATHLETE_LTHR", "").strip()
ATHLETE_LTHR: int | None = int(_lthr_raw) if _lthr_raw else None
ATHLETE_MAX_HR = int(os.getenv("ATHLETE_MAX_HR", "190"))
ATHLETE_REST_HR = int(os.getenv("ATHLETE_REST_HR", "55"))
ATHLETE_SEX = os.getenv("ATHLETE_SEX", "M").strip().upper()
if ATHLETE_SEX not in {"M", "F"}:
    ATHLETE_SEX = "M"
GARMIN_BACKFILL_YEARS = max(1, int(os.getenv("GARMIN_BACKFILL_YEARS", "5")))

SANDBOX_DIR = REPO_DIR / "progetti" / "sandbox"
SANDBOX_TIMEOUT_SECONDS = max(1, int(os.getenv("SANDBOX_TIMEOUT_SECONDS", "15")))
SANDBOX_MAX_OUTPUT_CHARS = max(200, int(os.getenv("SANDBOX_MAX_OUTPUT_CHARS", "4000")))

TOPICS_CACHE_FILE = CONFIG_DIR / "topics.json"
OFFSET_FILE = CONFIG_DIR / "telegram_offset.txt"
TOKEN_PATH = CONFIG_DIR / "token.json"
TAINTED_NOTES_PATH = CONFIG_DIR / "tainted_notes.json"
GIT_LOCK_PATH = CONFIG_DIR / "git.lock"
TASK_QUEUE_FILE = CONFIG_DIR / "task_queue.json"
TASK_QUEUE_LOCK = CONFIG_DIR / "task_queue.lock"
AI_MODE_FILE = CONFIG_DIR / "ai_mode.json"
ALERT_STATE_FILE = CONFIG_DIR / "alert_state.json"
ALERT_STATE_LOCK = CONFIG_DIR / "alert_state.lock"
SEARCH_DB_PATH = CONFIG_DIR / "search_index.db"
BACKUPS_DIR = CONFIG_DIR / "backups"
MORNING_BRIEF_LOCK = CONFIG_DIR / "morning_brief.lock"
WEEKLY_BACKUP_LOCK = CONFIG_DIR / "weekly_backup.lock"
HEARTBEAT_STATE_FILE = CONFIG_DIR / "heartbeat_state.json"
HEARTBEAT_LOCK_FILE = CONFIG_DIR / "heartbeat.lock"
HEARTBEAT_LOG_FILE = CONFIG_DIR / "heartbeat.log"
GARMIN_TOKENS_DIR = CONFIG_DIR / "garmin_tokens"
GARMIN_BACKFILL_STATE_FILE = CONFIG_DIR / "garmin_backfill_state.json"
GARMIN_PMC_CACHE_FILE = CONFIG_DIR / "garmin_pmc_cache.json"

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
MAX_ATTACHMENT_MB = float(os.getenv("MAX_ATTACHMENT_MB", "10"))
MAX_DRIVE_CHARS = 15000
MAX_EMAIL_CHARS = 10000
MAX_WEB_CHARS = 15000
MAX_WEB_BYTES = 1_500_000
LOCAL_TZ = ZoneInfo("Europe/Rome")


_EXTRA_SECRETS: set[str] = set()


def register_secret(secret: str) -> None:
    if secret and len(secret) >= 4:
        _EXTRA_SECRETS.add(secret)


class _SecretMaskFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for secret in (BOT_TOKEN, GEMINI_API_KEY, *_EXTRA_SECRETS):
            if secret and secret in msg:
                msg = msg.replace(secret, "***REDACTED***")
        record.msg = msg
        record.args = ()
        return True


def setup_logger(
    name: str,
    fmt: str = "%(asctime)s [%(levelname)s] %(message)s",
    log_file: Path | None = None,
) -> logging.Logger:
    logging.basicConfig(level=logging.INFO, format=fmt)
    log = logging.getLogger(name)
    if not any(isinstance(f, _SecretMaskFilter) for f in log.filters):
        log.addFilter(_SecretMaskFilter())
    if log_file is not None:
        resolved = str(log_file.resolve())
        has_handler = any(
            isinstance(h, logging.FileHandler) and str(Path(h.baseFilename).resolve()) == resolved
            for h in log.handlers
        )
        if not has_handler:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.FileHandler(log_file, encoding="utf-8")
            fh.setFormatter(logging.Formatter(fmt))
            fh.addFilter(_SecretMaskFilter())
            log.addHandler(fh)
    return log


def acquire_single_instance_lock(lock_path: Path, logger: logging.Logger, exit_on_fail: bool = True):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if exit_on_fail:
            logger.error(f"Un'altra istanza ({lock_path.name}) è già attiva! Chiusura.")
            sys.exit(1)
        fh.close()
        return None
    return fh
