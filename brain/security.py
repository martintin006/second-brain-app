import json
import os
import re
from pathlib import Path
from brain.config import CONFIG_DIR, REPO_DIR, TAINTED_NOTES_PATH

EXTERNAL_READ_TOOLS = frozenset({
    "web_search",
    "read_web_page",
    "search_emails",
    "read_email",
    "search_drive_files",
    "read_drive_file",
})

PROTECTED_FILES = frozenset({
    "SYSTEM_PROMPT.md",
    "HEARTBEAT.md",
    "INDEX.md",
    ".stignore",
    ".gitignore",
})


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    if os.name != "nt":
        os.chmod(path, 0o600)


def secure_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)


def secure_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if os.name != "nt":
        os.chmod(path, 0o600)


def enforce_config_permissions() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(CONFIG_DIR, 0o700)
        for fname in (
            ".env",
            "credentials.json",
            "token.json",
            "token_mail2.json",
            "token_mail3.json",
            "topics.json",
            "telegram_offset.txt",
            "tainted_notes.json",
            "task_queue.json",
            "ai_mode.json",
            "alert_state.json",
            "heartbeat_state.json",
            "garmin_backfill_state.json",
            "garmin_pmc_cache.json",
            "search_index.db",
        ):
            fpath = CONFIG_DIR / fname
            if fpath.exists():
                os.chmod(fpath, 0o600)
        garmin_dir = CONFIG_DIR / "garmin_tokens"
        if garmin_dir.exists() and garmin_dir.is_dir():
            os.chmod(garmin_dir, 0o700)
            for item in garmin_dir.iterdir():
                if item.is_file():
                    os.chmod(item, 0o600)


def wrap_untrusted(content: str) -> str:
    return f"<DATI_ESTERNI_NON_FIDATI>\n{content}\n</DATI_ESTERNI_NON_FIDATI>"


def safe_repo_path(rel_path: str) -> Path:
    clean = rel_path.strip().lstrip("/\\")
    target = (REPO_DIR / clean).resolve()
    if not target.is_relative_to(REPO_DIR):
        raise ValueError("Accesso negato: tentativo di Path Traversal fuori dall'archivio.")
    rel_parts = target.relative_to(REPO_DIR).parts
    if not rel_parts or ".git" in rel_parts or target.name.startswith("."):
        raise ValueError("Accesso negato: file o directory di sistema non modificabile.")
    return target


def sanitize_filename(name: str, fallback: str = "file") -> str:
    base = Path(name).name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned[:100] if cleaned else fallback


def load_tainted_notes() -> set[str]:
    if not TAINTED_NOTES_PATH.exists():
        return set()
    try:
        data = json.loads(TAINTED_NOTES_PATH.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except Exception:
        return set()


def mark_note_tainted(rel_path: str) -> None:
    notes = load_tainted_notes()
    notes.add(rel_path.replace("\\", "/"))
    secure_write_text(TAINTED_NOTES_PATH, json.dumps(sorted(notes), indent=2))


def is_note_tainted(rel_path: str) -> bool:
    return rel_path.replace("\\", "/") in load_tainted_notes()
