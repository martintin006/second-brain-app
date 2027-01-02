"""Episodic User Modeling & Rule Extractor.

Detects corrective replies from the user (e.g., "no,", "instead", "always",
"never", "invece", "sempre", "mai"), distills each correction into one clean
bullet in ``USER_RULES.md`` while removing superseded rules, and provides
helpers to load/inject ``USER_RULES.md`` into the base system prompt.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

APP_DIR = Path(__file__).resolve().parent
DEFAULT_USER_RULES_PATH = APP_DIR / "USER_RULES.md"

_CORRECTION_RE = re.compile(
    r"(?:^\s*no\s*[,!.:]"
    r"|\b(?:da ora in poi|ricorda che|ricorda di|preferisco che|usa sempre|non usare mai"
    r"|from now on|remember that|remember to|always use|never use|don't ever|stop doing|instead of)\b)",
    flags=re.IGNORECASE | re.UNICODE,
)
_WORD_RE = re.compile(r"\w+", flags=re.UNICODE)
_STOPWORDS = frozenset({
    "a", "an", "the", "to", "of", "in", "on", "for", "and", "or", "is", "are", "be",
    "always", "never", "instead", "please", "must", "should", "do", "not", "don",
    "il", "lo", "la", "i", "gli", "le", "di", "da", "in", "per", "con", "e", "o",
    "sempre", "mai", "invece", "non", "che", "un", "una", "uno",
})

_DEFAULT_HEADER = (
    "# User Rules & Preferences\n\n"
    "Short, distilled behavioral rules learned from user corrections.\n"
    "Injected automatically into the assistant's base system prompt.\n\n"
)


def is_corrective_message(user_message: str) -> bool:
    """Return ``True`` if ``user_message`` looks like a behavioral correction."""
    if not user_message or len(user_message.strip()) < 4:
        return False
    return bool(_CORRECTION_RE.search(user_message.strip()))


def _get_configured_repo_dir(repo_dir: Path | str | None = None) -> Path | None:
    if repo_dir is not None:
        return Path(repo_dir)
    try:
        from brain.config import REPO_DIR
        return Path(REPO_DIR)
    except Exception:
        return None


def resolve_user_rules_path(
    rules_path: Path | str | None = None,
    repo_dir: Path | str | None = None,
    for_write: bool = False,
) -> Path:
    """Resolve the canonical ``USER_RULES.md`` path: ``REPO_DIR/USER_RULES.md``
    with fallback to ``APP_DIR/USER_RULES.md``.
    """
    if rules_path is not None:
        return Path(rules_path)
    base_repo = _get_configured_repo_dir(repo_dir)
    if base_repo is not None:
        repo_rules = base_repo / "USER_RULES.md"
        if repo_rules.exists():
            return repo_rules
        if for_write and base_repo.exists():
            return repo_rules
    return DEFAULT_USER_RULES_PATH


def _resolve_rules_path(rules_path: Path | str | None = None, repo_dir: Path | str | None = None) -> Path:
    return resolve_user_rules_path(rules_path=rules_path, repo_dir=repo_dir, for_write=False)


def load_user_rules_text(rules_path: Path | str | None = None, repo_dir: Path | str | None = None) -> str:
    """Read ``USER_RULES.md`` text for base system prompt injection."""
    p = _resolve_rules_path(rules_path=rules_path, repo_dir=repo_dir)
    if not p.exists():
        return ""
    try:
        return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def parse_rule_bullets(text: str) -> list[str]:
    bullets: list[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("- "):
            item = s[2:].strip()
            if item:
                bullets.append(item)
    return bullets


def _normalize_tokens(rule: str) -> set[str]:
    return {t for t in _WORD_RE.findall(rule.lower()) if len(t) >= 3 and t not in _STOPWORDS}


def _rules_conflict_or_overlap(old_rule: str, new_rule: str) -> bool:
    """Heuristic detecting exact duplicates or superseded rules sharing high topic overlap."""
    old_norm = re.sub(r"\s+", " ", old_rule.strip().lower()).rstrip(".")
    new_norm = re.sub(r"\s+", " ", new_rule.strip().lower()).rstrip(".")
    if old_norm == new_norm:
        return True
    old_tok = _normalize_tokens(old_rule)
    new_tok = _normalize_tokens(new_rule)
    if not old_tok or not new_tok:
        return False
    overlap = len(old_tok & new_tok) / min(len(old_tok), len(new_tok))
    # High topic overlap with opposing polarity or near-identical phrasing -> supersede
    return overlap >= 0.70


def distill_rule(correction_text: str, llm_fn: Callable[[str], str] | None = None) -> str:
    """Distill a raw corrective reply into one concise imperative rule bullet."""
    clean = re.sub(r"\s+", " ", (correction_text or "").strip())
    if not clean:
        return ""
    if llm_fn is not None:
        prompt = (
            "Distill the following user correction into ONE short, clean behavioral rule "
            "suitable as a single bullet point in USER_RULES.md (no leading '-', max 140 chars).\n\n"
            f"Correction: {clean}"
        )
        try:
            res = (llm_fn(prompt) or "").strip()
            if res:
                first_line = res.splitlines()[0].strip().lstrip("-*•").strip()
                if first_line:
                    return first_line[:180]
        except Exception:
            pass
    # Deterministic fallback cleanup
    cleaned = re.sub(r"^\s*no\s*[,!.:]\s*", "", clean, flags=re.IGNORECASE).strip()
    if cleaned and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    if cleaned and cleaned[-1] not in ".!":
        cleaned += "."
    return cleaned[:180]


def apply_user_rule(
    correction_text: str,
    rules_path: Path | str | None = None,
    repo_dir: Path | str | None = None,
    llm_fn: Callable[[str], str] | None = None,
) -> dict:
    """Distill ``correction_text``, replace superseded rules, and persist ``USER_RULES.md``."""
    target = resolve_user_rules_path(rules_path=rules_path, repo_dir=repo_dir, for_write=True)
    new_rule = distill_rule(correction_text, llm_fn=llm_fn)
    if not new_rule:
        return {"added": None, "removed": [], "total": 0}

    if target.exists():
        existing_text = target.read_text(encoding="utf-8", errors="replace")
    elif rules_path is None and target != DEFAULT_USER_RULES_PATH and DEFAULT_USER_RULES_PATH.exists():
        existing_text = DEFAULT_USER_RULES_PATH.read_text(encoding="utf-8", errors="replace")
    else:
        existing_text = _DEFAULT_HEADER
    existing_rules = parse_rule_bullets(existing_text)

    kept: list[str] = []
    removed: list[str] = []
    for old in existing_rules:
        if _rules_conflict_or_overlap(old, new_rule):
            removed.append(old)
        else:
            kept.append(old)
    kept.append(new_rule)

    # Preserve non-bullet header lines
    header_lines: list[str] = []
    for line in existing_text.splitlines():
        if line.strip().startswith("- "):
            break
        header_lines.append(line)
    header = "\n".join(header_lines).rstrip()
    if not header:
        header = _DEFAULT_HEADER.rstrip()

    output = header + "\n\n" + "\n".join(f"- {r}" for r in kept) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(output, encoding="utf-8")

    return {"added": new_rule, "removed": removed, "total": len(kept), "path": str(target)}


def inject_user_rules(
    base_prompt: str,
    rules_path: Path | str | None = None,
    repo_dir: Path | str | None = None,
) -> str:
    """Append ``USER_RULES.md`` contents to the base system prompt when non-empty."""
    rules_text = load_user_rules_text(rules_path=rules_path, repo_dir=repo_dir)
    if not rules_text:
        return base_prompt
    return f"{base_prompt}\n\n---\n# Learned User Rules (USER_RULES.md)\n{rules_text}"
