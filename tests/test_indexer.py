import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

# --- Isolated environment: must be set BEFORE importing indexer -------------
_ENV_ROOT = Path(tempfile.mkdtemp(prefix="sb_indexer_"))
(_ENV_ROOT / "repo").mkdir(parents=True, exist_ok=True)
(_ENV_ROOT / "config").mkdir(parents=True, exist_ok=True)

os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_SECRET_TOKEN_IDX"
os.environ["ALLOWED_USER_ID"] = "999999"
os.environ["GEMINI_API_KEY"] = "AIzaTEST_SECRET_GEMINI_IDX"
os.environ["REPO_DIR"] = str(_ENV_ROOT / "repo")
os.environ["CONFIG_DIR"] = str(_ENV_ROOT / "config")
os.environ["DRY_RUN"] = "true"

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import indexer  # noqa: E402


def tearDownModule():
    shutil.rmtree(_ENV_ROOT, ignore_errors=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _VaultSandbox:
    """Temporary vault + database with automatic restoration of globals."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sb_indexer_case_")
        self.root = Path(self._tmp.name)
        self.vault = self.root / "vault"
        self.vault.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "vault_index.db"
        self._orig_db = None
        self._orig_vault = None

    def __enter__(self):
        self._orig_db = indexer.VAULT_DB_PATH
        self._orig_vault = indexer.VAULT_DIR
        indexer.VAULT_DB_PATH = self.db_path
        indexer.VAULT_DIR = self.vault
        return self

    def __exit__(self, exc_type, exc, tb):
        indexer.VAULT_DB_PATH = self._orig_db
        indexer.VAULT_DIR = self._orig_vault
        self._tmp.cleanup()
        return False

    def write(self, rel_path: str, content) -> Path:
        path = self.vault / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def fetchall(self, sql: str, params=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def table_names(self):
        rows = self.fetchall("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        return {row[0] for row in rows}


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. init_vault_db
# ---------------------------------------------------------------------------

def test_init_vault_db_creates_both_tables():
    with _VaultSandbox() as sb:
        indexer.init_vault_db()
        names = sb.table_names()
        assert "vault_fts" in names
        assert "vault_hashes" in names

        # Idempotent
        indexer.init_vault_db()
        indexer.init_vault_db()
        names = sb.table_names()
        assert "vault_fts" in names
        assert "vault_hashes" in names

        cols = {row[1] for row in sb.fetchall("PRAGMA table_info(vault_hashes)")}
        assert cols == {
            "file_path",
            "content_hash",
            "size_bytes",
            "mtime",
            "indexed_at",
        }


# ---------------------------------------------------------------------------
# 2. upsert / query roundtrip
# ---------------------------------------------------------------------------

def test_upsert_and_query_roundtrip():
    with _VaultSandbox() as sb:
        indexer.init_vault_db()
        indexer.upsert_document(
            "a.md", "Title", "tag1, tag2", "content about elephants", "2025-01-01 00:00:00"
        )
        results = indexer.query_vault("elephants")
        assert len(results) == 1
        row = results[0]
        assert set(row.keys()) == {"file_path", "title", "tags", "content"}
        assert row["file_path"] == "a.md"
        assert row["title"] == "Title"
        assert row["tags"] == "tag1, tag2"
        assert "elephants" in row["content"]

        assert indexer.query_vault("") == []
        assert indexer.query_vault("   ") == []


# ---------------------------------------------------------------------------
# 3. idempotent upsert
# ---------------------------------------------------------------------------

def test_upsert_document_is_idempotent_no_duplicates():
    with _VaultSandbox() as sb:
        indexer.init_vault_db()
        indexer.upsert_document("dup.md", "T1", "x", "first version", "2025-01-01 00:00:00")
        indexer.upsert_document("dup.md", "T2", "y", "second version", "2025-01-02 00:00:00")
        rows = sb.fetchall("SELECT COUNT(*) FROM vault_fts WHERE file_path = ?", ("dup.md",))
        assert rows[0][0] == 1
        hits = indexer.query_vault("second")
        assert len(hits) == 1
        assert hits[0]["title"] == "T2"


# ---------------------------------------------------------------------------
# 4/5. hashing helpers
# ---------------------------------------------------------------------------

def test_compute_file_hash_matches_hashlib():
    with _VaultSandbox() as sb:
        data = b"hello world\n"
        p1 = sb.write("one.md", data)
        p2 = sb.write("two.md", data)
        p3 = sb.write("three.md", b"totally different bytes")

        h1 = indexer.compute_file_hash(p1)
        assert h1 == hashlib.sha256(data).hexdigest()
        assert len(h1) == 64
        assert h1 == h1.lower()
        assert all(c in "0123456789abcdef" for c in h1)

        # Same content in different files -> same hash
        assert indexer.compute_file_hash(p2) == h1
        # Different content -> different hash
        assert indexer.compute_file_hash(p3) != h1

        # str paths work too
        assert indexer.compute_file_hash(str(p1)) == h1


def test_compute_text_hash_matches_hashlib():
    assert indexer.compute_text_hash("ciao") == hashlib.sha256("ciao".encode("utf-8")).hexdigest()
    assert indexer.compute_text_hash("") == hashlib.sha256(b"").hexdigest()


# ---------------------------------------------------------------------------
# 6. fresh db
# ---------------------------------------------------------------------------

def test_get_stored_hash_and_needs_reindex_on_fresh_db():
    with _VaultSandbox() as sb:
        p = sb.write("fresh.md", "# Fresh\n")
        assert indexer.get_stored_hash(p) is None
        assert indexer.needs_reindex(p) is True
        # Missing file -> False
        missing = sb.vault / "nope.md"
        assert indexer.needs_reindex(missing) is False


# ---------------------------------------------------------------------------
# 7. index new files
# ---------------------------------------------------------------------------

def test_index_vault_indexes_new_files():
    with _VaultSandbox() as sb:
        sb.write("a.md", "# Alpha\nContent about elephants.\n")
        sb.write("sub/b.md", "# Bravo\nContent about zebras.\n")
        sb.write("c.md", "# Charlie\nContent about koalas.\n")

        stats = indexer.index_vault()
        assert stats["indexed"] == 3
        assert stats["skipped"] == 0
        assert stats["removed"] == 0
        assert stats["total"] == 3
        assert stats["errors"] == 0

        assert len(indexer.query_vault("elephants")) == 1
        assert len(indexer.query_vault("zebras")) == 1
        assert len(indexer.query_vault("koalas")) == 1


# ---------------------------------------------------------------------------
# 8. skip unmodified
# ---------------------------------------------------------------------------

def test_index_vault_skips_unmodified_files():
    with _VaultSandbox() as sb:
        sb.write("a.md", "# A\nalpha text\n")
        sb.write("sub/b.md", "# B\nbravo text\n")
        sb.write("c.md", "# C\ncharlie text\n")

        first = indexer.index_vault()
        assert first["indexed"] == 3

        second = indexer.index_vault()
        assert second["indexed"] == 0
        assert second["skipped"] == 3
        assert second["removed"] == 0
        assert second["total"] == 3
        assert second["errors"] == 0


# ---------------------------------------------------------------------------
# 9. mtime-only change (central regression test)
# ---------------------------------------------------------------------------

def test_index_vault_ignores_mtime_only_change():
    with _VaultSandbox() as sb:
        p1 = sb.write("a.md", "# A\nalpha text\n")
        p2 = sb.write("b.md", "# B\nbravo text\n")
        p3 = sb.write("c.md", "# C\ncharlie text\n")

        first = indexer.index_vault()
        assert first["indexed"] == 3

        # Rewrite identical bytes but force a brand new mtime
        t = time.time() + 100
        for p in (p1, p2, p3):
            original = p.read_bytes()
            p.write_bytes(original)
            os.utime(p, (t, t))

        second = indexer.index_vault()
        assert second["indexed"] == 0
        assert second["skipped"] == 3
        assert second["removed"] == 0
        assert second["total"] == 3


# ---------------------------------------------------------------------------
# 10. reindex only the modified file
# ---------------------------------------------------------------------------

def test_index_vault_reindexes_only_modified_file():
    with _VaultSandbox() as sb:
        sb.write("a.md", "# A\nalpha text\n")
        p2 = sb.write("b.md", "# B\nbravo text\n")
        sb.write("c.md", "# C\ncharlie text\n")

        first = indexer.index_vault()
        assert first["indexed"] == 3

        new_bytes = "# B\nbrand new unique content\n".encode("utf-8")
        p2.write_bytes(new_bytes)

        second = indexer.index_vault()
        assert second["indexed"] == 1
        assert second["skipped"] == 2
        assert second["errors"] == 0

        expected = hashlib.sha256(new_bytes).hexdigest()
        assert indexer.get_stored_hash(p2) == expected

        assert indexer.query_vault("bravo") == []
        assert len(indexer.query_vault("unique")) == 1


# ---------------------------------------------------------------------------
# 11. force
# ---------------------------------------------------------------------------

def test_index_vault_force_reindexes_everything():
    with _VaultSandbox() as sb:
        sb.write("a.md", "# A\nalpha text\n")
        sb.write("b.md", "# B\nbravo text\n")
        sb.write("c.md", "# C\ncharlie text\n")

        indexer.index_vault()
        forced = indexer.index_vault(force=True)
        assert forced["indexed"] == forced["total"] == 3
        assert forced["skipped"] == 0
        assert forced["removed"] == 0


# ---------------------------------------------------------------------------
# 12. removal of deleted files
# ---------------------------------------------------------------------------

def test_index_vault_removes_deleted_files():
    with _VaultSandbox() as sb:
        sb.write("keep.md", "# Keep\nkeep this unique content\n")
        gone = sb.write("gone.md", "# Gone\nremove this unique content\n")

        first = indexer.index_vault()
        assert first["indexed"] == 2

        gone.unlink()
        second = indexer.index_vault()
        assert second["removed"] == 1
        assert second["total"] == 1
        assert second["indexed"] == 0
        assert second["skipped"] == 1
        assert second["errors"] == 0

        assert indexer.get_stored_hash(gone) is None
        assert indexer.query_vault("remove") == []
        assert len(indexer.query_vault("keep")) == 1


# ---------------------------------------------------------------------------
# 13. exclusions
# ---------------------------------------------------------------------------

def test_index_vault_skips_non_markdown_and_hidden_and_excluded_dirs():
    with _VaultSandbox() as sb:
        sb.write("real.md", "# Real\nreal unique content\n")
        sb.write("notes.txt", "# Not markdown\n")
        sb.write(".hidden.md", "# Hidden\nhidden unique content\n")
        sb.write(".git/dump.md", "# Git\n")
        sb.write("node_modules/lib.md", "# Lib\n")
        sb.write("__pycache__/cache.md", "# Cache\n")

        stats = indexer.index_vault()
        assert stats["total"] == 1
        assert stats["indexed"] == 1
        assert stats["errors"] == 0

        rows = sb.fetchall("SELECT file_path FROM vault_fts")
        paths = [row[0] for row in rows]
        assert len(paths) == 1
        assert paths[0].endswith("real.md")
        for banned in ("notes.txt", ".hidden.md", ".git", "node_modules", "__pycache__"):
            assert not any(banned in p for p in paths)

        assert indexer.query_vault("hidden") == []


# ---------------------------------------------------------------------------
# 14. unicode and bad encoding
# ---------------------------------------------------------------------------

def test_index_vault_handles_unicode_and_bad_encoding():
    with _VaultSandbox() as sb:
        sb.write("uni.md", "# Café\nPerché, emoji 🚀 e naïve.\n")
        sb.write("bad.md", b"\xff\xfe\x00bad")

        stats = indexer.index_vault()
        assert stats["errors"] == 0
        assert stats["indexed"] == 2
        assert stats["total"] == 2

        results = indexer.query_vault("Perch")
        assert len(results) == 1
        assert "Perché" in results[0]["content"]
        assert "🚀" in results[0]["content"]


# ---------------------------------------------------------------------------
# 15. missing dir
# ---------------------------------------------------------------------------

def test_index_vault_missing_dir_returns_zeroes():
    with _VaultSandbox() as sb:
        missing = sb.root / "does_not_exist"
        indexer.VAULT_DIR = missing
        stats = indexer.index_vault()
        assert stats == {
            "indexed": 0,
            "skipped": 0,
            "removed": 0,
            "total": 0,
            "errors": 0,
        }
        assert set(stats.keys()) == {"indexed", "skipped", "removed", "total", "errors"}


# ---------------------------------------------------------------------------
# 16. delete_document clears hash row
# ---------------------------------------------------------------------------

def test_delete_document_clears_hash_row():
    with _VaultSandbox() as sb:
        p = sb.write("del.md", "# Del\nunique delete content\n")
        indexer.index_vault()
        assert indexer.get_stored_hash(p) is not None

        indexer.delete_document(str(p))

        assert indexer.get_stored_hash(p) is None
        fts_rows = sb.fetchall("SELECT COUNT(*) FROM vault_fts WHERE file_path = ?", (str(p),))
        assert fts_rows[0][0] == 0
        assert indexer.needs_reindex(p) is True

        # Deleting again is a no-op
        indexer.delete_document(str(p))
        assert indexer.get_stored_hash(p) is None


# ---------------------------------------------------------------------------
# 17. optional kwarg backwards compatibility
# ---------------------------------------------------------------------------

def test_upsert_document_records_hash_automatically():
    with _VaultSandbox() as sb:
        indexer.init_vault_db()
        content = "legacy call without the new keyword argument"
        indexer.upsert_document("legacy.md", "Legacy", "t", content, "2025-01-01 00:00:00")
        assert indexer.get_stored_hash("legacy.md") == indexer.compute_text_hash(content)

        # Explicit hash wins
        explicit = "a" * 64
        indexer.upsert_document(
            "explicit.md", "E", "", "body", "2025-01-01 00:00:00", content_hash=explicit
        )
        assert indexer.get_stored_hash("explicit.md") == explicit


# ---------------------------------------------------------------------------
# 18. helpers
# ---------------------------------------------------------------------------

def test_extract_title_and_tags_helpers():
    # frontmatter title wins
    fm = '---\ntitle: "My Title"\ntags: a, b\n---\n\nBody text\n'
    assert indexer.extract_title(Path("x/ignored.md"), fm) == "My Title"
    assert indexer.extract_tags(fm) == "a, b"

    # heading fallback
    heading = "# Heading From Hash\n\nbody\n"
    assert indexer.extract_title(Path("folder/some_file-name.md"), heading) == "Heading From Hash"
    assert indexer.extract_tags(heading) == ""

    # stem fallback
    assert indexer.extract_title(Path("folder/my_cool-note.md"), "no heading here") == "my cool note"

    # bracket list syntax
    bracket = '---\ntags: [alpha, "beta gamma"]\n---\nbody\n'
    assert indexer.extract_tags(bracket) == "alpha, beta gamma"

    # singular key
    singular = "---\ntag: solo\n---\nbody\n"
    assert indexer.extract_tags(singular) == "solo"

    # absent
    assert indexer.extract_tags("plain text") == ""

    # _parse_frontmatter without frontmatter
    plain = "just text\n"
    meta, body = indexer._parse_frontmatter(plain)
    assert meta == {}
    assert body == plain

    # malformed input never raises
    for bad in ("---\n", "---\nno colon lines\n---\nbody", "---\n: orphan\n---\nb", None, 123):
        m, b = indexer._parse_frontmatter(bad)
        assert isinstance(m, dict)
        assert isinstance(b, str)

    # title truncation
    long_title = "x" * 400
    assert len(indexer.extract_title(Path("t.md"), f"---\ntitle: {long_title}\n---\n")) == 200


# ---------------------------------------------------------------------------
# 19. dict keys
# ---------------------------------------------------------------------------

def test_index_vault_returns_expected_dict_keys():
    with _VaultSandbox() as sb:
        sb.write("a.md", "# A\nalpha\n")
        stats = indexer.index_vault()
        assert set(stats.keys()) == {"indexed", "skipped", "removed", "total", "errors"}
        assert isinstance(stats["indexed"], int)
        assert isinstance(stats["errors"], int)


# ---------------------------------------------------------------------------
# Extra: main() entry point
# ---------------------------------------------------------------------------

def test_main_returns_zero_and_indexes(monkeypatch):
    with _VaultSandbox() as sb:
        sb.write("main.md", "# Main\nmain unique content\n")
        assert indexer.main() == 0
        assert len(indexer.query_vault("main")) == 1
        # Second run indexes nothing
        assert indexer.main() == 0
        stats = indexer.index_vault()
        assert stats["indexed"] == 0
        assert stats["skipped"] == 1
