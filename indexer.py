import hashlib
import logging
import math
import os
import re
import sqlite3
from collections import Counter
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
            updated_at UNINDEXED,
            tokenize='unicode61'
        )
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

        fts_expr = search_term.strip()
        # Allow safe prefix matching for bare single-token queries (e.g. "Perch" -> "Perch*")
        if fts_expr and re.fullmatch(r"\w+", fts_expr, flags=re.UNICODE):
            fts_expr = f"{fts_expr}*"

        # Use MATCH with bm25 ranking (column 3 = content)
        select_sql = """
        SELECT file_path, title, tags, snippet(vault_fts, 3, '<b>', '</b>', '...', 20) as content_snippet
        FROM vault_fts
        WHERE vault_fts MATCH ?
        ORDER BY bm25(vault_fts)
        LIMIT ?
        """
        cursor.execute(select_sql, (fts_expr, limit))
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
            return {}, ""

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
            cursor.execute("SELECT file_path FROM vault_fts")
            for (stored_path,) in cursor.fetchall():
                if _normalize_key(stored_path) == key:
                    return str(stored_path)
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
    disk_keys = {_normalize_key(str(p)) for p in disk_files} | {
        _normalize_key(str(p.relative_to(root))) for p in disk_files
    }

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


_TOKEN_RE = re.compile(r"\w+", flags=re.UNICODE)
_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "of", "to", "in", "for", "on", "with", "at", "by", "from",
    "is", "are", "was", "were", "be", "been", "this", "that", "it", "as", "not",
    "il", "lo", "la", "i", "gli", "le", "un", "uno", "una", "di", "da", "in", "con", "su",
    "per", "tra", "fra", "e", "o", "ma", "se", "che", "non", "del", "della", "dei", "delle",
    "al", "alla", "ai", "alle", "nel", "nella", "nei", "nelle", "sul", "sulla", "piu", "come",
})


def _tokenize(text: str) -> list[str]:
    """Tokenize text into lowercase alphanumeric terms, dropping 1-char tokens and stopwords."""
    if not text:
        return []
    return [
        tok for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) >= 2 and tok not in _STOPWORDS
    ]


def _compute_tfidf_vectors(docs_tokens: list[list[str]]) -> tuple[list[dict[str, float]], dict[str, float]]:
    """Compute smoothed IDF dictionary and L2-normalized TF-IDF vectors for ``docs_tokens``."""
    n_docs = len(docs_tokens)
    if n_docs == 0:
        return [], {}
    df: Counter[str] = Counter()
    for tokens in docs_tokens:
        for term in set(tokens):
            df[term] += 1
    idf: dict[str, float] = {
        term: math.log((1.0 + n_docs) / (1.0 + count)) + 1.0
        for term, count in df.items()
    }
    vectors: list[dict[str, float]] = []
    for tokens in docs_tokens:
        if not tokens:
            vectors.append({})
            continue
        tf = Counter(tokens)
        total = float(len(tokens))
        vec = {term: (count / total) * idf[term] for term, count in tf.items()}
        norm = math.sqrt(sum(v * v for v in vec.values()))
        if norm > 0.0:
            vec = {term: val / norm for term, val in vec.items()}
        vectors.append(vec)
    return vectors, idf


def _cosine_sparse(a: dict[str, float], b: dict[str, float]) -> float:
    """Cosine similarity between two L2-normalized sparse vectors."""
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(val * b[term] for term, val in a.items() if term in b)


def compute_tfidf_similarity(text_a: str, text_b: str) -> float:
    """Return TF cosine similarity in [0, 1] between two texts (zero external dependencies)."""
    ta, tb = _tokenize(text_a), _tokenize(text_b)
    if not ta or not tb:
        return 0.0
    ca, cb = Counter(ta), Counter(tb)
    na = math.sqrt(sum(v * v for v in ca.values()))
    nb = math.sqrt(sum(v * v for v in cb.values()))
    if na == 0.0 or nb == 0.0:
        return 0.0
    dot = sum(ca[t] * cb[t] for t in ca if t in cb)
    return round(dot / (na * nb), 6)


