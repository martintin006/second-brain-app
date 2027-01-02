"""Automatic [[WikiLink]] & Backlink Synthesizer.

Scans note titles and YAML aliases across the vault, converts unlinked mentions
into ``[[Title]]`` while skipping frontmatter, code blocks, inline code, URLs,
Markdown links, headings, and existing wiki-links, and maintains the ``related:``
YAML frontmatter list on target notes when incoming links are added.
"""
from __future__ import annotations

import re
from pathlib import Path

EXCLUDED_DIRS = frozenset({
    ".git", ".obsidian", ".syncthing", "node_modules", "__pycache__",
    ".venv", "venv", "allegati",
})
EXCLUDED_FILES = frozenset({
    "INDEX.md", "_INDEX.md", "SYSTEM_PROMPT.md", "HEARTBEAT.md",
    "USER_RULES.md", "Audit-Digest.md",
})

_PROTECTED_SEGMENT_RE = re.compile(
    r"("
    r"```[\s\S]*?```"                 # fenced backtick code blocks
    r"|~~~[\s\S]*?~~~"                # fenced tilde code blocks
    r"|`[^`\n]+`"                     # inline code
    r"|\[\[[^\]]+\]\]"                # existing [[WikiLinks]]
    r"|\[[^\]]*\]\([^\)]+\)"          # markdown links [label](url)
    r"|https?://[^\s<>)\]]+"          # http(s) URLs
    r"|www\.[^\s<>)\]]+"              # www URLs
    r")",
    flags=re.MULTILINE,
)


def _strip_quotes(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1].strip()
    return v


def _split_frontmatter(text: str) -> tuple[str | None, str]:
    """Return ``(frontmatter_block_inner, body)`` or ``(None, text)``."""
    if not text.startswith("---"):
        return None, text
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            inner = "".join(lines[1:idx])
            body = "".join(lines[idx + 1 :])
            return inner, body
    return None, text


def _parse_yaml_list_field(inner_fm: str, field_name: str) -> list[str]:
    """Extract a YAML list field (inline `[a, b]` or block `- a`) from frontmatter."""
    if not inner_fm:
        return []
    lines = inner_fm.splitlines()
    target_key = field_name.lower()
    items: list[str] = []
    collecting = False
    for line in lines:
        stripped = line.strip()
        if collecting:
            if stripped.startswith("- "):
                val = _strip_quotes(stripped[2:])
                if val:
                    items.append(val)
                continue
            if not stripped:
                continue
            break
        if ":" in stripped:
            k, _, v = stripped.partition(":")
            if k.strip().lower() == target_key:
                val = v.strip()
                if not val:
                    collecting = True
                elif val.startswith("[") and val.endswith("]"):
                    inner = val[1:-1]
                    for part in inner.split(","):
                        p = _strip_quotes(part)
                        if p:
                            items.append(p)
                    break
                else:
                    single = _strip_quotes(val)
                    if single:
                        items.append(single)
                    break
    return items


def _extract_title(path: Path, text: str) -> str:
    inner, body = _split_frontmatter(text)
    if inner:
        for line in inner.splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                if k.strip().lower() == "title":
                    t = _strip_quotes(v)
                    if t:
                        return t
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            h = s[2:].strip()
            if h:
                return h
    return path.stem


def _iter_vault_notes(vault_dir: Path):
    if not vault_dir.exists():
        return
    for path in sorted(vault_dir.rglob("*.md")):
        if not path.is_file() or path.is_symlink():
            continue
        if path.name in EXCLUDED_FILES or path.name.startswith("."):
            continue
        if any(part in EXCLUDED_DIRS for part in path.parts):
            continue
        try:
            rel_parts = path.relative_to(vault_dir).parts
        except ValueError:
            continue
        if len(rel_parts) >= 3 and rel_parts[0] == "garmin_data" and rel_parts[1] == "activities":
            continue
        yield path


def scan_vault_titles(vault_dir: Path | str) -> tuple[dict[str, str], dict[str, Path]]:
    """Scan all Markdown note titles and YAML aliases across ``vault_dir``.

    Returns:
        (alias_to_canonical_title, canonical_title_to_path)
    """
    root = Path(vault_dir)
    lookup_map: dict[str, str] = {}
    title_to_path: dict[str, Path] = {}

    for path in _iter_vault_notes(root) or ():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        title = _extract_title(path, text).strip()
        if not title:
            continue
        title_to_path[title] = path
        if len(title) >= 3:
            lookup_map[title] = title
        stem = path.stem.strip()
        if len(stem) >= 3 and stem not in lookup_map:
            lookup_map[stem] = title
        inner, _ = _split_frontmatter(text)
        if inner:
            for alias in _parse_yaml_list_field(inner, "aliases"):
                clean_alias = alias.strip()
                if len(clean_alias) >= 2:
                    lookup_map[clean_alias] = title

    return lookup_map, title_to_path


