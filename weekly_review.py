"""Weekly Synthesis & Review Generator.

Compiles ``Reviews/YYYY-Www.md`` summarizing notes touched during the last 7
days, completed vs open tasks, recently updated People/Projects dossiers, and
the latest Vault Health Score. Optionally adds a short LLM narrative summary.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

EXCLUDED_DIRS = frozenset({
    ".git", ".obsidian", ".syncthing", "node_modules", "__pycache__",
    ".venv", "venv", "allegati", "garmin_data", "Reviews",
})
EXCLUDED_FILES = frozenset({"INDEX.md", "_INDEX.md", "SYSTEM_PROMPT.md", "HEARTBEAT.md"})

_DONE_TASK_RE = re.compile(r"^\s*[-*]\s*\[[xX]\]\s+(.+\S)\s*$")
_OPEN_TASK_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s+(.+\S)\s*$")


def generate_weekly_review(
    vault_dir: Path | str,
    now_dt: datetime | None = None,
    days_back: int = 7,
    llm_fn: Callable[[str], str] | None = None,
    write: bool = True,
) -> dict:
    """Build and write ``Reviews/YYYY-Www.md`` for the current ISO week."""
    root = Path(vault_dir)
    now = now_dt or datetime.now()
    cutoff = now - timedelta(days=days_back)
    iso_y, iso_w, _ = now.isocalendar()
    week_label = f"{iso_y}-W{iso_w:02d}"

    touched_notes: list[str] = []
    updated_dossiers: list[str] = []
    done_tasks: list[str] = []
    open_tasks: list[str] = []

    if root.exists():
        for p in sorted(root.rglob("*.md")):
            if not p.is_file() or p.is_symlink():
                continue
            if p.name in EXCLUDED_FILES or p.name.startswith("."):
                continue
            if any(part in EXCLUDED_DIRS for part in p.parts):
                continue
            try:
                mtime_dt = datetime.fromtimestamp(p.stat().st_mtime)
            except OSError:
                continue
            if mtime_dt < cutoff:
                continue
            rel = str(p.relative_to(root)).replace("\\", "/")
            touched_notes.append(rel)
            if rel.startswith(("People/", "Projects/")):
                updated_dossiers.append(rel)
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in text.splitlines():
                md = _DONE_TASK_RE.match(line)
                if md:
                    done_tasks.append(f"{md.group(1).strip()} ({rel})")
                    continue
                mo = _OPEN_TASK_RE.match(line)
                if mo:
                    open_tasks.append(f"{mo.group(1).strip()} ({rel})")

    health_score = None
    try:
        import auditor
        orphans = auditor.find_orphan_notes(root)
        stale = auditor.find_stale_tasks(root, stale_days=14, now_dt=now)
        health_score = auditor.compute_vault_health_score(root, orphans, stale, [])
    except Exception:
        pass

    narrative = ""
    if llm_fn is not None:
        prompt = (
            f"Write a concise 3-4 sentence weekly review reflection in plain Italian for {week_label}.\n"
            f"Notes touched: {len(touched_notes)} ({', '.join(touched_notes[:12])})\n"
            f"Completed tasks: {len(done_tasks)} | Open tasks: {len(open_tasks)}\n"
            f"Dossiers updated: {', '.join(updated_dossiers[:8]) or 'none'}\n"
            f"Vault Health Score: {health_score if health_score is not None else 'N/D'}"
        )
        try:
            narrative = (llm_fn(prompt) or "").strip()
        except Exception:
            narrative = ""

    lines = [
        "---",
        f'date: "{now.strftime("%Y-%m-%d")}"',
        f'week: "{week_label}"',
        "tags: [review, weekly]",
        "topic: reviews",
        "---",
        "",
        f"# Review Settimanale {week_label}",
        "",
        "## Indicatori",
        f"- Note create o aggiornate ({days_back}g): {len(touched_notes)}",
        f"- Task completati: {len(done_tasks)}",
        f"- Task ancora aperti: {len(open_tasks)}",
        f"- Dossier People/Projects aggiornati: {len(updated_dossiers)}",
    ]
    if health_score is not None:
        lines.append(f"- Vault Health Score: {health_score}/100")

    if narrative:
        lines.extend(["", "## Sintesi", narrative])

    lines.extend(["", f"## Note Modificate ({len(touched_notes)})"])
    if touched_notes:
        lines.extend(f"- [[{Path(rel).stem}]] (`{rel}`)" for rel in touched_notes[:30])
    else:
        lines.append("- Nessuna nota modificata questa settimana.")

    lines.extend(["", f"## Task Completati ({len(done_tasks)})"])
    if done_tasks:
        lines.extend(f"- [x] {t}" for t in done_tasks[:25])
    else:
        lines.append("- Nessun task completato.")

    lines.extend(["", f"## Task Ancora Aperti ({len(open_tasks)})"])
    if open_tasks:
        lines.extend(f"- [ ] {t}" for t in open_tasks[:25])
    else:
        lines.append("- Nessun task aperto.")

    if updated_dossiers:
        lines.extend(["", f"## Dossier Aggiornati ({len(updated_dossiers)})"])
        lines.extend(f"- `{rel}`" for rel in updated_dossiers[:20])

    content = "\n".join(lines).rstrip() + "\n"
    review_path = root / "Reviews" / f"{week_label}.md"
    if write:
        review_path.parent.mkdir(parents=True, exist_ok=True)
        review_path.write_text(content, encoding="utf-8")

    summary = (
        f"REVIEW SETTIMANALE {week_label}\n"
        f"• Note modificate: {len(touched_notes)}\n"
        f"• Task completati: {len(done_tasks)} | aperti: {len(open_tasks)}\n"
        f"• Dossier aggiornati: {len(updated_dossiers)}"
        + (f"\n• Vault Health Score: {health_score}/100" if health_score is not None else "")
        + f"\nSalvata in Reviews/{week_label}.md."
    )
    return {
        "week": week_label,
        "path": review_path,
        "touched_notes": touched_notes,
        "done_tasks": done_tasks,
        "open_tasks": open_tasks,
        "updated_dossiers": updated_dossiers,
        "health_score": health_score,
        "summary": summary,
    }
