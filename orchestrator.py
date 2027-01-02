"""Autonomous Sub-Agent Task Splitter (Map-Reduce Orchestrator).

Breaks large batch requests into independent atomic subtasks under 500 estimated
tokens each, enqueues them into the local worker queue with shared ``parent_id``
and sequential ``step_index``, and merges all sibling outputs once finished.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Callable

from brain.queue_tools import enqueue_subtask_batch, get_sibling_subtasks

MAX_SUBTASK_TOKENS = 500
MAX_SUBTASK_CHARS = MAX_SUBTASK_TOKENS * 4  # matches len(text) // 4 estimator

_JSON_BLOCK_RE = re.compile(r"\[[\s\S]*\]")


def _estimate_tokens(text: str) -> int:
    return len(text or "") // 4


def _trim_to_token_budget(text: str, max_tokens: int = MAX_SUBTASK_TOKENS) -> str:
    max_chars = max_tokens * 4
    clean = (text or "").strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max_chars - 3].rstrip() + "..."


def _parse_subtasks_json(raw: str) -> list[str]:
    """Extract a list of subtask prompt strings from an LLM JSON response."""
    if not raw:
        return []
    candidate = raw.strip()
    match = _JSON_BLOCK_RE.search(candidate)
    if match:
        candidate = match.group(0)
    try:
        parsed = json.loads(candidate)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    for item in parsed:
        if isinstance(item, str) and item.strip():
            out.append(_trim_to_token_budget(item.strip()))
        elif isinstance(item, dict):
            prompt = item.get("subtask_prompt") or item.get("prompt") or item.get("task") or ""
            if isinstance(prompt, str) and prompt.strip():
                out.append(_trim_to_token_budget(prompt.strip()))
    return out


def _deterministic_split(request_text: str, max_subtasks: int = 8) -> list[str]:
    """Fallback splitter when no LLM is available: splits by bullets/paragraphs/sentences."""
    text = (request_text or "").strip()
    if not text:
        return []

    raw_chunks = [
        ln.strip().lstrip("-*•").strip()
        for ln in re.split(r"\n{2,}|\n(?=[-*•\d]+[.)\s])", text)
        if ln.strip()
    ]
    if len(raw_chunks) <= 1:
        raw_chunks = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]

    subtasks: list[str] = []
    for chunk in raw_chunks:
        while len(chunk) > MAX_SUBTASK_CHARS:
            subtasks.append(_trim_to_token_budget(chunk[:MAX_SUBTASK_CHARS]))
            chunk = chunk[MAX_SUBTASK_CHARS:].strip()
        if chunk:
            subtasks.append(_trim_to_token_budget(chunk))
        if len(subtasks) >= max_subtasks:
            break
    return subtasks


def _default_llm_call(prompt: str) -> str:
    from brain.local_llm import call_local_chat_completions, is_llama_ready
    if not is_llama_ready(timeout=2.0):
        raise RuntimeError("llama-server unavailable")
    resp = call_local_chat_completions(
        messages=[
            {
                "role": "system",
                "content": (
                    "You split complex batch requests into independent atomic subtasks. "
                    "Return strictly a JSON array of strings, each under 500 tokens."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        tools=None,
        max_tokens=1024,
        timeout=180,
    )
    msg = (resp.get("choices") or [{}])[0].get("message") or {}
    return (msg.get("content") or "").strip()


def split_request_into_subtasks(
    request_text: str,
    llm_fn: Callable[[str], str] | None = None,
    max_subtasks: int = 8,
) -> list[str]:
    """Prompt an LLM to split ``request_text`` into atomic subtasks (< 500 tokens each)."""
    prompt = (
        f"Break the following batch request into at most {max_subtasks} independent, "
        "atomic subtasks. Each subtask MUST be under 500 tokens and self-contained.\n"
        "Respond strictly with a JSON array of strings.\n\n"
        f"REQUEST:\n{request_text}"
    )
    fn = llm_fn if llm_fn is not None else _default_llm_call
    try:
        raw = fn(prompt)
        subtasks = _parse_subtasks_json(raw)
        if subtasks:
            return subtasks[:max_subtasks]
    except Exception:
        pass
    return _deterministic_split(request_text, max_subtasks=max_subtasks)


def orchestrate_batch_request(
    title: str,
    request_text: str,
    context_files: str = "",
    tool_groups: str = "",
    tainted_source: bool = False,
    llm_fn: Callable[[str], str] | None = None,
    max_subtasks: int = 8,
) -> dict:
    """Split a large request and enqueue all atomic subtasks under one ``parent_id``."""
    subtasks = split_request_into_subtasks(
        request_text,
        llm_fn=llm_fn,
        max_subtasks=max_subtasks,
    )
    parent_id = f"mr-{uuid.uuid4().hex[:8]}"
    task_ids = enqueue_subtask_batch(
        parent_id=parent_id,
        title=title,
        subtask_prompts=subtasks,
        context_files=context_files,
        tool_groups=tool_groups,
        tainted_source=tainted_source,
    )
    return {
        "parent_id": parent_id,
        "task_ids": task_ids,
        "subtasks": subtasks,
        "count": len(task_ids),
    }


def build_merge_prompt(parent_id: str, siblings: list[dict] | None = None) -> str:
    """Construct the final reduce/merge prompt from all completed sibling subtasks."""
    tasks = siblings if siblings is not None else get_sibling_subtasks(parent_id)
    lines = [
        f"Merge the results of all {len(tasks)} completed subtasks for batch '{parent_id}' "
        "into a single coherent, concise final summary in plain Italian text.",
        "",
    ]
    for t in tasks:
        step = t.get("step_index") or "?"
        prompt = t.get("subtask_prompt") or t.get("instructions") or t.get("title", "")
        out = t.get("output") or t.get("summary") or "(no output)"
        lines.append(f"--- Subtask {step} ({t.get('status', 'done')}) ---")
        lines.append(f"Prompt: {prompt[:300]}")
        lines.append(f"Output: {str(out)[:1500]}")
        lines.append("")
    return "\n".join(lines).strip()


def maybe_merge_completed_siblings(
    parent_id: str,
    merge_llm_fn: Callable[[str], str] | None = None,
) -> str | None:
    """If every sibling subtask under ``parent_id`` has finished, run the final merge prompt."""
    if not parent_id:
        return None
    siblings = get_sibling_subtasks(parent_id)
    if not siblings:
        return None
    if any(t.get("status") in ("pending", "running") for t in siblings):
        return None

    merge_prompt = build_merge_prompt(parent_id, siblings)
    fn = merge_llm_fn if merge_llm_fn is not None else _default_llm_call
    try:
        merged = fn(merge_prompt)
        if merged and merged.strip():
            return merged.strip()
    except Exception:
        pass

    # Deterministic merge fallback
    bullets = []
    for t in siblings:
        step = t.get("step_index") or "?"
        out = (t.get("output") or t.get("summary") or "").strip().replace("\n", " ")
        bullets.append(f"- Step {step}: {out[:300]}")
    return f"Riepilogo batch {parent_id} ({len(siblings)} subtask completati):\n" + "\n".join(bullets)
