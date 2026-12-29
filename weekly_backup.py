import os
import sys
import tarfile
from datetime import datetime
from pathlib import Path
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from brain.config import (  # noqa: E402
    ALLOWED_USER_ID,
    BACKUP_GIT_MAX_MB,
    BACKUP_MAX_LOCAL,
    BACKUPS_DIR,
    DRIVE_BACKUP_FOLDER,
    LOCAL_TZ,
    REPO_DIR,
    TOKEN_PATH,
    WEEKLY_BACKUP_LOCK,
    acquire_single_instance_lock,
    setup_logger,
)
from brain.security import secure_write_text  # noqa: E402
from brain.telegram_client import send_message  # noqa: E402

logger = setup_logger("weekly-backup")


def get_dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if fpath.is_file() and not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                continue
    return total


def _should_exclude_tarinfo(tarinfo: tarfile.TarInfo, exclude_git: bool) -> bool:
    parts = Path(tarinfo.name).parts
    base = Path(tarinfo.name).name
    if exclude_git and ".git" in parts:
        return True
    if "garmin_data" in parts:
        return True
    if base.startswith(".syncthing.") or base.endswith(".tmp"):
        return True
    return False


def create_local_backup(
    repo_dir: Path = REPO_DIR,
    backups_dir: Path = BACKUPS_DIR,
    git_max_mb: float = BACKUP_GIT_MAX_MB,
    max_local: int = BACKUP_MAX_LOCAL,
) -> dict:
    """Crea archivio .tar.gz escludendo .syncthing.*, *.tmp e .git se supera git_max_mb, mantenendo gli ultimi max_local."""
    if not repo_dir.exists():
        raise RuntimeError(f"Cartella memoria non trovata: {repo_dir}")

    backups_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(backups_dir, 0o700)

    git_dir = repo_dir / ".git"
    git_size_bytes = get_dir_size_bytes(git_dir)
    exclude_git = git_size_bytes > int(git_max_mb * 1024 * 1024)

    stamp = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
    archive_path = backups_dir / f"second_brain_backup_{stamp}.tar.gz"

    def _filter(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
        return None if _should_exclude_tarinfo(ti, exclude_git) else ti

    with tarfile.open(archive_path, "w:gz") as tar:
        tar.add(repo_dir, arcname=repo_dir.name, filter=_filter)

    if os.name != "nt":
        os.chmod(archive_path, 0o600)

    removed_old: list[str] = []
    existing = sorted(
        backups_dir.glob("second_brain_backup_*.tar.gz"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old_file in existing[max_local:]:
        try:
            old_file.unlink()
            removed_old.append(old_file.name)
        except OSError:
            continue

    size_mb = archive_path.stat().st_size / (1024 * 1024)
    return {
        "archive_path": archive_path,
        "size_mb": size_mb,
        "git_size_mb": git_size_bytes / (1024 * 1024),
        "excluded_git": exclude_git,
        "removed_old": removed_old,
    }


def _load_drive_creds_unrestricted(token_path: Path = TOKEN_PATH) -> Credentials:
    """Carica token.json preservando gli scope effettivi presenti nel file (senza forzare override)."""
    if not token_path.exists():
        raise FileNotFoundError(f"token.json non trovato in {token_path}")
    creds = Credentials.from_authorized_user_file(str(token_path))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        secure_write_text(token_path, creds.to_json())
    if not creds.valid:
        raise RuntimeError("Credenziali Google non valide o scadute.")
    return creds


def _get_or_create_drive_folder(service, folder_name: str) -> str:
    safe_name = folder_name.replace("'", "\\'")
    q = (
        f"name = '{safe_name}' and "
        "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    res = service.files().list(q=q, pageSize=5, fields="files(id, name)").execute()
    files = res.get("files", [])
    if files:
        return files[0]["id"]

    meta = {"name": folder_name, "mimeType": "application/vnd.google-apps.folder"}
    created = service.files().create(body=meta, fields="id").execute()
    return created["id"]


def upload_backup_to_drive(
    archive_path: Path,
    folder_name: str = DRIVE_BACKUP_FOLDER,
    token_path: Path = TOKEN_PATH,
) -> dict:
    """Carica il backup .tar.gz su Google Drive gestendo esplicitamente HTTP 403 insufficientPermissions."""
    try:
        creds = _load_drive_creds_unrestricted(token_path)
        service = build("drive", "v3", credentials=creds)
        folder_id = _get_or_create_drive_folder(service, folder_name)
        file_meta = {"name": archive_path.name, "parents": [folder_id]}
        media = MediaFileUpload(str(archive_path), mimetype="application/gzip", resumable=True)
        uploaded = service.files().create(body=file_meta, media_body=media, fields="id, name").execute()
        return {"uploaded": True, "file_id": uploaded.get("id"), "error_type": None, "message": "ok"}
    except HttpError as exc:
        status_raw = getattr(exc.resp, "status", None)
        try:
            status = int(status_raw) if status_raw is not None else None
        except (TypeError, ValueError):
            status = None
        content_raw = getattr(exc, "content", b"") or b""
        content_txt = content_raw.decode("utf-8", errors="ignore") if isinstance(content_raw, (bytes, bytearray)) else str(content_raw)
        body_txt = f"{exc} {content_txt}"
        is_insufficient = status == 403 and (
            "insufficientPermissions" in body_txt
            or "insufficientFilePermissions" in body_txt
            or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in body_txt
        )
        if is_insufficient:
            return {
                "uploaded": False,
                "file_id": None,
                "error_type": "insufficient_scope",
                "message": (
                    "Upload Drive saltato (HTTP 403 insufficientPermissions): "
                    "token.json attuale ha probabilmente solo lo scope drive.readonly. "
                    "Per abilitare l'upload cloud su 'SecondBrain-Backups', rigenera token.json "
                    "includendo lo scope https://www.googleapis.com/auth/drive.file."
                ),
            }
        return {
            "uploaded": False,
            "file_id": None,
            "error_type": "http_error",
            "message": f"Errore HTTP Drive ({status}): {body_txt[:300]}",
        }
    except Exception as exc:
        return {
            "uploaded": False,
            "file_id": None,
            "error_type": "other",
            "message": f"Errore upload Drive ({type(exc).__name__}): {exc}",
        }


def run_weekly_backup() -> dict:
    """Thin wrapper retrocompatibile: delega l'orchestrazione silenziosa a brain.heartbeat."""
    from brain.heartbeat import load_heartbeat_state, run_weekly_backup_phase, save_heartbeat_state

    state = load_heartbeat_state()
    res = run_weekly_backup_phase(state=state)
    save_heartbeat_state(state)
    return res


def main() -> None:
    lock_fh = acquire_single_instance_lock(WEEKLY_BACKUP_LOCK, logger, exit_on_fail=False)
    if lock_fh is None:
        logger.warning("Istanza weekly_backup già in esecuzione, uscita.")
        return

    logger.info("=== Avvio backup settimanale ===")
    try:
        run_weekly_backup()
    except Exception as exc:
        logger.exception("Errore fatale durante il backup settimanale")
        send_message(
            ALLOWED_USER_ID,
            f"Errore durante il backup settimanale: {exc}",
            disable_notification=True,
        )


if __name__ == "__main__":
    main()
