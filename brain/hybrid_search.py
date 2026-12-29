import hashlib
import json
import math
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
import requests

from brain.config import (
    GEMINI_API_KEY,
    GEMINI_EMBEDDING_MODEL,
    LOCAL_TZ,
    REPO_DIR,
    SEARCH_DB_PATH,
    setup_logger,
)

logger = setup_logger("hybrid-search")

_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)
_GARMIN_ACTIVITY_CARD_RE = re.compile(r"^garmin_data/activities/\d{4}/[^/]+\.md$", flags=re.IGNORECASE)


def _is_garmin_data(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path)
    return norm.startswith("garmin_data/")


def _is_garmin_granular_activity(rel_path: str) -> bool:
    norm = _normalize_rel_path(rel_path)
    return bool(_GARMIN_ACTIVITY_CARD_RE.match(norm))


def _connect() -> sqlite3.Connection:
    SEARCH_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(SEARCH_DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    if os.name != "nt" and SEARCH_DB_PATH.exists():
        try:
            os.chmod(SEARCH_DB_PATH, 0o600)
        except OSError:
            pass
    return conn


def init_search_db() -> None:
    conn = _connect()
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notes_meta (
                    rel_path TEXT PRIMARY KEY,
                    mtime REAL NOT NULL,
                    content_hash TEXT NOT NULL,
                    title TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
                    rel_path UNINDEXED,
                    title,
                    content,
                    tokenize='unicode61'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS note_embeddings (
                    rel_path TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    model TEXT NOT NULL,
                    vector_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
    finally:
        conn.close()


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Calcola la cosine similarity in Python puro senza numpy."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _extract_title(rel_path: str, content: str) -> str:
    for line in content.splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()[:200]
    return Path(rel_path).stem.replace("_", " ").replace("-", " ")


def _make_snippet(content: str, query: str, max_len: int = 180) -> str:
    tokens = [t.lower() for t in _WORD_RE.findall(query) if len(t) >= 2]
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if tokens:
        for ln in lines:
            low = ln.lower()
            if any(tok in low for tok in tokens):
                return ln[:max_len]
    return " ".join(lines)[:max_len]


def _build_fts_query(query: str) -> str:
    tokens = [t for t in _WORD_RE.findall(query) if t.strip()]
    if not tokens:
        return ""
    safe_terms = [f'"{tok}"*' for tok in tokens[:10]]
    return " AND ".join(safe_terms)


def _fetch_embedding(text: str, timeout: float = 6.0) -> list[float] | None:
    """Chiama l'endpoint REST Gemini Embedding; restituisce None se offline/in errore."""
    if not GEMINI_API_KEY or not GEMINI_EMBEDDING_MODEL:
        return None
    snippet = text.strip()[:8000]
    if not snippet:
        return None

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_EMBEDDING_MODEL}:embedContent"
    )
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }
    payload = {
        "model": f"models/{GEMINI_EMBEDDING_MODEL}",
        "content": {"parts": [{"text": snippet}]},
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
        values = (data.get("embedding") or {}).get("values")
        if isinstance(values, list) and values:
            return [float(v) for v in values]
    except Exception:
        return None
    return None


def _normalize_rel_path(rel_path: str) -> str:
    return rel_path.strip().lstrip("/\\").replace("\\", "/")


def index_note(rel_path: str, compute_embedding: bool = False) -> dict:
    """Aggiorna l'indice SQLite FTS5 per una singola nota; le chiamate REST embedding avvengono sempre fuori dalle transazioni."""
    init_search_db()
    rel = _normalize_rel_path(rel_path)
    if _is_garmin_granular_activity(rel):
        remove_note_from_index(rel)
        return {"indexed": False, "embedded": False, "removed": False}
    if _is_garmin_data(rel):
        compute_embedding = False
    full_path = (REPO_DIR / rel).resolve()
    if not full_path.is_relative_to(REPO_DIR.resolve()) or not full_path.exists() or full_path.suffix.lower() != ".md":
        remove_note_from_index(rel)
        return {"indexed": False, "embedded": False, "removed": True}

    content = full_path.read_text(encoding="utf-8", errors="replace")
    mtime = full_path.stat().st_mtime
    c_hash = _content_sha256(content)
    title = _extract_title(rel, content)
    now_iso = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")

    # 1. Breve lettura per sapere se l'embedding è già aggiornato (chiusa prima del REST)
    need_embedding = False
    if compute_embedding:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT content_hash, model FROM note_embeddings WHERE rel_path = ?",
                (rel,),
            ).fetchone()
            need_embedding = (
                row is None
                or row["content_hash"] != c_hash
                or row["model"] != GEMINI_EMBEDDING_MODEL
            )
        finally:
            conn.close()

    # 2. Chiamata REST strettamente FUORI da qualsiasi transazione SQLite
    vector: list[float] | None = None
    if need_embedding:
        vector = _fetch_embedding(f"{title}\n\n{content}")

    # 3. Breve transazione di scrittura atomica
    conn = _connect()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO notes_meta (rel_path, mtime, content_hash, title, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(rel_path) DO UPDATE SET
                    mtime=excluded.mtime,
                    content_hash=excluded.content_hash,
                    title=excluded.title,
                    updated_at=excluded.updated_at
                """,
                (rel, mtime, c_hash, title, now_iso),
            )
            conn.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel,))
            conn.execute(
                "INSERT INTO notes_fts (rel_path, title, content) VALUES (?, ?, ?)",
                (rel, title, content),
            )
            if vector is not None:
                conn.execute(
                    """
                    INSERT INTO note_embeddings (rel_path, content_hash, model, vector_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        content_hash=excluded.content_hash,
                        model=excluded.model,
                        vector_json=excluded.vector_json,
                        updated_at=excluded.updated_at
                    """,
                    (rel, c_hash, GEMINI_EMBEDDING_MODEL, json.dumps(vector), now_iso),
                )
    finally:
        conn.close()

    return {"indexed": True, "embedded": vector is not None, "removed": False}


def remove_note_from_index(rel_path: str) -> None:
    init_search_db()
    rel = _normalize_rel_path(rel_path)
    conn = _connect()
    try:
        with conn:
            conn.execute("DELETE FROM notes_meta WHERE rel_path = ?", (rel,))
            conn.execute("DELETE FROM notes_fts WHERE rel_path = ?", (rel,))
            conn.execute("DELETE FROM note_embeddings WHERE rel_path = ?", (rel,))
    finally:
        conn.close()


def reindex_all_notes(compute_embeddings: bool = True) -> dict:
    """Reindicizza tutti i file .md in REPO_DIR e rimuove eventuali note eliminate."""
    init_search_db()
    if not REPO_DIR.exists():
        return {"indexed": 0, "embedded": 0, "removed": 0, "total": 0}

    disk_files = sorted(
        rel
        for p in REPO_DIR.rglob("*.md")
        if ".git" not in p.parts
        and not _is_garmin_granular_activity(
            (rel := str(p.relative_to(REPO_DIR)).replace("\\", "/"))
        )
    )
    disk_set = set(disk_files)

    conn = _connect()
    try:
        rows = conn.execute("SELECT rel_path FROM notes_meta").fetchall()
        stale = [r["rel_path"] for r in rows if r["rel_path"] not in disk_set]
    finally:
        conn.close()

    for rel in stale:
        remove_note_from_index(rel)

    indexed = 0
    embedded = 0
    for rel in disk_files:
        try:
            want_emb = compute_embeddings and not _is_garmin_data(rel)
            res = index_note(rel, compute_embedding=want_emb)
            if res["indexed"]:
                indexed += 1
            if res["embedded"]:
                embedded += 1
        except Exception as exc:
            logger.warning(f"Errore indicizzazione '{rel}': {type(exc).__name__}")

    return {
        "indexed": indexed,
        "embedded": embedded,
        "removed": len(stale),
        "total": len(disk_files),
    }


def _has_indexed_notes() -> bool:
    init_search_db()
    conn = _connect()
    try:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM notes_meta").fetchone()
        return bool(row and row["cnt"] > 0)
    finally:
        conn.close()


def search_hybrid(
    query: str,
    max_results: int = 15,
    use_embeddings: bool = True,
) -> tuple[list[dict], str]:
    """Ricerca ibrida BM25 (FTS5) + cosine similarity su embedding REST con fallback trasparente a BM25 offline."""
    clean_query = query.strip()
    if not clean_query:
        return [], "BM25"

    limit = max(1, min(int(max_results), 30))
    init_search_db()
    if not _has_indexed_notes():
        reindex_all_notes(compute_embeddings=False)

    # 1. Verifica presenza embedding in lettura rapida (chiusa prima del REST)
    has_embeddings = False
    if use_embeddings:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM note_embeddings WHERE model = ?",
                (GEMINI_EMBEDDING_MODEL,),
            ).fetchone()
            has_embeddings = bool(row and row["cnt"] > 0)
        finally:
            conn.close()

    # 2. Chiamata REST query embedding FUORI da qualsiasi transazione
    query_vec: list[float] | None = None
    if has_embeddings:
        query_vec = _fetch_embedding(clean_query, timeout=5.0)

    # 3. Ricerca FTS5 BM25 + eventuale cosine similarity in lettura
    fts_expr = _build_fts_query(clean_query)
    bm25_raw: dict[str, dict] = {}
    semantic_raw: dict[str, float] = {}
    content_cache: dict[str, tuple[str, str]] = {}

    conn = _connect()
    try:
        if fts_expr:
            try:
                rows = conn.execute(
                    """
                    SELECT rel_path, title, content, bm25(notes_fts) AS rank_score
                    FROM notes_fts
                    WHERE notes_fts MATCH ?
                    ORDER BY rank_score
                    LIMIT ?
                    """,
                    (fts_expr, max(limit * 3, 30)),
                ).fetchall()
                for r in rows:
                    rel = r["rel_path"]
                    # SQLite FTS5 bm25() è negativo: valori più bassi sono migliori
                    bm25_raw[rel] = {
                        "title": r["title"],
                        "content": r["content"],
                        "raw_bm25": float(r["rank_score"]),
                    }
                    content_cache[rel] = (r["title"], r["content"])
            except sqlite3.OperationalError:
                bm25_raw = {}

        if query_vec is not None:
            emb_rows = conn.execute(
                """
                SELECT e.rel_path, e.vector_json, f.title, f.content
                FROM note_embeddings e
                JOIN notes_fts f ON f.rel_path = e.rel_path
                WHERE e.model = ?
                """,
                (GEMINI_EMBEDDING_MODEL,),
            ).fetchall()
            for r in emb_rows:
                rel = r["rel_path"]
                try:
                    vec = json.loads(r["vector_json"])
                except Exception:
                    continue
                sim = cosine_similarity(query_vec, vec)
                semantic_raw[rel] = sim
                if rel not in content_cache:
                    content_cache[rel] = (r["title"], r["content"])
    finally:
        conn.close()

    # Normalizzazione BM25 in [0, 1]
    bm25_norm: dict[str, float] = {}
    if bm25_raw:
        # Converti in punteggio positivo (-raw_bm25)
        pos_scores = {k: max(0.0, -v["raw_bm25"]) for k, v in bm25_raw.items()}
        max_pos = max(pos_scores.values()) if pos_scores else 0.0
        if max_pos > 0.0:
            bm25_norm = {k: v / max_pos for k, v in pos_scores.items()}
        else:
            bm25_norm = {k: 1.0 for k in pos_scores}

    mode = "ibrida" if (query_vec is not None and semantic_raw) else "BM25"
    all_keys = set(bm25_norm.keys()) | (set(semantic_raw.keys()) if mode == "ibrida" else set())

    ranked: list[dict] = []
    for rel in all_keys:
        b_score = bm25_norm.get(rel, 0.0)
        s_score = max(0.0, semantic_raw.get(rel, 0.0)) if mode == "ibrida" else 0.0
        final_score = (0.5 * b_score + 0.5 * s_score) if mode == "ibrida" else b_score
        if mode == "ibrida" and final_score <= 0.01:
            continue
        title, content = content_cache.get(rel, (rel, ""))
        ranked.append(
            {
                "rel_path": rel,
                "title": title,
                "snippet": _make_snippet(content, clean_query),
                "score": round(final_score, 4),
                "mode": mode,
            }
        )

    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked[:limit], mode
