import os
import subprocess
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from brain.config import DRY_RUN, GIT_LOCK_PATH, LOCAL_TZ, MAX_ATTACHMENT_MB, REPO_DIR
from brain.hybrid_search import index_note, remove_note_from_index, search_hybrid
from brain.security import PROTECTED_FILES, safe_repo_path, sanitize_filename

_THREAD_GIT_LOCK = threading.Lock()


@contextmanager
def git_repo_lock():
    """Lock cross-platform per serializzare le operazioni Git locali."""
    with _THREAD_GIT_LOCK:
        GIT_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(GIT_LOCK_PATH, "a+", encoding="utf-8") as lock_file:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def save_attachment_to_repo(orig_filename: str, raw_bytes: bytes) -> Optional[str]:
    """Salva l'allegato originale in allegati/YYYY-MM/ se entro MAX_ATTACHMENT_MB."""
    max_bytes = int(MAX_ATTACHMENT_MB * 1024 * 1024)
    if max_bytes <= 0 or len(raw_bytes) > max_bytes:
        return None
    now = datetime.now(LOCAL_TZ)
    month_dir = REPO_DIR / "allegati" / now.strftime("%Y-%m")
    month_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(orig_filename, fallback="allegato.bin")
    stamped_name = f"{now.strftime('%Y%m%d_%H%M%S')}_{safe_name}"
    dest = (month_dir / stamped_name).resolve()
    if not dest.is_relative_to(REPO_DIR):
        raise ValueError("Percorso allegato non valido.")
    dest.write_bytes(raw_bytes)
    return str(dest.relative_to(REPO_DIR)).replace("\\", "/")


def _has_git_remote() -> bool:
    res = subprocess.run(["git", "remote"], cwd=REPO_DIR, capture_output=True, text=True, check=False)
    return bool(res.stdout.strip())


def _git_pull_unlocked() -> None:
    if not _has_git_remote():
        return
    subprocess.run(
        ["git", "pull", "--rebase", "--autostash"],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
        check=False,
    )


def _git_commit_push_unlocked(commit_msg: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=REPO_DIR, check=True)
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
        check=True,
    )
    if not status.stdout.strip():
        return "Nessuna modifica da registrare."
    subprocess.run(["git", "commit", "-m", commit_msg], cwd=REPO_DIR, check=True)
    if not _has_git_remote():
        return "Salvato in locale (sincronizzato via Syncthing)."
    push = subprocess.run(["git", "push"], cwd=REPO_DIR, capture_output=True, text=True, check=False)
    if push.returncode != 0:
        return f"Commit locale eseguito, errore push remoto: {push.stderr.strip()}"
    return "Sincronizzato su repository remoto."


