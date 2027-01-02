"""Entity Resolution & People/Project Dossiers.

Extracts person names, organizations, and project names from daily notes and
synced emails using a strict JSON schema, creates or loads
``People/{Name}.md`` or ``Projects/{Name}.md`` with YAML frontmatter
(``last_seen``, ``mentions``), and appends deduplicated dated summary bullets
(``- YYYY-MM-DD: {context}``).
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Callable

_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")
_SAFE_NAME_RE = re.compile(r"[^\w\s\-À-ÿ]", flags=re.UNICODE)
_ORG_PROJECT_HEURISTIC_RE = re.compile(
    r"\b(?:progetto|project|iniziativa|cliente|azienda|org)\s*[:\-]?\s*([A-ZÀ-Ý][A-Za-zÀ-ÿ0-9_-]{2,}(?:\s+[A-ZÀ-Ý][A-Za-zÀ-ÿ0-9_-]{2,}){0,2})",
    flags=re.IGNORECASE,
)

ENTITY_EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "people": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["name", "context"],
            },
        },
        "organizations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["name", "context"],
            },
        },
        "projects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["name", "context"],
            },
        },
    },
    "required": ["people", "organizations", "projects"],
}


def _sanitize_dossier_name(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:80] or "Unnamed"


def _normalize_entries(raw_list) -> list[dict[str, str]]:
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_list:
        if isinstance(item, str) and item.strip():
            name = _sanitize_dossier_name(item)
            ctx = "Mentioned in note."
        elif isinstance(item, dict) and str(item.get("name", "")).strip():
            name = _sanitize_dossier_name(str(item["name"]))
            ctx = str(item.get("context", "")).strip() or "Mentioned in note."
        else:
            continue
        key = name.lower()
        if key in seen or len(name) < 2:
            continue
        seen.add(key)
        out.append({"name": name, "context": ctx[:240]})
    return out


def _heuristic_extract_entities(text: str) -> dict[str, list[dict[str, str]]]:
    """Conservative offline fallback entity extractor (never invents junk)."""
    people: list[dict[str, str]] = []
    projects: list[dict[str, str]] = []
    orgs: list[dict[str, str]] = []

    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        for m in _ORG_PROJECT_HEURISTIC_RE.finditer(s):
            label = m.group(0).lower()
            name = _sanitize_dossier_name(m.group(1))
            entry = {"name": name, "context": s[:180]}
            if any(k in label for k in ("cliente", "azienda", "org")):
                orgs.append(entry)
            else:
                projects.append(entry)

    return {
        "people": _normalize_entries(people),
        "organizations": _normalize_entries(orgs),
        "projects": _normalize_entries(projects),
    }


def _default_llm_extract(prompt: str) -> str:
    from brain.local_llm import call_local_chat_completions, is_llama_ready
    if not is_llama_ready(timeout=2.0):
        raise RuntimeError("llama-server unavailable")
    resp = call_local_chat_completions(
        messages=[
            {
                "role": "system",
                "content": (
                    "Extract entities as strict JSON with keys: people, organizations, projects. "
                    "Each key maps to an array of {\"name\": str, \"context\": str}."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        tools=None,
        max_tokens=768,
        timeout=180,
    )
    msg = (resp.get("choices") or [{}])[0].get("message") or {}
    return (msg.get("content") or "").strip()


def extract_entities(
    text: str,
    llm_fn: Callable[[str], str] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Extract ``people``, ``organizations``, and ``projects`` via strict JSON schema."""
    if not text or not text.strip():
        return {"people": [], "organizations": [], "projects": []}

    prompt = (
        "Extract all person names, organizations, and project names from the text below.\n"
        f"Return STRICT JSON matching this schema:\n{json.dumps(ENTITY_EXTRACTION_SCHEMA)}\n\n"
        f"TEXT:\n{text[:6000]}"
    )
    fn = llm_fn if llm_fn is not None else _default_llm_extract
    try:
        raw = fn(prompt)
        m = _JSON_OBJ_RE.search(raw or "")
        if m:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                return {
                    "people": _normalize_entries(parsed.get("people", [])),
                    "organizations": _normalize_entries(parsed.get("organizations", [])),
                    "projects": _normalize_entries(parsed.get("projects", [])),
                }
    except Exception:
        pass
    return _heuristic_extract_entities(text)


