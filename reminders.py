"""Deadline & Follow-Up Task Reminder Engine.

Scans all Markdown notes across the vault for open tasks (``- [ ] ...``) with
explicit due dates (``YYYY-MM-DD``, ``due: YYYY-MM-DD``, ``scadenza: YYYY-MM-DD``,
``@due(YYYY-MM-DD)``), classifies them into ``overdue``, ``due_today``, and
``upcoming``, formats concise plain-text reminders, and supports checking a task
off directly in its source Markdown file.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

EXCLUDED_DIRS = frozenset({
    ".git", ".obsidian", ".syncthing", "node_modules", "__pycache__",
    ".venv", "venv", "allegati", "Archive",
})
EXCLUDED_FILES = frozenset({
    "INDEX.md", "_INDEX.md", "SYSTEM_PROMPT.md", "HEARTBEAT.md",
    "Audit-Digest.md", "USER_RULES.md",
})

_OPEN_TASK_RE = re.compile(r"^(\s*[-*]\s*\[\s\]\s+)(.+\S)\s*$")
_DUE_PATTERNS = (
    re.compile(r"@due\((\d{4}-\d{2}-\d{2})\)", re.IGNORECASE),
    re.compile(r"(?:due|scadenza|entro)\s*[:\-]?\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE),
    re.compile(r"\b(\d{4}-\d{2}-\d{2})\b"),
)


def _extract_due_date(task_text: str) -> str | None:
    for pat in _DUE_PATTERNS:
        m = pat.search(task_text)
        if m:
            candidate = m.group(1)
            try:
                datetime.strptime(candidate, "%Y-%m-%d")
                return candidate
            except ValueError:
                continue
    return None


def scan_open_tasks(
    vault_dir: Path | str,
    now_dt: datetime | None = None,
    upcoming_days: int = 2,
) -> dict[str, list[dict]]:
    """Scan ``vault_dir`` and categorize open ``- [ ]`` tasks by due date."""
    root = Path(vault_dir)
    today = (now_dt or datetime.now()).date()
    upcoming_limit = today + timedelta(days=max(0, upcoming_days))

    overdue: list[dict] = []
    due_today: list[dict] = []
    upcoming: list[dict] = []
    undated: list[dict] = []

    if not root.exists():
        return {"overdue": overdue, "due_today": due_today, "upcoming": upcoming, "undated": undated}

    for p in sorted(root.rglob("*.md")):
        if not p.is_file() or p.is_symlink():
            continue
        if p.name in EXCLUDED_FILES or p.name.startswith("."):
            continue
        if any(part in EXCLUDED_DIRS for part in p.parts):
            continue
        try:
            rel_parts = p.relative_to(root).parts
        except ValueError:
            continue
        if rel_parts and rel_parts[0] == "garmin_data":
            continue
        rel = str(p.relative_to(root)).replace("\\", "/")
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line_no, raw_line in enumerate(lines, start=1):
            m = _OPEN_TASK_RE.match(raw_line)
            if not m:
                continue
            text = m.group(2).strip()
            due_str = _extract_due_date(text)
            item = {
                "file": rel,
                "path": str(p),
                "line": line_no,
                "task": text,
                "due_date": due_str,
            }
            if due_str is None:
                undated.append(item)
                continue
            due_d = datetime.strptime(due_str, "%Y-%m-%d").date()
            if due_d < today:
                item["days_overdue"] = (today - due_d).days
                overdue.append(item)
            elif due_d == today:
                due_today.append(item)
            elif due_d <= upcoming_limit:
                upcoming.append(item)

    overdue.sort(key=lambda t: t["due_date"])
    upcoming.sort(key=lambda t: t["due_date"])
    return {
        "overdue": overdue,
        "due_today": due_today,
        "upcoming": upcoming,
        "undated": undated,
    }


def format_reminders_message(
    buckets: dict[str, list[dict]],
    include_undated: bool = False,
    max_per_section: int = 10,
) -> str:
    """Render a plain-text Telegram summary of overdue/today/upcoming tasks."""
    overdue = buckets.get("overdue") or []
    due_today = buckets.get("due_today") or []
    upcoming = buckets.get("upcoming") or []
    undated = buckets.get("undated") or []

    lines: list[str] = []
    if overdue:
        lines.append(f"TASK SCADUTI ({len(overdue)}):")
        for t in overdue[:max_per_section]:
            lines.append(f"- [{t['due_date']}] {t['task']} ({t['file']})")
    if due_today:
        if lines:
            lines.append("")
        lines.append(f"TASK IN SCADENZA OGGI ({len(due_today)}):")
        for t in due_today[:max_per_section]:
            lines.append(f"- {t['task']} ({t['file']})")
    if upcoming:
        if lines:
            lines.append("")
        lines.append(f"PROSSIMI 2 GIORNI ({len(upcoming)}):")
        for t in upcoming[:max_per_section]:
            lines.append(f"- [{t['due_date']}] {t['task']} ({t['file']})")
    if include_undated and undated:
        if lines:
            lines.append("")
        lines.append(f"ALTRI TASK APERTI ({len(undated)}):")
        for t in undated[:max_per_section]:
            lines.append(f"- {t['task']} ({t['file']})")

    return "\n".join(lines).strip()


def mark_task_done(vault_dir: Path | str, query: str) -> dict:
    """Find the first open ``- [ ]`` task matching ``query`` and mark it ``- [x]``."""
    needle = (query or "").strip().lower()
    if not needle:
        return {"ok": False, "message": "Specifica una parola chiave del task da completare."}

    buckets = scan_open_tasks(vault_dir, upcoming_days=3650)
    all_tasks = (
        buckets["overdue"]
        + buckets["due_today"]
        + buckets["upcoming"]
        + buckets["undated"]
    )
    match = next((t for t in all_tasks if needle in t["task"].lower()), None)
    if match is None:
        return {"ok": False, "message": f"Nessun task aperto trovato per '{query}'."}

    path = Path(match["path"])
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    idx = match["line"] - 1
    if 0 <= idx < len(lines):
        updated_line = re.sub(r"\[\s\]", "[x]", lines[idx], count=1)
        if updated_line != lines[idx]:
            lines[idx] = updated_line
            path.write_text("".join(lines), encoding="utf-8")
            return {
                "ok": True,
                "file": match["file"],
                "task": match["task"],
                "message": f"Completato: {match['task']} ({match['file']})",
            }
    return {"ok": False, "message": "Impossibile aggiornare la riga del task."}
