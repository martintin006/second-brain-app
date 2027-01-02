"""Proactive Resurfacing & Serendipity Engine.

Reads today's calendar events and active project notes to construct a daily
context query, finds notes in ``vault_index.db`` untouched for at least 30 days
that match today's keywords, and formats a single "Contextual Flashback"
notification for Telegram.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import indexer

_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "this", "that", "today", "meeting", "event",
    "note", "notes", "project", "projects", "progetto", "progetti", "oggi", "domani",
    "per", "con", "del", "della", "dei", "delle", "che", "non", "una", "uno", "alla",
    "nessun", "evento", "trovato", "calendario", "ora", "alle",
})


def _extract_keywords(text: str, max_keywords: int = 12) -> list[str]:
    counts: dict[str, int] = {}
    for tok in _WORD_RE.findall((text or "").lower()):
        if len(tok) < 4 or tok in _STOPWORDS or tok.isdigit():
            continue
        counts[tok] = counts.get(tok, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [word for word, _ in ranked[:max_keywords]]


def _read_active_project_notes(vault_dir: Path, active_days: int = 14, max_notes: int = 5) -> str:
    cutoff = datetime.now() - timedelta(days=active_days)
    chunks: list[str] = []
    candidates: list[Path] = []
    for folder_name in ("Projects", "projects", "progetti"):
        folder = vault_dir / folder_name
        if folder.exists() and folder.is_dir():
            candidates.extend(
                p for p in folder.rglob("*.md")
                if p.is_file() and p.name != "_INDEX.md" and not p.name.startswith(".")
            )
    # Most recently modified first
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for p in candidates[:max_notes]:
        try:
            if datetime.fromtimestamp(p.stat().st_mtime) < cutoff:
                continue
            chunks.append(p.read_text(encoding="utf-8", errors="replace")[:1500])
        except OSError:
            continue
    return "\n\n".join(chunks)


def build_daily_context_query(
    vault_dir: Path | str,
    calendar_events_text: str = "",
    active_days: int = 14,
) -> str:
    """Combine today's calendar events and active project notes into a search query."""
    root = Path(vault_dir)
    project_text = _read_active_project_notes(root, active_days=active_days)
    combined = f"{calendar_events_text}\n\n{project_text}".strip()
    keywords = _extract_keywords(combined, max_keywords=12)
    return " ".join(keywords)


def _is_untouched(file_path: str, updated_at: str, cutoff_dt: datetime) -> bool:
    p = Path(file_path)
    if p.exists():
        try:
            return datetime.fromtimestamp(p.stat().st_mtime) <= cutoff_dt
        except OSError:
            pass
    if updated_at:
        try:
            dt = datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            return dt <= cutoff_dt
        except ValueError:
            pass
    return False


def find_flashback_notes(
    query: str,
    min_age_days: int = 30,
    top_k: int = 3,
    now_dt: datetime | None = None,
) -> list[dict]:
    """Query ``vault_index.db`` for notes untouched >= ``min_age_days`` matching ``query``."""
    if not query or not query.strip():
        return []
    now = now_dt or datetime.now()
    cutoff = now - timedelta(days=min_age_days)
    candidates = indexer.search_vault(query, top_k=max(20, top_k * 8))
    flashbacks: list[dict] = []
    for item in candidates:
        if _is_untouched(item["file_path"], item.get("updated_at", ""), cutoff):
            flashbacks.append(item)
            if len(flashbacks) >= top_k:
                break
    return flashbacks


def format_flashback_message(flashbacks: list[dict], context_query: str = "") -> str:
    """Format a single plain-text 'Contextual Flashback' Telegram message."""
    if not flashbacks:
        return ""
    lines = ["CONTEXTUAL FLASHBACK"]
    if context_query:
        lines.append(f"Parole chiave di oggi: {context_query}")
    lines.append("")
    for item in flashbacks:
        lines.append(f"- {item['title']} ({item['file_path']})")
        if item.get("snippet"):
            lines.append(f"  {item['snippet'][:180]}")
    return "\n".join(lines).strip()


def run_resurfacer(
    vault_dir: Path | str,
    calendar_events_text: str = "",
    min_age_days: int = 30,
    top_k: int = 3,
    now_dt: datetime | None = None,
    send_fn: Callable | None = None,
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> dict:
    """Build daily context, find old matching notes, and optionally send one Telegram flashback."""
    try:
        indexer.index_vault(vault_dir)
    except Exception:
        pass
    context_query = build_daily_context_query(vault_dir, calendar_events_text=calendar_events_text)
    flashbacks = find_flashback_notes(
        context_query,
        min_age_days=min_age_days,
        top_k=top_k,
        now_dt=now_dt,
    )
    message = format_flashback_message(flashbacks, context_query=context_query)
    sent = False
    if message and send_fn is not None and chat_id is not None:
        try:
            send_fn(chat_id, message, thread_id=thread_id, disable_notification=True)
            sent = True
        except Exception:
            sent = False
    return {
        "context_query": context_query,
        "flashbacks": flashbacks,
        "message": message,
        "sent": sent,
    }