def prepare_undo() -> dict:
    """Verifica che l'ultimo commit riguardi solo note .md e prepara i dettagli per /undo."""
    with git_repo_lock():
        rev = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD~1"],
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
        )
        if rev.returncode != 0:
            raise ValueError("Nessun commit precedente disponibile da annullare.")

        info = subprocess.run(
            ["git", "log", "-1", "--pretty=%h|%s"],
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        commit_hash, commit_subject = info.split("|", 1)

        files_out = subprocess.run(
            ["git", "show", "--name-only", "--pretty=", "HEAD"],
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        changed_files = [f.strip() for f in files_out.splitlines() if f.strip()]

        if not changed_files:
            raise ValueError("L'ultimo commit non contiene file modificati.")
        for f in changed_files:
            if not f.lower().endswith(".md") or Path(f).name == "SYSTEM_PROMPT.md":
                raise ValueError(
                    f"Blocco sicurezza: l'ultimo commit ({commit_hash}) tocca '{f}', "
                    "che non è una nota Markdown. /undo consentito solo sulle note."
                )

        return {"hash": commit_hash, "subject": commit_subject, "files": changed_files}


def exec_undo() -> str:
    if DRY_RUN:
        return "[DRY-RUN SIMULATO] git revert --no-edit HEAD simulato."
    with git_repo_lock():
        _git_pull_unlocked()
        revert = subprocess.run(
            ["git", "revert", "--no-edit", "HEAD"],
            cwd=REPO_DIR,
            capture_output=True,
            text=True,
        )
        if revert.returncode != 0:
            subprocess.run(["git", "revert", "--abort"], cwd=REPO_DIR, check=False)
            raise RuntimeError(f"Conflitto durante git revert: {revert.stderr.strip()}")
        if not _has_git_remote():
            return "Ultimo commit annullato in locale (git revert)."
        push = subprocess.run(["git", "push"], cwd=REPO_DIR, capture_output=True, text=True)
        if push.returncode != 0:
            return f"Revert locale completato, errore push remoto: {push.stderr.strip()}"
        return "Ultimo commit annullato (git revert) e sincronizzato."


def list_files(subfolder: str = "") -> str:
    """Elenca tutti i file Markdown (.md) presenti nell'archivio o in una sottocartella."""
    base = safe_repo_path(subfolder) if subfolder else REPO_DIR
    if not base.exists():
        return f"La cartella '{subfolder}' non esiste."
    files = sorted(
        str(p.relative_to(REPO_DIR)).replace("\\", "/")
        for p in base.rglob("*.md")
        if ".git" not in p.parts
    )
    return "\n".join(files) if files else "Nessun file Markdown trovato."


def search_notes(query: str, max_results: int = 15) -> str:
    """Cerca nelle note Markdown (.md) usando ricerca ibrida SQLite FTS5 (BM25) + embedding semantici con fallback offline BM25."""
    q = query.strip()
    if not q:
        return "Inserisci una parola chiave valida per la ricerca."
    limit = max(1, min(int(max_results), 30))

    try:
        results, mode = search_hybrid(q, max_results=limit, use_embeddings=True)
        if results:
            header = f"Risultati ricerca ({mode}) per '{q}':"
            lines = [header]
            for r in results:
                lines.append(f"- {r['rel_path']} [score {r['score']:.2f}]: {r['snippet']}")
            return "\n".join(lines)
    except Exception:
        pass

    q_low = q.lower()
    matches = []
    for p in sorted(REPO_DIR.rglob("*.md")):
        if ".git" in p.parts:
            continue
        rel = str(p.relative_to(REPO_DIR)).replace("\\", "/")
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for idx, line in enumerate(lines, start=1):
            if q_low in line.lower():
                matches.append(f"- {rel} (riga {idx}): {line.strip()[:160]}")
                if len(matches) >= limit:
                    return "\n".join(matches)
    return "\n".join(matches) if matches else f"Nessuna corrispondenza trovata nelle note per '{query}'."


def read_file(file_path: str) -> str:
    """Legge il contenuto testuale di un file Markdown nell'archivio."""
    target = safe_repo_path(file_path)
    if target.suffix.lower() != ".md":
        raise ValueError("È consentito leggere esclusivamente file Markdown (.md).")
    if not target.exists() or not target.is_file():
        return f"Errore: il file '{file_path}' non esiste."
    return target.read_text(encoding="utf-8")


def write_file(file_path: str, content: str, commit_message: str) -> str:
    """Crea o sovrascrive un file Markdown (.md) nell'archivio ed esegue il commit Git locale.
    Aggiorna sempre anche gli indici (_INDEX.md e INDEX.md) con chiamate separate a write_file.
    """
    target = safe_repo_path(file_path)
    if target.suffix.lower() != ".md":
        raise ValueError("Sono consentiti esclusivamente file con estensione .md")
    if target.name in {"SYSTEM_PROMPT.md", "HEARTBEAT.md"} or target.suffix.lower() in {".py", ".sh", ".txt"}:
        raise ValueError(f"Il file '{target.name}' è protetto da scrittura.")
    rel_parts = target.relative_to(REPO_DIR).parts
    if rel_parts and rel_parts[0] == "garmin_data":
        raise ValueError(
            "Accesso negato: la cartella 'garmin_data/' è gestita esclusivamente in modo deterministico dai tool Garmin."
        )

    if DRY_RUN:
        return (
            f"[DRY-RUN SIMULATO] Scrittura su '{file_path}' ({len(content)} caratteri) "
            f"con commit '{commit_message}' simulata."
        )

    with git_repo_lock():
        _git_pull_unlocked()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        sync_status = _git_commit_push_unlocked(commit_message or f"Aggiorna {file_path}")
    try:
        index_note(file_path, compute_embedding=False)
    except Exception:
        pass
    return f"File '{file_path}' salvato. {sync_status}"


def delete_file(file_path: str, reason: str) -> str:
    """Richiede conferma umana per eliminare definitivamente un file Markdown dall'archivio."""
    return "INTERCEPTED"


def exec_delete_file(file_path: str, reason: str) -> str:
    target = safe_repo_path(file_path)
    if target.name in PROTECTED_FILES or target.suffix.lower() != ".md":
        raise ValueError(f"Il file '{file_path}' è protetto e non può essere eliminato.")
    rel_parts = target.relative_to(REPO_DIR).parts
    if rel_parts and rel_parts[0] == "garmin_data":
        raise ValueError(
            "Accesso negato: i file in 'garmin_data/' sono gestiti esclusivamente dai tool Garmin."
        )
    if not target.exists():
        return f"Il file '{file_path}' non esiste già."
    if DRY_RUN:
        return f"[DRY-RUN SIMULATO] Eliminazione di '{file_path}' (motivo: {reason}) simulata."

    with git_repo_lock():
        _git_pull_unlocked()
        target.unlink()
        sync_status = _git_commit_push_unlocked(f"Elimina {file_path}: {reason}")
    try:
        remove_note_from_index(file_path)
    except Exception:
        pass
    return f"File '{file_path}' eliminato definitivamente. {sync_status}"
