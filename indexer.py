import sqlite3
import logging
from pathlib import Path
from brain.config import CONFIG_DIR, setup_logger

VAULT_DB_PATH = CONFIG_DIR / "vault_index.db"
logger = setup_logger("vault-indexer")


def init_vault_db():
    """Initialize the SQLite FTS5 database for the vault."""
    try:
        # Ensure CONFIG_DIR exists
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)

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
        conn.commit()
        logger.info("Vault database initialized successfully.")
    except Exception as e:
        logger.error(f"Error initializing vault database: {e}")
        raise
    finally:
        if 'conn' in locals():
            conn.close()


def upsert_document(file_path: str, title: str, tags: str, content: str, updated_at: str):
    """
    Insert or update a document in the vault index.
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
