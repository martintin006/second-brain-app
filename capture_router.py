"""Multi-Intent Voice & Quick-Capture Router.

Splits a single voice transcript or quick note into three structured arrays:
``notes``, ``tasks``, and ``calendar_events``. Dispatches each item to its
handler (Markdown vault, task list, or Google Calendar) and builds a single
structured plain-text confirmation receipt for Telegram.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2})?)\b")

CAPTURE_SCHEMA = {
    "type": "object",
    "properties": {
        "notes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["content"],
            },
        },
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "due_date": {"type": "string"},
                },
                "required": ["title"],
            },
        },
        "calendar_events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "start_iso": {"type": "string"},
                    "end_iso": {"type": "string"},
                },
                "required": ["summary"],
            },
        },
    },
    "required": ["notes", "tasks", "calendar_events"],
}


def _heuristic_extract(raw_text: str) -> dict[str, list[dict[str, Any]]]:
    """Conservative offline fallback splitter when no LLM is available."""
    notes: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []

    segments = [
        s.strip()
        for s in re.split(r"[\n;]+", raw_text or "")
        if s.strip()
    ]
    for seg in segments:
        low = seg.lower()
        dm = _DATE_RE.search(seg)
        due = dm.group(1) if dm else ""
        if any(k in low for k in ("ricordami", "todo", "task", "da fare", "comprare", "chiamare", "inviare")):
            tasks.append({"title": seg, "due_date": due})
        elif any(k in low for k in ("riunione", "meeting", "appuntamento", "call ", "calendar", "evento")):
            events.append({"summary": seg, "start_iso": due, "end_iso": ""})
        else:
            notes.append({"title": seg[:48], "content": seg})

    return {"notes": notes, "tasks": tasks, "calendar_events": events}


def _default_llm_extract(prompt: str) -> str:
    from brain.local_llm import call_local_chat_completions, is_llama_ready
    if not is_llama_ready(timeout=2.0):
        raise RuntimeError("llama-server unavailable")
    resp = call_local_chat_completions(
        messages=[
            {
                "role": "system",
                "content": (
                    "Split the quick-capture message strictly into JSON with keys "
                    "`notes`, `tasks`, and `calendar_events`."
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


def extract_intents(
    raw_text: str,
    llm_fn: Callable[[str], str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Extract ``notes``, ``tasks``, and ``calendar_events`` arrays from ``raw_text``."""
    text = (raw_text or "").strip()
    if not text:
        return {"notes": [], "tasks": [], "calendar_events": []}

    prompt = (
        "Analyze the quick-capture text below and split it into three JSON arrays: "
        "`notes`, `tasks`, and `calendar_events`.\n"
        f"Schema: {json.dumps(CAPTURE_SCHEMA)}\n\n"
        f"TEXT:\n{text}"
    )
    fn = llm_fn if llm_fn is not None else _default_llm_extract
    try:
        raw = fn(prompt)
        m = _JSON_OBJ_RE.search(raw or "")
        if m:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                return {
                    "notes": _normalize_list(parsed.get("notes", []), default_key="content"),
                    "tasks": _normalize_list(parsed.get("tasks", []), default_key="title"),
                    "calendar_events": _normalize_list(parsed.get("calendar_events", []), default_key="summary"),
                }
    except Exception:
        pass
    return _heuristic_extract(text)


def _normalize_list(items: Any, default_key: str) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            out.append({default_key: item.strip()})
        elif isinstance(item, dict) and str(item.get(default_key, "")).strip():
            out.append(dict(item))
    return out


def _default_note_handler(vault_dir: Path, note: dict[str, Any]) -> str:
    inbox = vault_dir / "inbox.md"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    title = str(note.get("title") or "").strip()
    content = str(note.get("content") or "").strip()
    entry = f"\n- [{stamp}] {title + ': ' if title and title != content else ''}{content}\n"
    existing = inbox.read_text(encoding="utf-8", errors="replace") if inbox.exists() else "# Inbox\n"
    inbox.write_text(existing.rstrip() + entry, encoding="utf-8")
    return f"Salvata in inbox.md: {content[:80]}"


def _default_task_handler(vault_dir: Path, task: dict[str, Any]) -> str:
    tasks_file = vault_dir / "tasks.md"
    tasks_file.parent.mkdir(parents=True, exist_ok=True)
    title = str(task.get("title") or "").strip()
    due = str(task.get("due_date") or "").strip()
    suffix = f" (scadenza: {due})" if due else ""
    line = f"\n- [ ] {title}{suffix}\n"
    existing = tasks_file.read_text(encoding="utf-8", errors="replace") if tasks_file.exists() else "# Tasks\n"
    tasks_file.write_text(existing.rstrip() + line, encoding="utf-8")
    return f"Task aggiunto in tasks.md: {title}{suffix}"


def _default_calendar_handler(event: dict[str, Any]) -> str:
    summary = str(event.get("summary") or "").strip()
    start_iso = str(event.get("start_iso") or "").strip()
    end_iso = str(event.get("end_iso") or "").strip()
    if start_iso and end_iso:
        try:
            from brain.google_tools import exec_create_event
            return str(exec_create_event(summary=summary, start_iso=start_iso, end_iso=end_iso))
        except Exception as exc:
            return f"Evento in attesa ({summary}): errore calendario ({exc})"
    return f"Evento annotato da confermare orario: {summary}" + (f" ({start_iso})" if start_iso else "")


def route_capture(
    raw_text: str,
    vault_dir: Path | str,
    llm_fn: Callable[[str], str] | None = None,
    note_handler: Callable[[dict[str, Any]], str] | None = None,
    task_handler: Callable[[dict[str, Any]], str] | None = None,
    calendar_handler: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Extract intents from ``raw_text``, dispatch each item, and return a Telegram receipt."""
    root = Path(vault_dir)
    intents = extract_intents(raw_text, llm_fn=llm_fn)

    dispatched: dict[str, list[str]] = {"notes": [], "tasks": [], "calendar_events": []}

    for note in intents["notes"]:
        fn = note_handler or (lambda n: _default_note_handler(root, n))
        dispatched["notes"].append(str(fn(note)))

    for task in intents["tasks"]:
        fn = task_handler or (lambda t: _default_task_handler(root, t))
        dispatched["tasks"].append(str(fn(task)))

    for event in intents["calendar_events"]:
        fn = calendar_handler or _default_calendar_handler
        dispatched["calendar_events"].append(str(fn(event)))

    receipt_lines = ["RICEVUTA ACQUISIZIONE RAPIDA"]
    total = sum(len(v) for v in dispatched.values())
    if total == 0:
        receipt_lines.append("Nessuna azione strutturata rilevata nel messaggio.")
    else:
        if dispatched["notes"]:
            receipt_lines.append(f"\nNote ({len(dispatched['notes'])}):")
            receipt_lines.extend(f"- {x}" for x in dispatched["notes"])
        if dispatched["tasks"]:
            receipt_lines.append(f"\nTask ({len(dispatched['tasks'])}):")
            receipt_lines.extend(f"- {x}" for x in dispatched["tasks"])
        if dispatched["calendar_events"]:
            receipt_lines.append(f"\nEventi calendario ({len(dispatched['calendar_events'])}):")
            receipt_lines.extend(f"- {x}" for x in dispatched["calendar_events"])

    return {
        "intents": intents,
        "dispatched": dispatched,
        "receipt": "\n".join(receipt_lines).strip(),
    }
