"""Semantic Note Deduplicator & Inbox Merger.

Scans Markdown files in ``Inbox/``, searches ``vault_index.db`` for canonical
notes with similarity > 0.80, merges unique facts into the canonical note while
preserving existing Markdown headings, moves processed inbox files to
``Archive/Merged/`` (never deleting them), and commits the change to Git.
"""
from __future__ import annotations

import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

import indexer

DEFAULT_SIMILARITY_THRESHOLD = 0.80


def _merge_preserving_headings_deterministic(canonical_text: str, inbox_text: str) -> str:
    """Append unique non-heading lines from ``inbox_text`` under a merge section
    while keeping all existing canonical Markdown headings untouched.
    """
    existing_norm = {
        line.strip().lower()
        for line in canonical_text.splitlines()
        if line.strip()
    }
    unique_lines: list[str] = []
    for raw in inbox_text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or s == "---":
            continue
        if s.lower() not in existing_norm:
            unique_lines.append(raw.rstrip())

    if not unique_lines:
        return canonical_text

    stamp = datetime.now().strftime("%Y-%m-%d")
    addition = f"\n\n## Merged from Inbox ({stamp})\n" + "\n".join(unique_lines) + "\n"
    return canonical_text.rstrip() + addition


def merge_note_content(
    canonical_text: str,
    inbox_text: str,
    llm_fn: Callable[[str], str] | None = None,
) -> str:
    """Merge unique facts from ``inbox_text`` into ``canonical_text``, preserving headings."""
    if llm_fn is not None:
        prompt = (
            "Merge unique facts from the INBOX NOTE into the CANONICAL NOTE.\n"
            "STRICT RULES:\n"
            "1. Preserve ALL existing Markdown headings from the canonical note.\n"
            "2. Do not drop existing facts.\n"
            "3. Avoid duplicate bullets or sentences.\n"
            "Return ONLY the merged Markdown document.\n\n"
            f"CANONICAL NOTE:\n{canonical_text}\n\n"
            f"INBOX NOTE:\n{inbox_text}"
        )
        try:
            merged = (llm_fn(prompt) or "").strip()
            if merged:
                # Safety check: ensure original headings are still present
                orig_headings = [
                    ln.strip() for ln in canonical_text.splitlines() if ln.strip().startswith("#")
                ]
                if all(h in merged for h in orig_headings):
                    return merged + ("\n" if not merged.endswith("\n") else "")
        except Exception:
            pass
    return _merge_preserving_headings_deterministic(canonical_text, inbox_text)


def _archive_merged_file(inbox_file: Path, vault_dir: Path) -> Path:
    archive_dir = vault_dir / "Archive" / "Merged"
    archive_dir.mkdir(parents=True, exist_ok=True)
    dest = archive_dir / inbox_file.name
    if dest.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        dest = archive_dir / f"{inbox_file.stem}_{stamp}{inbox_file.suffix}"
    shutil.move(str(inbox_file), str(dest))
    return dest


def _commit_git_changes(vault_dir: Path, message: str) -> bool:
    if not (vault_dir / ".git").exists():
        return False
    try:
        subprocess.run(["git", "add", "-A"], cwd=vault_dir, check=True, capture_output=True)
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=vault_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        if not status.stdout.strip():
            return False
        subprocess.run(["git", "commit", "-m", message], cwd=vault_dir, check=True, capture_output=True)
        return True
    except Exception:
        return False


def find_inbox_duplicates(
    vault_dir: Path | str,
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
) -> list[dict]:
    """Scan ``Inbox/`` for Markdown files matching existing notes above ``threshold``."""
    root = Path(vault_dir)
    inbox_dir = root / "Inbox"
    if not inbox_dir.exists() or not inbox_dir.is_dir():
        return []

    matches: list[dict] = []
    for inbox_file in sorted(inbox_dir.glob("*.md")):
        if not inbox_file.is_file() or inbox_file.name.startswith("."):
            continue
        try:
            text = inbox_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not text.strip():
            continue

        # Search candidates in vault_index.db excluding the inbox file itself AND Archive/Merged files
        candidates = indexer.find_similar_notes(
            text,
            top_k=5,
            exclude_path=inbox_file,
            min_similarity=0.0,
        )
        best = None
        for cand in candidates:
            norm = cand["file_path"].replace("\\", "/").lower()
            if "/inbox/" in norm or norm.startswith("inbox/"):
                continue
            if "/archive/merged/" in norm or norm.startswith("archive/merged/"):
                continue
            sim = max(
                float(cand["similarity"]),
                indexer.compute_tfidf_similarity(text, cand.get("content", "")),
            )
            if sim > threshold:
                best = dict(cand)
                best["similarity"] = round(sim, 4)
                break
        if best is not None:
            matches.append({
                "inbox_path": inbox_file,
                "canonical_path": Path(best["file_path"]),
                "similarity": best["similarity"],
                "title": best["title"],
            })
    return matches


def deduplicate_inbox(
    vault_dir: Path | str,
    threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    llm_fn: Callable[[str], str] | None = None,
    commit_git: bool = True,
) -> dict:
    """Merge duplicate ``Inbox/`` notes into canonical notes and archive originals."""
    root = Path(vault_dir)
    try:
        indexer.index_vault(root)
    except Exception:
        pass
    duplicates = find_inbox_duplicates(root, threshold=threshold)
    merged_items: list[dict] = []
    errors: list[str] = []

    for item in duplicates:
        inbox_file: Path = item["inbox_path"]
        canonical_file: Path = item["canonical_path"]
        if not canonical_file.exists():
            continue
        try:
            inbox_text = inbox_file.read_text(encoding="utf-8", errors="replace")
            canonical_text = canonical_file.read_text(encoding="utf-8", errors="replace")
            merged_text = merge_note_content(canonical_text, inbox_text, llm_fn=llm_fn)
            canonical_file.write_text(merged_text, encoding="utf-8")
            archived_to = _archive_merged_file(inbox_file, root)
            merged_items.append({
                "inbox": str(inbox_file),
                "canonical": str(canonical_file),
                "archived_to": str(archived_to),
                "similarity": item["similarity"],
            })
        except Exception as exc:
            errors.append(f"{inbox_file.name}: {exc}")

    committed = False
    if merged_items and commit_git:
        committed = _commit_git_changes(
            root,
            f"Merge {len(merged_items)} duplicate Inbox note(s) into canonical notes",
        )

    return {
        "scanned": len(duplicates),
        "merged": merged_items,
        "committed": committed,
        "errors": errors,
    }