def _build_snippet(content: str, query_tokens: list[str], max_chars: int = 240) -> str:
    """Extract the most relevant snippet line(s) matching ``query_tokens``."""
    lines = [ln.strip() for ln in (content or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    if query_tokens:
        best_idx = 0
        best_hits = -1
        for idx, line in enumerate(lines):
            low = line.lower()
            hits = sum(1 for tok in query_tokens if tok in low)
            if hits > best_hits:
                best_hits = hits
                best_idx = idx
        if best_hits > 0:
            snippet = lines[best_idx]
            if len(snippet) < max_chars and best_idx + 1 < len(lines):
                snippet = f"{snippet} {lines[best_idx + 1]}"
            return snippet[:max_chars]
    return " ".join(lines)[:max_chars]


def _build_safe_fts_query(query: str) -> str:
    tokens = [t for t in _TOKEN_RE.findall(query or "") if len(t) >= 2]
    if not tokens:
        tokens = [t for t in _TOKEN_RE.findall(query or "") if t]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"*' for t in tokens[:12])


def search_vault(query: str, top_k: int = 5, bm25_weight: float = 0.5) -> list[dict]:
    """
    Hybrid local search combining SQLite FTS5 BM25 ranking with lightweight
    TF-IDF cosine similarity.

    Returns up to ``top_k`` dictionaries containing ``file_path``, ``title``,
    ``tags``, ``snippet``, ``score``, ``bm25_score``, ``tfidf_score``, and
    ``updated_at``.
    """
    if not query or not query.strip():
        return []
    limit = max(1, int(top_k))
    init_vault_db()

    bm25_raw: dict[str, float] = {}
    docs: list[dict] = []
    conn = sqlite3.connect(VAULT_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT file_path, title, tags, content, updated_at FROM vault_fts")
        for row in cursor.fetchall():
            docs.append({
                "file_path": row[0],
                "title": row[1],
                "tags": row[2],
                "content": row[3],
                "updated_at": row[4],
            })

        fts_expr = _build_safe_fts_query(query)
        if fts_expr:
            try:
                cursor.execute(
                    """
                    SELECT file_path, bm25(vault_fts) AS rank_score
                    FROM vault_fts
                    WHERE vault_fts MATCH ?
                    ORDER BY rank_score
                    LIMIT ?
                    """,
                    (fts_expr, max(limit * 5, 50)),
                )
                for fpath, score in cursor.fetchall():
                    bm25_raw[str(fpath)] = float(score)
            except sqlite3.OperationalError:
                bm25_raw = {}
    finally:
        conn.close()

    if not docs:
        return []

    # Normalize BM25 (SQLite bm25() is lower/more negative for better matches)
    bm25_norm: dict[str, float] = {}
    if bm25_raw:
        pos = {k: max(0.0, -v) for k, v in bm25_raw.items()}
        max_pos = max(pos.values()) if pos else 0.0
        if max_pos > 0.0:
            bm25_norm = {k: v / max_pos for k, v in pos.items()}
        else:
            bm25_norm = {k: 1.0 for k in pos}

    # Build TF-IDF vectors over corpus + query
    docs_tokens = [
        _tokenize(f"{d['title']} {d['tags']} {d['content']}")
        for d in docs
    ]
    q_tokens = _tokenize(query)
    vectors, idf = _compute_tfidf_vectors(docs_tokens)

    q_vec: dict[str, float] = {}
    if q_tokens:
        q_tf = Counter(q_tokens)
        q_total = float(len(q_tokens))
        raw_q = {t: (c / q_total) * idf.get(t, 1.0) for t, c in q_tf.items()}
        q_norm = math.sqrt(sum(v * v for v in raw_q.values()))
        if q_norm > 0.0:
            q_vec = {t: v / q_norm for t, v in raw_q.items()}

    w_bm25 = max(0.0, min(1.0, float(bm25_weight)))
    w_tfidf = 1.0 - w_bm25

    ranked: list[dict] = []
    for doc, d_vec in zip(docs, vectors):
        fpath = str(doc["file_path"])
        b_score = bm25_norm.get(fpath, 0.0)
        t_score = _cosine_sparse(q_vec, d_vec) if q_vec else 0.0
        combined = w_bm25 * b_score + w_tfidf * t_score
        if combined <= 0.0:
            continue
        ranked.append({
            "file_path": fpath,
            "title": doc["title"],
            "tags": doc["tags"],
            "snippet": _build_snippet(doc["content"], q_tokens),
            "bm25_score": round(b_score, 4),
            "tfidf_score": round(t_score, 4),
            "score": round(combined, 4),
            "updated_at": doc["updated_at"],
        })

    ranked.sort(key=lambda r: r["score"], reverse=True)
    return ranked[:limit]


def find_similar_notes(
    text: str,
    top_k: int = 3,
    exclude_path: "str | Path | None" = None,
    min_similarity: float = 0.0,
) -> list[dict]:
    """
    Find notes in ``vault_index.db`` most similar to ``text`` using corpus TF-IDF
    cosine similarity. Used by contradiction auditing and inbox deduplication.
    """
    if not text or not text.strip():
        return []
    init_vault_db()
    excl_key = _normalize_key(str(exclude_path)) if exclude_path else None
    excl_name = Path(str(exclude_path)).name.lower() if exclude_path else None

    docs: list[dict] = []
    conn = sqlite3.connect(VAULT_DB_PATH)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT file_path, title, tags, content, updated_at FROM vault_fts")
        for row in cursor.fetchall():
            fpath = str(row[0])
            norm = _normalize_key(fpath)
            if excl_key and (norm == excl_key or norm.endswith("/" + excl_key)):
                continue
            if excl_name and Path(fpath).resolve() == Path(str(exclude_path)).resolve():
                continue
            docs.append({
                "file_path": fpath,
                "title": row[1],
                "tags": row[2],
                "content": row[3],
                "updated_at": row[4],
            })
    finally:
        conn.close()

    if not docs:
        return []

    q_tokens = _tokenize(text)
    if not q_tokens:
        return []

    corpus_tokens = [_tokenize(f"{d['title']} {d['tags']} {d['content']}") for d in docs] + [q_tokens]
    vectors, _ = _compute_tfidf_vectors(corpus_tokens)
    q_vec = vectors[-1]

    results: list[dict] = []
    for doc, d_vec in zip(docs, vectors[:-1]):
        sim = _cosine_sparse(q_vec, d_vec)
        if sim >= min_similarity and sim > 0.0:
            results.append({
                "file_path": doc["file_path"],
                "title": doc["title"],
                "tags": doc["tags"],
                "content": doc["content"],
                "updated_at": doc["updated_at"],
                "similarity": round(sim, 4),
            })

    results.sort(key=lambda r: r["similarity"], reverse=True)
    return results[: max(1, int(top_k))]


def search_vault_tool(query: str, top_k: int = 5) -> str:
    """Callable tool wrapper around search_vault returning formatted text snippets."""
    results = search_vault(query, top_k=top_k)
    if not results:
        return f"Nessun risultato trovato nel vault per '{query}'."
    lines = [f"Risultati ricerca vault (BM25 + TF-IDF) per '{query}':"]
    for item in results:
        tags_part = f" [{item['tags']}]" if item.get("tags") else ""
        lines.append(
            f"- {item['title']} ({item['file_path']}){tags_part} "
            f"[score {item['score']:.3f}]: {item['snippet']}"
        )
    return "\n".join(lines)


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