def _load_dossier_parts(path: Path) -> tuple[dict[str, str], str]:
    if not path.exists():
        return {}, ""
    raw = path.read_text(encoding="utf-8", errors="replace")
    if not raw.startswith("---"):
        return {}, raw
    lines = raw.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, raw
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            meta: dict[str, str] = {}
            for fm_line in lines[1:idx]:
                if ":" in fm_line:
                    k, _, v = fm_line.partition(":")
                    meta[k.strip()] = v.strip().strip('"').strip("'")
            return meta, "".join(lines[idx + 1 :])
    return {}, raw


def _write_dossier(path: Path, name: str, entity_type: str, meta: dict[str, str], body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = dict(meta)
    meta.setdefault("type", entity_type)
    meta.setdefault("name", name)
    meta.setdefault("last_seen", datetime.now().strftime("%Y-%m-%d"))
    meta.setdefault("mentions", "0")
    fm_lines = ["---"] + [f'{k}: "{v}"' if k in ("name", "type", "last_seen") else f"{k}: {v}" for k, v in meta.items()] + ["---", ""]
    clean_body = body.lstrip("\n")
    if not clean_body:
        clean_body = f"# {name}\n\n## Timeline\n"
    path.write_text("\n".join(fm_lines) + clean_body, encoding="utf-8")


def upsert_entity_dossier(
    vault_dir: Path | str,
    entity_type: str,
    name: str,
    context: str,
    date_str: str | None = None,
) -> tuple[Path, bool]:
    """Create or update ``People/{Name}.md`` or ``Projects/{Name}.md``.

    Appends ``- YYYY-MM-DD: {context}`` avoiding duplicate entries.
    Returns ``(dossier_path, was_updated)``.
    """
    root = Path(vault_dir)
    folder = "People" if entity_type == "person" else "Projects"
    safe_name = _sanitize_dossier_name(name)
    dossier_path = root / folder / f"{safe_name}.md"
    seen_date = (date_str or datetime.now().strftime("%Y-%m-%d")).strip()
    clean_ctx = re.sub(r"\s+", " ", (context or "Mentioned.")).strip()[:240]
    bullet = f"- {seen_date}: {clean_ctx}"

    meta, body = _load_dossier_parts(dossier_path)
    existed = dossier_path.exists()

    if not existed:
        meta = {
            "type": entity_type,
            "name": safe_name,
            "last_seen": seen_date,
            "mentions": "1",
        }
        body = f"# {safe_name}\n\n## Timeline\n{bullet}\n"
        _write_dossier(dossier_path, safe_name, entity_type, meta, body)
        return dossier_path, True

    # Deduplicate existing timeline bullets (case-insensitive whitespace-normalized)
    existing_norm = {
        re.sub(r"\s+", " ", ln.strip()).lower()
        for ln in body.splitlines()
        if ln.strip().startswith("- ")
    }
    if re.sub(r"\s+", " ", bullet).lower() in existing_norm:
        return dossier_path, False

    try:
        mentions = int(str(meta.get("mentions", "0")).strip())
    except ValueError:
        mentions = len(existing_norm)
    meta["mentions"] = str(mentions + 1)
    prev_last = meta.get("last_seen", "")
    if seen_date >= prev_last:
        meta["last_seen"] = seen_date

    updated_body = body.rstrip() + "\n" + bullet + "\n"
    _write_dossier(dossier_path, safe_name, entity_type, meta, updated_body)
    return dossier_path, True


def process_text_for_entities(
    text: str,
    vault_dir: Path | str,
    date_str: str | None = None,
    llm_fn: Callable[[str], str] | None = None,
) -> dict:
    """Extract entities from ``text`` and update matching People/Projects dossiers."""
    extracted = extract_entities(text, llm_fn=llm_fn)
    updated: list[str] = []
    skipped: list[str] = []

    for person in extracted["people"]:
        path, changed = upsert_entity_dossier(vault_dir, "person", person["name"], person["context"], date_str)
        (updated if changed else skipped).append(str(path))
    for org in extracted["organizations"]:
        path, changed = upsert_entity_dossier(vault_dir, "organization", org["name"], org["context"], date_str)
        (updated if changed else skipped).append(str(path))
    for proj in extracted["projects"]:
        path, changed = upsert_entity_dossier(vault_dir, "project", proj["name"], proj["context"], date_str)
        (updated if changed else skipped).append(str(path))

    return {
        "extracted": extracted,
        "updated_dossiers": updated,
        "skipped_duplicates": skipped,
    }