def autolink_text(
    text: str,
    lookup_map: dict[str, str],
    current_title: str | None = None,
) -> tuple[str, set[str]]:
    """Turn unlinked mentions of known titles/aliases into ``[[Canonical Title]]``.

    Skips YAML frontmatter, fenced/inline code, URLs, Markdown links, headings,
    and existing wiki-links. Returns ``(linked_text, newly_linked_titles)``.
    """
    if not text or not lookup_map:
        return text, set()

    cur_low = (current_title or "").strip().lower()
    candidates = [
        term for term, canonical in lookup_map.items()
        if term and canonical.strip().lower() != cur_low
    ]
    if not candidates:
        return text, set()

    # Longest terms first so multi-word titles win over substrings
    candidates.sort(key=len, reverse=True)
    lower_to_canonical = {term.lower(): canonical for term, canonical in lookup_map.items()}
    pattern = re.compile(
        r"(?<!\w)(" + "|".join(re.escape(c) for c in candidates) + r")(?!\w)",
        flags=re.IGNORECASE | re.UNICODE,
    )

    inner, body = _split_frontmatter(text)
    prefix = ""
    if inner is not None:
        prefix = f"---\n{inner}---\n"

    linked_targets: set[str] = set()

    def _replace_segment(seg: str) -> str:
        # Process line-by-line so Markdown headings are left untouched
        out_lines: list[str] = []
        for line in seg.splitlines(keepends=True):
            if line.lstrip().startswith("#"):
                out_lines.append(line)
                continue

            def _sub(match: re.Match[str]) -> str:
                matched = match.group(1)
                canonical = lower_to_canonical.get(matched.lower())
                if not canonical or canonical.lower() == cur_low:
                    return matched
                linked_targets.add(canonical)
                return f"[[{canonical}]]"

            out_lines.append(pattern.sub(_sub, line))
        return "".join(out_lines)

    # Split body into alternating plain-text and protected segments
    parts = _PROTECTED_SEGMENT_RE.split(body)
    rebuilt: list[str] = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            rebuilt.append(part)
        else:
            rebuilt.append(_replace_segment(part))

    return prefix + "".join(rebuilt), linked_targets


def update_related_frontmatter(target_path: Path | str, incoming_source_title: str) -> bool:
    """Add ``[[incoming_source_title]]`` to the ``related:`` YAML frontmatter field.

    Returns ``True`` if the file was modified, ``False`` if the link was already present
    or the file does not exist.
    """
    path = Path(target_path)
    source = (incoming_source_title or "").strip().strip("[]")
    if not path.exists() or not source:
        return False

    link_entry = f"[[{source}]]"
    text = path.read_text(encoding="utf-8", errors="replace")
    inner, body = _split_frontmatter(text)

    if inner is None:
        new_fm = f"---\nrelated:\n  - \"{link_entry}\"\n---\n"
        path.write_text(new_fm + text, encoding="utf-8")
        return True

    existing = _parse_yaml_list_field(inner, "related")
    existing_norm = {item.strip().strip("[]").lower() for item in existing}
    if source.lower() in existing_norm:
        return False

    lines = inner.splitlines()
    new_lines: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not replaced and ":" in stripped and stripped.partition(":")[0].strip().lower() == "related":
            replaced = True
            updated_items = existing + [link_entry]
            new_lines.append("related:")
            for item in updated_items:
                clean = item.strip().strip('"').strip("'")
                new_lines.append(f'  - "{clean}"')
            i += 1
            # Skip old block list items under related:
            while i < len(lines) and (lines[i].strip().startswith("- ") or not lines[i].strip()):
                if not lines[i].strip():
                    new_lines.append("")
                i += 1
            continue
        new_lines.append(line)
        i += 1

    if not replaced:
        new_lines.append("related:")
        new_lines.append(f'  - "{link_entry}"')

    new_text = "---\n" + "\n".join(new_lines) + "\n---\n" + body
    path.write_text(new_text, encoding="utf-8")
    return True


def synthesize_links_for_note(
    note_path: Path | str,
    vault_dir: Path | str,
    write: bool = True,
) -> dict:
    """Autolink a note against the vault and update ``related:`` frontmatter on targets."""
    path = Path(note_path)
    root = Path(vault_dir)
    if not path.exists() or path.suffix.lower() != ".md":
        return {"updated_source": False, "linked_targets": [], "updated_backlinks": []}

    lookup_map, title_to_path = scan_vault_titles(root)
    original = path.read_text(encoding="utf-8", errors="replace")
    current_title = _extract_title(path, original)

    linked_text, targets = autolink_text(original, lookup_map, current_title=current_title)
    updated_source = linked_text != original
    if write and updated_source:
        path.write_text(linked_text, encoding="utf-8")

    # Also detect existing [[WikiLinks]] so backlinks stay synced
    all_targets = set(targets)
    _, body = _split_frontmatter(linked_text)
    for m in re.finditer(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", body):
        raw_t = m.group(1).strip()
        canonical = lookup_map.get(raw_t) or (raw_t if raw_t in title_to_path else None)
        if canonical and canonical.lower() != current_title.lower():
            all_targets.add(canonical)

    updated_backlinks: list[str] = []
    if write:
        for target_title in sorted(all_targets):
            target_path = title_to_path.get(target_title)
            if target_path and target_path.resolve() != path.resolve():
                if update_related_frontmatter(target_path, current_title):
                    updated_backlinks.append(target_title)

    return {
        "updated_source": updated_source,
        "linked_targets": sorted(targets),
        "updated_backlinks": updated_backlinks,
    }
