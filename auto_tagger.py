"""Smart Auto-Tagger & YAML Frontmatter Normalizer.

Ensures Markdown notes across the vault have clean YAML frontmatter
(``date``, ``tags``, ``topic``) inferred deterministically from folder structure
and content keywords, without overwriting any existing user-defined fields.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from pathlib import Path

EXCLUDED_DIRS = frozenset({
    ".git", ".obsidian", ".syncthing", "node_modules", "__pycache__",
    ".venv", "venv", "allegati", "garmin_data", "Archive",
})
EXCLUDED_FILES = frozenset({
    "INDEX.md", "_INDEX.md", "SYSTEM_PROMPT.md", "HEARTBEAT.md",
    "inbox.md", "USER_RULES.md", "Audit-Digest.md",
})

_WORD_RE = re.compile(r"[a-zA-ZàèéìòùÀÈÉÌÒÙ]{4,}", flags=re.UNICODE)
_STOPWORDS = frozenset({
    "this", "that", "with", "from", "have", "were", "been", "will", "your", "about",
    "note", "notes", "file", "into", "more", "some", "also", "when", "what", "which",
    "come", "della", "delle", "degli", "nella", "nelle", "negli", "sono", "stato",
    "stata", "essere", "avere", "questo", "questa", "questi", "queste", "quello",
    "molto", "anche", "tutto", "tutta", "tutti", "tutte", "dopo", "prima", "solo",
    "senza", "sopra", "sotto", "dove", "quando", "perche", "perché", "fare", "fatto",
    "oggi", "domani", "ieri", "https", "http", "www", "markdown",
})


def _split_frontmatter(text: str) -> tuple[str | None, str]:
    if not text.startswith("---"):
        return None, text
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return "".join(lines[1:idx]), "".join(lines[idx + 1 :])
    return None, text


def _present_keys(inner_fm: str) -> set[str]:
    keys: set[str] = set()
    for line in inner_fm.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith("- ") and ":" in s:
            k = s.partition(":")[0].strip().lower()
            if k:
                keys.add(k)
    return keys


def infer_topic(note_path: Path, vault_dir: Path) -> str:
    try:
        rel_parts = note_path.resolve().relative_to(vault_dir.resolve()).parts
    except ValueError:
        return "generale"
    if len(rel_parts) >= 2:
        return re.sub(r"[^a-z0-9_]+", "_", rel_parts[0].lower()).strip("_") or "generale"
    return "generale"


def infer_tags(text: str, topic: str, max_tags: int = 4) -> list[str]:
    tags: list[str] = []
    if topic and topic != "generale":
        tags.append(topic.replace("_", "-"))

    # Also keep inline #hashtags present in body
    for m in re.finditer(r"(?<!\S)#([a-zA-Z][a-zA-Z0-9_-]{2,24})\b", text):
        t = m.group(1).lower()
        if t not in tags:
            tags.append(t)
        if len(tags) >= max_tags:
            return tags

    counts = Counter(
        w.lower()
        for w in _WORD_RE.findall(text)
        if w.lower() not in _STOPWORDS
    )
    for word, _ in counts.most_common(max_tags * 2):
        if word not in tags:
            tags.append(word)
        if len(tags) >= max_tags:
            break
    return tags


def normalize_frontmatter_text(
    raw: str,
    note_path: Path | str,
    vault_dir: Path | str,
    date_str: str | None = None,
    max_tags: int = 4,
) -> tuple[str, list[str], list[str]]:
    """Pure in-memory frontmatter normalizer returning ``(new_text, added_fields, tags)``.

    Never overwrites fields the user already specified.
    """
    path = Path(note_path)
    root = Path(vault_dir)
    if path.suffix.lower() != ".md" or path.name in EXCLUDED_FILES:
        return raw, [], []

    inner, body = _split_frontmatter(raw)
    topic = infer_topic(path, root)
    target_date = date_str or (
        datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
        if path.exists()
        else datetime.now().strftime("%Y-%m-%d")
    )
    suggested_tags = infer_tags(body, topic=topic, max_tags=max_tags)

    added_fields: list[str] = []
    if inner is None:
        tags_str = ", ".join(suggested_tags)
        new_fm = (
            "---\n"
            f'date: "{target_date}"\n'
            f"tags: [{tags_str}]\n"
            f"topic: {topic}\n"
            "---\n\n"
        )
        new_text = new_fm + raw.lstrip("\n")
        added_fields = ["date", "tags", "topic"]
    else:
        existing_keys = _present_keys(inner)
        extra_lines: list[str] = []
        if "date" not in existing_keys:
            extra_lines.append(f'date: "{target_date}"')
            added_fields.append("date")
        if "tags" not in existing_keys and "tag" not in existing_keys:
            extra_lines.append(f"tags: [{', '.join(suggested_tags)}]")
            added_fields.append("tags")
        if "topic" not in existing_keys:
            extra_lines.append(f"topic: {topic}")
            added_fields.append("topic")
        if not extra_lines:
            return raw, [], suggested_tags
        updated_inner = inner.rstrip("\n") + "\n" + "\n".join(extra_lines) + "\n"
        new_text = f"---\n{updated_inner}---\n{body}"

    return new_text, added_fields, suggested_tags


def normalize_note_frontmatter(
    note_path: Path | str,
    vault_dir: Path | str,
    write: bool = True,
    max_tags: int = 4,
) -> dict:
    """Ensure ``date``, ``tags``, and ``topic`` exist in YAML frontmatter.

    Never overwrites fields the user already specified.
    """
    path = Path(note_path)
    root = Path(vault_dir)
    if not path.exists() or path.suffix.lower() != ".md" or path.name in EXCLUDED_FILES:
        return {"changed": False, "added_fields": [], "tags": []}

    raw = path.read_text(encoding="utf-8", errors="replace")
    mtime_date = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    new_text, added_fields, suggested_tags = normalize_frontmatter_text(
        raw, path, root, date_str=mtime_date, max_tags=max_tags
    )

    if write and new_text != raw:
        path.write_text(new_text, encoding="utf-8")
        return {"changed": True, "added_fields": added_fields, "tags": suggested_tags}
    return {"changed": False, "added_fields": added_fields, "tags": suggested_tags}


def normalize_vault_frontmatter(vault_dir: Path | str, write: bool = True) -> dict:
    """Normalize YAML frontmatter across all eligible Markdown notes in ``vault_dir``."""
    root = Path(vault_dir)
    if not root.exists():
        return {"scanned": 0, "updated": 0}

    scanned = 0
    updated = 0
    for p in sorted(root.rglob("*.md")):
        if not p.is_file() or p.is_symlink():
            continue
        if p.name in EXCLUDED_FILES or p.name.startswith("."):
            continue
        if any(part in EXCLUDED_DIRS for part in p.parts):
            continue
        scanned += 1
        res = normalize_note_frontmatter(p, root, write=write)
        if res.get("changed"):
            updated += 1
    return {"scanned": scanned, "updated": updated}
