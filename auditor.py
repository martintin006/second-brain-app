"""Contradiction, Stale Task & Orphan Note Auditor.

Scans the vault for:
- Orphan Markdown notes (zero incoming and zero outgoing ``[[WikiLinks]]``).
- Stale open tasks (``- [ ] ...`` in notes untouched for > 14 days, or bearing
  an explicit date older than 14 days).
- Potential contradictions between a newly edited note and its top-3 similar
  notes in ``vault_index.db`` (conflicting dates, numbers, or rules).

Writes findings to ``Audit-Digest.md`` and returns a concise Telegram summary.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import indexer

EXCLUDED_DIRS = frozenset({
    ".git", ".obsidian", ".syncthing", "node_modules", "__pycache__",
    ".venv", "venv", "allegati",
})
EXCLUDED_FILES = frozenset({
    "INDEX.md", "_INDEX.md", "SYSTEM_PROMPT.md", "HEARTBEAT.md",
    "USER_RULES.md", "Audit-Digest.md", "inbox.md",
})

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]+)?\]\]")
_OPEN_TASK_RE = re.compile(r"^\s*[-*]\s*\[\s\]\s+(.+)$")
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_NUMBER_TOKEN_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:€|EUR|USD|\$|%|km|kg|h|min|gg|days|giorni)?\b", re.IGNORECASE)


def _iter_audit_notes(vault_dir: Path) -> list[Path]:
    if not vault_dir.exists():
        return []
    notes: list[Path] = []
    for p in sorted(vault_dir.rglob("*.md")):
        if not p.is_file() or p.is_symlink():
            continue
        if p.name in EXCLUDED_FILES or p.name.startswith("."):
            continue
        if any(part in EXCLUDED_DIRS for part in p.parts):
            continue
        try:
            rel_parts = p.relative_to(vault_dir).parts
        except ValueError:
            continue
        if len(rel_parts) >= 3 and rel_parts[0] == "garmin_data" and rel_parts[1] == "activities":
            continue
        notes.append(p)
    return notes


def _note_canonical_keys(path: Path, text: str) -> set[str]:
    keys = {path.stem.strip().lower()}
    title = indexer.extract_title(path, text).strip().lower()
    if title:
        keys.add(title)
    return keys


def find_orphan_notes(vault_dir: Path | str) -> list[str]:
    """Return relative paths of notes with zero incoming AND zero outgoing [[WikiLinks]]."""
    root = Path(vault_dir)
    notes = _iter_audit_notes(root)
    key_to_rels: dict[str, set[str]] = {}
    outgoing: dict[str, set[str]] = {}
    incoming: dict[str, set[str]] = {}

    contents: dict[str, str] = {}
    for p in notes:
        rel = str(p.relative_to(root)).replace("\\", "/")
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        contents[rel] = text
        outgoing[rel] = set()
        incoming[rel] = set()
        for k in _note_canonical_keys(p, text):
            key_to_rels.setdefault(k, set()).add(rel)

    for rel, text in contents.items():
        for m in _WIKILINK_RE.finditer(text):
            target_key = m.group(1).strip().lower()
            if not target_key:
                continue
            outgoing[rel].add(target_key)
            for target_rel in key_to_rels.get(target_key, ()):
                if target_rel != rel:
                    incoming[target_rel].add(rel)

    orphans = [
        rel for rel in sorted(contents.keys())
        if not outgoing.get(rel) and not incoming.get(rel)
    ]
    return orphans


def find_stale_tasks(
    vault_dir: Path | str,
    stale_days: int = 14,
    now_dt: datetime | None = None,
) -> list[dict]:
    """Return open ``- [ ]`` tasks older than ``stale_days`` days."""
    root = Path(vault_dir)
    now = now_dt or datetime.now()
    cutoff = now - timedelta(days=stale_days)
    stale: list[dict] = []

    for p in _iter_audit_notes(root):
        rel = str(p.relative_to(root)).replace("\\", "/")
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            mtime_dt = datetime.fromtimestamp(p.stat().st_mtime)
        except OSError:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            m = _OPEN_TASK_RE.match(line)
            if not m:
                continue
            task_text = m.group(1).strip()
            ref_dt = mtime_dt
            date_match = _ISO_DATE_RE.search(task_text)
            if date_match:
                try:
                    ref_dt = datetime.strptime(date_match.group(1), "%Y-%m-%d")
                except ValueError:
                    pass
            if ref_dt <= cutoff:
                age_days = max(0, (now - ref_dt).days)
                stale.append({
                    "file": rel,
                    "line": line_no,
                    "task": task_text[:180],
                    "age_days": age_days,
                })
    return stale


def check_contradictions(
    note_path: Path | str,
    content: str | None = None,
    top_k: int = 3,
    llm_fn: Callable[[str], str] | None = None,
) -> list[dict]:
    """Compare a newly edited note against its top-3 similar notes in ``vault_index.db``.

    Flags conflicting dates, numbers, or rules. Uses ``llm_fn`` when provided,
    otherwise performs a deterministic date/number mismatch check.
    """
    path = Path(note_path)
    text = content if content is not None else (
        path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
    )
    if not text.strip():
        return []

    similar = indexer.find_similar_notes(text, top_k=top_k, exclude_path=path, min_similarity=0.15)
    if not similar:
        return []

    findings: list[dict] = []
    if llm_fn is not None:
        ref_blocks = "\n\n".join(
            f"### {s['title']} ({s['file_path']}, sim={s['similarity']:.2f})\n{s['content'][:1200]}"
            for s in similar
        )
        prompt = (
            "Compare the NEW NOTE against the EXISTING SIMILAR NOTES and flag any "
            "conflicting dates, numbers, prices, deadlines, or rules.\n"
            "If there are NO contradictions, respond strictly with: NONE\n\n"
            f"NEW NOTE ({path.name}):\n{text[:1800]}\n\n"
            f"EXISTING SIMILAR NOTES:\n{ref_blocks}"
        )
        try:
            reply = (llm_fn(prompt) or "").strip()
            if reply and reply.upper() != "NONE":
                findings.append({
                    "source": str(path),
                    "compared_with": [s["file_path"] for s in similar],
                    "summary": reply[:1000],
                })
                return findings
        except Exception:
            pass

    # Deterministic conflict heuristic on shared dates / numeric specs
    new_dates = set(_ISO_DATE_RE.findall(text))
    new_nums = {tok.strip().lower() for tok in _NUMBER_TOKEN_RE.findall(text) if len(tok.strip()) >= 2}
    for s in similar:
        old_text = s.get("content", "")
        old_dates = set(_ISO_DATE_RE.findall(old_text))
        old_nums = {tok.strip().lower() for tok in _NUMBER_TOKEN_RE.findall(old_text) if len(tok.strip()) >= 2}
        if new_dates and old_dates and new_dates != old_dates:
            diff_new = sorted(new_dates - old_dates)[:3]
            diff_old = sorted(old_dates - new_dates)[:3]
            if diff_new and diff_old:
                findings.append({
                    "source": str(path),
                    "compared_with": [s["file_path"]],
                    "summary": f"Date differenti tra '{path.name}' ({', '.join(diff_new)}) e '{s['title']}' ({', '.join(diff_old)}).",
                })
        elif new_nums and old_nums and s["similarity"] >= 0.35:
            diff_new = sorted(new_nums - old_nums)[:4]
            diff_old = sorted(old_nums - new_nums)[:4]
            if diff_new and diff_old:
                findings.append({
                    "source": str(path),
                    "compared_with": [s["file_path"]],
                    "summary": f"Valori numerici diversi tra '{path.name}' ({', '.join(diff_new)}) e '{s['title']}' ({', '.join(diff_old)}).",
                })
    return findings


def compute_vault_health_score(
    vault_dir: Path | str,
    orphans: list[str],
    stale_tasks: list[dict],
    contradictions: list[dict] | None = None,
) -> int:
    """Compute a 0-100 Vault Health Score based on links, task freshness, and conflicts."""
    root = Path(vault_dir)
    total_notes = len(_iter_audit_notes(root))
    if total_notes == 0:
        return 100
    orphan_ratio = len(orphans) / total_notes
    score = 100.0
    score -= min(40.0, orphan_ratio * 40.0)
    score -= min(30.0, len(stale_tasks) * 3.0)
    score -= min(30.0, len(contradictions or []) * 10.0)
    return max(0, min(100, round(score)))


def write_audit_digest(
    vault_dir: Path | str,
    orphans: list[str],
    stale_tasks: list[dict],
    contradictions: list[dict] | None = None,
    now_dt: datetime | None = None,
    health_score: int | None = None,
) -> Path:
    """Write audit findings to ``Audit-Digest.md`` in the vault root."""
    root = Path(vault_dir)
    now = now_dt or datetime.now()
    conflicts = contradictions or []
    score = (
        health_score
        if health_score is not None
        else compute_vault_health_score(root, orphans, stale_tasks, conflicts)
    )
    lines = [
        "---",
        f'date: "{now.strftime("%Y-%m-%d")}"',
        "tags: [audit, digest]",
        "---",
        "",
        f"# Audit Digest ({now.strftime('%Y-%m-%d %H:%M')})",
        "",
        f"- **Vault Health Score:** {score}/100",
        "",
        f"## Note Orfane ({len(orphans)})",
    ]
    if orphans:
        lines.extend(f"- `{rel}`" for rel in orphans)
    else:
        lines.append("- Nessuna nota orfana trovata.")

    lines.append("")
    lines.append(f"## Task Scaduti (>14 giorni) ({len(stale_tasks)})")
    if stale_tasks:
        for t in stale_tasks:
            lines.append(f"- `{t['file']}` (riga {t['line']}, {t['age_days']}g): [ ] {t['task']}")
    else:
        lines.append("- Nessun task obsoleto trovato.")

    lines.append("")
    lines.append(f"## Potenziali Contraddizioni ({len(conflicts)})")
    if conflicts:
        for c in conflicts:
            lines.append(f"- {c['summary']}")
    else:
        lines.append("- Nessuna contraddizione rilevata.")

    digest_path = root / "Audit-Digest.md"
    digest_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return digest_path


def run_vault_audit(
    vault_dir: Path | str,
    stale_days: int = 14,
    contradictions: list[dict] | None = None,
    now_dt: datetime | None = None,
    send_fn: Callable | None = None,
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> dict:
    """Run full audit, persist ``Audit-Digest.md``, and optionally notify Telegram."""
    try:
        indexer.index_vault(vault_dir)
    except Exception:
        pass
    orphans = find_orphan_notes(vault_dir)
    stale = find_stale_tasks(vault_dir, stale_days=stale_days, now_dt=now_dt)
    conflicts = contradictions or []
    health_score = compute_vault_health_score(vault_dir, orphans, stale, conflicts)
    digest_path = write_audit_digest(
        vault_dir, orphans, stale, conflicts, now_dt=now_dt, health_score=health_score
    )

    summary = (
        f"AUDIT VAULT COMPLETATO ({(now_dt or datetime.now()).strftime('%Y-%m-%d')})\n"
        f"• Vault Health Score: {health_score}/100\n"
        f"• Note orfane: {len(orphans)}\n"
        f"• Task aperti >{stale_days}g: {len(stale)}\n"
        f"• Potenziali contraddizioni: {len(conflicts)}\n"
        f"Report completo salvato in Audit-Digest.md."
    )

    if send_fn is not None and chat_id is not None:
        try:
            send_fn(chat_id, summary, thread_id=thread_id, disable_notification=True)
        except Exception:
            pass

    return {
        "digest_path": digest_path,
        "orphans": orphans,
        "stale_tasks": stale,
        "contradictions": conflicts,
        "health_score": health_score,
        "summary": summary,
    }
