"""Daily Note Auto-Creator & Unfinished Task Rollover.

Creates ``Daily/YYYY-MM-DD.md`` with clean YAML frontmatter, previous/next day
navigation links, today's calendar agenda, and rolls over unfinished ``- [ ]``
tasks from the most recent prior daily note without duplicating entries.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

_OPEN_TASK_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s+(.+\S)\s*$")
_ISO_STEM_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")


def _daily_dir(vault_dir: Path | str) -> Path:
    d = Path(vault_dir) / "Daily"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _find_previous_daily_note(daily_dir: Path, target_date: str) -> Path | None:
    """Return the most recent daily note strictly before ``target_date``."""
    candidates: list[tuple[str, Path]] = []
    for p in daily_dir.glob("*.md"):
        m = _ISO_STEM_RE.match(p.stem)
        if m and m.group(1) < target_date:
            candidates.append((m.group(1), p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def extract_open_tasks(note_path: Path | str) -> list[str]:
    """Extract stripped text of every unchecked ``- [ ]`` task in ``note_path``."""
    path = Path(note_path)
    if not path.exists():
        return []
    tasks: list[str] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _OPEN_TASK_RE.match(line)
            if m:
                tasks.append(m.group(1).strip())
    except OSError:
        return []
    return tasks


def ensure_daily_note(
    vault_dir: Path | str,
    date_dt: datetime | None = None,
    calendar_text: str = "",
    rollover_tasks: bool = True,
) -> dict:
    """Ensure ``Daily/YYYY-MM-DD.md`` exists, optionally rolling over open tasks.

    Returns dict with ``path``, ``created``, ``rolled_over`` (list of tasks),
    and ``previous_note``.
    """
    now = date_dt or datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    prev_dt = now - timedelta(days=1)
    next_dt = now + timedelta(days=1)
    daily_dir = _daily_dir(vault_dir)
    note_path = daily_dir / f"{date_str}.md"

    prev_note = _find_previous_daily_note(daily_dir, date_str)
    prev_link = prev_note.stem if prev_note else prev_dt.strftime("%Y-%m-%d")
    next_link = next_dt.strftime("%Y-%m-%d")

    if note_path.exists():
        return {
            "path": note_path,
            "created": False,
            "rolled_over": [],
            "previous_note": str(prev_note) if prev_note else None,
        }

    rolled_over: list[str] = []
    if rollover_tasks and prev_note is not None:
        seen: set[str] = set()
        for task in extract_open_tasks(prev_note):
            key = re.sub(r"\s+", " ", task).lower()
            if key not in seen:
                seen.add(key)
                rolled_over.append(task)

    lines = [
        "---",
        f'date: "{date_str}"',
        "tags: [daily]",
        "topic: daily",
        "---",
        "",
        f"# {date_str}",
        f"[[{prev_link}]] | [[{next_link}]]",
        "",
        "## Agenda",
    ]
    clean_cal = (calendar_text or "").strip()
    if clean_cal:
        for cal_ln in clean_cal.splitlines()[:25]:
            s = cal_ln.strip()
            if s:
                lines.append(s if s.startswith("-") else f"- {s}")
    else:
        lines.append("- Nessun evento registrato.")

    lines.append("")
    lines.append("## Task")
    if rolled_over:
        for task in rolled_over:
            lines.append(f"- [ ] {task}")
    else:
        lines.append("- ")

    lines.append("")
    lines.append("## Note del giorno")
    lines.append("")

    note_path.write_text("\n".join(lines), encoding="utf-8")
    return {
        "path": note_path,
        "created": True,
        "rolled_over": rolled_over,
        "previous_note": str(prev_note) if prev_note else None,
    }


def append_to_daily_note(
    vault_dir: Path | str,
    text: str,
    date_dt: datetime | None = None,
    section: str = "## Note del giorno",
) -> Path:
    """Append a timestamped bullet to today's daily note (creating it if needed)."""
    now = date_dt or datetime.now()
    info = ensure_daily_note(vault_dir, date_dt=now)
    note_path: Path = info["path"]
    clean = (text or "").strip()
    if not clean:
        return note_path

    stamp = now.strftime("%H:%M")
    bullet = f"- [{stamp}] {clean}"
    existing = note_path.read_text(encoding="utf-8", errors="replace")

    if section in existing:
        parts = existing.split(section, 1)
        tail = parts[1].rstrip()
        updated = f"{parts[0]}{section}{tail}\n{bullet}\n" if tail else f"{parts[0]}{section}\n{bullet}\n"
    else:
        updated = existing.rstrip() + f"\n\n{section}\n{bullet}\n"

    note_path.write_text(updated, encoding="utf-8")
    return note_path
