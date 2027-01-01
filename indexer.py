import hashlib
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from brain.config import CONFIG_DIR, REPO_DIR, setup_logger

VAULT_DB_PATH = CONFIG_DIR / "vault_index.db"
VAULT_DIR = Path(os.getenv("VAULT_DIR", str(REPO_DIR)))
HASH_TABLE_NAME = "vault_hashes"
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".obsidian",
        ".syncthing",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".idea",
        ".vscode",
    }
)
HASH_CHUNK_SIZE = 65536

logger = setup_logger("vault-indexer")


def init_vault_db():
    """Initialize the SQLite FTS5 database for the vault."""
    try:
        # Ensure CONFIG_DIR exists
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)

        # Ensure the database directory exists (VAULT_DB_PATH may be patched)
        db_parent = Path(VAULT_DB_PATH).parent
        if str(db_parent) not in ("", "."):
            db_parent.mkdir(parents=True, exist_ok=True)

        # Connect to the database
        conn = sqlite3.connect(VAULT_DB_PATH)
        cursor = conn.cursor()

        # Create the FTS5 virtual table
        create_table_sql = """
        CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
            file_path UNINDEXED,
            title,
            tags,
            content,
            updated_at UNINDEXED
        ) tokenizer='unicode61'
        """
        cursor.execute(create_table_sql)

        # Create the content-hash table used for incremental indexing
        create_hashes_sql = """
        CREATE TABLE IF NOT EXISTS vault_hashes (
            file_path TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            mtime REAL NOT NULL DEFAULT 0,
            indexed_at TEXT NOT NULL DEFAULT ''
        )
        """
        cursor.execute(create_hashes_sql)
        conn.commit()
        logger.info("Vault database initialized successfully.")
    except Exception as e:
        logger.error(f"Error initializing vault database: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def compute_file_hash(file_path) -> str:
    """
    Return the SHA-256 hex digest of the raw bytes of ``file_path``.

    The file is read in binary mode in ``HASH_CHUNK_SIZE`` chunks so that large
    notes never need to be fully loaded in memory.  If the file cannot be read
    the underlying ``OSError`` is propagated: callers are expected to guard the
    call with ``Path.exists()``.
    """
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_text_hash(content: str) -> str:
    """Return the SHA-256 hex digest of a UTF-8 encoded string."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _normalize_key(file_path) -> str:
    """
    Normalise a path so it can be used as the primary key of ``vault_hashes``.

    Note: ``vault_fts.file_path`` keeps storing exactly what the caller passed,
    to preserve the historical behaviour of the index.
    """
    return str(file_path).strip().lstrip("/\\").replace("\\", "/")


def get_stored_hash(file_path) -> "str | None":
    """Return the stored content hash for ``file_path`` or ``None`` if absent."""
    init_vault_db()
    key = _normalize_key(file_path)
    conn = sqlite3.connect(VAULT_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT content_hash FROM {HASH_TABLE_NAME} WHERE file_path = ?",
            (key,),
        )
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def needs_reindex(file_path) -> bool:
    """
    Decide whether ``file_path`` must be re-indexed.

    The decision is based exclusively on the SHA-256 content hash: the mtime is
    never consulted, so touching a file without changing its bytes is a no-op.
    A missing file returns ``False`` (there is nothing to index).
    """
    path = Path(file_path)
    if not path.exists():
        return False

    stored_hash = get_stored_hash(file_path)
    if stored_hash is None:
        return True

    try:
        current_hash = compute_file_hash(file_path)
    except OSError:
        return True

    return current_hash != stored_hash


def record_hash(file_path, content_hash: str, size_bytes: int = 0, mtime: float = 0.0) -> None:
    """Insert or update the stored hash row for ``file_path``."""
    init_vault_db()
    key = _normalize_key(file_path)
    conn = sqlite3.connect(VAULT_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute(
            f"""
            INSERT INTO {HASH_TABLE_NAME}
                (file_path, content_hash, size_bytes, mtime, indexed_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                content_hash=excluded.content_hash,
                size_bytes=excluded.size_bytes,
                mtime=excluded.mtime,
                indexed_at=excluded.indexed_at
            """,
            (
                key,
                content_hash,
                int(size_bytes),
                float(mtime),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def clear_hash(file_path) -> None:
    """Remove the stored hash row for ``file_path`` (no-op when absent)."""
    init_vault_db()
    key = _normalize_key(file_path)
    conn = sqlite3.connect(VAULT_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute(f"DELETE FROM {HASH_TABLE_NAME} WHERE file_path = ?", (key,))
        conn.commit()
    finally:
        conn.close()


def upsert_document(
    file_path: str,
    title: str,
    tags: str,
    content: str,
    updated_at: str,
    content_hash: "str | None" = None,
):
    """
    Insert or update a document in the vault index.

    ``content_hash`` is optional: when it is ``None`` the hash is derived from
    the ``content`` string via :func:`compute_text_hash`.  Callers that scan
    real files pass the bytes-based hash explicitly so both never disagree.
    """
    try:
        conn = sqlite3.connect(VAULT_DB_PATH)
        cursor = conn.cursor()

        # Delete existing entry to prevent duplicates
        delete_sql = "DELETE FROM vault_fts WHERE file_path = ?"
        cursor.execute(delete_sql, (file_path,))

        # Insert new document
        insert_sql = """
        INSERT INTO vault_fts (file_path, title, tags, content, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """
        cursor.execute(insert_sql, (file_path, title, tags, content, updated_at))
        conn.commit()
        logger.debug(f"Document upserted: {file_path}")
    except Exception as e:
        logger.error(f"Error upserting document {file_path}: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()

    # Keep the hash table in sync with the index (outside the FTS transaction).
    record_hash(file_path, content_hash or compute_text_hash(content))


def delete_document(file_path: str):
    """
    Delete a document from the vault index.
    """
    try:
        conn = sqlite3.connect(VAULT_DB_PATH)
        cursor = conn.cursor()

        delete_sql = "DELETE FROM vault_fts WHERE file_path = ?"
        cursor.execute(delete_sql, (file_path,))
        conn.commit()
        logger.debug(f"Document deleted: {file_path}")
    except Exception as e:
        logger.error(f"Error deleting document {file_path}: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()

    # Never leave orphan hash rows behind.
    clear_hash(file_path)


def query_vault(search_term: str, limit: int = 10):
    """
    Search documents in the vault index.
    """
    if not search_term or not search_term.strip():
        return []

    try:
        conn = sqlite3.connect(VAULT_DB_PATH)
        cursor = conn.cursor()

        # Use MATCH with bm25 ranking
        select_sql = """
        SELECT file_path, title, tags, snippet(vault_fts, 0, '<b>', '</b>', '...', 20) as content_snippet
        FROM vault_fts
        WHERE vault_fts MATCH ?
        ORDER BY bm25(vault_fts)
        LIMIT ?
        """
        cursor.execute(select_sql, (search_term, limit))
        results = cursor.fetchall()

        # Convert to list of dictionaries
        return [
            {
                "file_path": row[0],
                "title": row[1],
                "tags": row[2],
                "content": row[3]
            }
            for row in results
        ]
    except Exception as e:
        logger.error(f"Error querying vault: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def _strip_quotes(value: str) -> str:
    """Remove one layer of surrounding quotes from a frontmatter value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value.strip()


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """
    Parse a very simple ``key: value`` YAML-ish frontmatter block.

    Returns ``(meta_dict, body)`` where ``body`` is everything after the closing
    delimiter, or the whole text when no frontmatter is present.  This function
    never raises.
    """
    try:
        if not isinstance(text, str):
            return {}, text

        lines = text.splitlines()
        if not lines or lines[0].strip() != "---":
            return {}, text

        end_index = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_index = idx
                break
        if end_index is None:
            return {}, text

        meta: dict = {}
        for raw_line in lines[1:end_index]:
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            key, _, value = line.partition(":")
            key = key.strip()
            if not key:
                continue
            meta[key] = _strip_quotes(value.strip())

        # Preserve the exact body (including its leading newline).
        offset = sum(len(line) + 1 for line in lines[:end_index])
        body = text[offset:]
        return meta, body
    except Exception:
        return {}, text


def extract_title(file_path, content: str) -> str:
    """
    Derive a human readable title from frontmatter, a markdown heading or the
    file stem (in this order of preference).
    """
    try:
        meta, _ = _parse_frontmatter(content if isinstance(content, str) else "")
        title = (meta.get("title") or "").strip()
        if title:
            return title[:200]

        for line in (content or "").splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                heading = stripped[2:].strip()
                if heading:
                    return heading[:200]

        stem = Path(file_path).stem.replace("_", " ").replace("-", " ").strip()
        return (stem or Path(file_path).name)[:200]
    except Exception:
        try:
            return Path(file_path).stem[:200]
        except Exception:
            return ""


def extract_tags(content: str) -> str:
    """
    Extract tags from frontmatter (``tags`` or ``tag``) and return them as a
    comma separated string.  Returns ``""`` when nothing is found.
    """
    try:
        meta, _ = _parse_frontmatter(content if isinstance(content, str) else "")
        raw = meta.get("tags")
        if raw is None:
            raw = meta.get("tag")
        if raw is None:
            return ""

        value = str(raw).strip()
        if not value:
            return ""

        if value.startswith("[") and value.endswith("]"):
            value = value[1:-1]
            parts = [item.strip() for item in value.split(",")]
        else:
            parts = [item.strip() for item in value.split(",")]

        cleaned = []
        for part in parts:
            item = _strip_quotes(part).strip()
            if item:
                cleaned.append(item)
        return ", ".join(cleaned)
    except Exception:
        return ""


def iter_markdown_files(vault_dir=None):
    """
    Yield ``Path`` objects for every markdown file under ``vault_dir``.

    Excluded directories, symlinks, non-files and dot-files are skipped.  The
    results are sorted so that indexing is deterministic.
    """
    root = Path(vault_dir) if vault_dir is not None else VAULT_DIR
    try:
        candidates = list(root.rglob("*.md"))
    except OSError as exc:
        logger.warning(f"Unable to scan vault directory {root}: {type(exc).__name__}")
        return

    results = []
    for path in candidates:
        try:
            if not path.is_file() or path.is_symlink():
                continue
        except OSError:
            continue
        if path.name.startswith("."):
            continue
        if any(part in EXCLUDED_DIR_NAMES for part in path.parts):
            continue
        results.append(path)

    for path in sorted(results, key=lambda p: str(p)):
        yield path


def _lookup_original_path(key: str, root: Path) -> str:
    """Resolve the original (un-normalised) path stored in ``vault_fts``."""
    try:
        conn = sqlite3.connect(VAULT_DB_PATH)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT file_path FROM vault_fts WHERE file_path = ?", (key,))
            row = cursor.fetchone()
            if row and row[0]:
                return str(row[0])
        finally:
            conn.close()
    except Exception as exc:
        logger.debug(f"Unable to resolve original path for {key}: {type(exc).__name__}")
    return str(root / key)


def index_vault(vault_dir=None, force: bool = False) -> dict:
    """
    Incrementally index every markdown file of the vault.

    Only files that are new or whose SHA-256 content hash changed are indexed;
    files that merely changed mtime are skipped.  Files that disappeared from
    disk are removed from the index together with their hash row.
    """
    root = Path(vault_dir) if vault_dir is not None else VAULT_DIR

    init_vault_db()

    stats = {"indexed": 0, "skipped": 0, "removed": 0, "total": 0, "errors": 0}

    if not root.exists():
        logger.warning(f"Vault directory does not exist: {root}")
        return stats

    disk_files = list(iter_markdown_files(root))
    disk_keys = {_normalize_key(str(p.relative_to(root))) for p in disk_files}

    # --- Remove documents whose file disappeared from disk -----------------
    stored_keys = []
    try:
        conn = sqlite3.connect(VAULT_DB_PATH)
        try:
            cursor = conn.cursor()
            cursor.execute(f"SELECT file_path FROM {HASH_TABLE_NAME}")
            stored_keys = [str(row[0]) for row in cursor.fetchall()]
        finally:
            conn.close()
    except Exception as exc:
        logger.warning(f"Unable to read stored hashes: {type(exc).__name__}")

    stale = [key for key in stored_keys if key not in disk_keys]
    removed_ok = []
    for key in stale:
        original_path = _lookup_original_path(key, root)
        try:
            delete_document(original_path)
            removed_ok.append(key)
        except Exception as exc:
            logger.warning(f"Error removing deleted document {key}: {type(exc).__name__}")
            stats["errors"] += 1

    # --- Index / skip files present on disk --------------------------------
    for path in disk_files:
        rel = _normalize_key(str(path.relative_to(root)))
        try:
            if not force and not needs_reindex(path):
                stats["skipped"] += 1
                continue

            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="replace")
            file_hash = hashlib.sha256(raw).hexdigest()
            mtime = path.stat().st_mtime

            meta, body = _parse_frontmatter(text)
            title = extract_title(path, text)
            tags = extract_tags(text)
            updated_at = datetime.fromtimestamp(mtime).isoformat(timespec="seconds")

            upsert_document(
                str(path),
                title,
                tags,
                text,
                updated_at,
                content_hash=file_hash,
            )
            stats["indexed"] += 1
        except Exception as exc:
            logger.warning(
                f"Error indexing {path.name}: {type(exc).__name__}"
            )
            stats["errors"] += 1

    stats["removed"] = len(removed_ok)
    stats["total"] = len(disk_files)
    return stats


def main() -> int:
    """CLI entry point: initialize the database and index the vault."""
    init_vault_db()
    stats = index_vault()
    logger.info(
        "Vault indexing complete: indexed={indexed} skipped={skipped} "
        "removed={removed} total={total} errors={errors}".format(**stats)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
