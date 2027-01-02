"""Rolling Context Compaction for long chat topic histories.

Estimates tokens quickly (`len(text) // 4`). When a thread exceeds
`threshold_tokens` (default 4,000), the oldest 70% of messages are summarized
into a single `[Session Summary]` block while keeping the latest messages intact.
"""
from __future__ import annotations

from typing import Any, Callable

SESSION_SUMMARY_TAG = "[Session Summary]"
DEFAULT_TOKEN_THRESHOLD = 4000
DEFAULT_COMPACT_RATIO = 0.70


def estimate_tokens(text: str) -> int:
    """Fast character-based token estimator (`len(text) // 4`)."""
    if not text:
        return 0
    return len(str(text)) // 4


def _entry_to_text(entry: dict[str, Any]) -> str:
    """Extract text from either an OpenAI message dict or a bot TOPIC_HISTORY entry."""
    if "content" in entry:
        content = entry.get("content")
        role = entry.get("role", "message")
        return f"{role}: {content}" if isinstance(content, str) else f"{role}: {str(content)}"
    parts: list[str] = []
    if entry.get("user"):
        parts.append(f"user: {entry['user']}")
    if entry.get("assistant"):
        parts.append(f"assistant: {entry['assistant']}")
    return "\n".join(parts)


def estimate_history_tokens(messages: list[dict[str, Any]]) -> int:
    """Sum estimated tokens across all messages in a conversation history."""
    return sum(estimate_tokens(_entry_to_text(m)) for m in (messages or []))


def _build_extractive_summary(old_messages: list[dict[str, Any]], max_chars: int = 1200) -> str:
    """Deterministic fallback summarizer when the local LLM is offline/unavailable."""
    lines: list[str] = []
    for entry in old_messages:
        snippet = _entry_to_text(entry).replace("\n", " ").strip()
        if snippet:
            lines.append(f"- {snippet[:180]}")
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "..."
    return f"{SESSION_SUMMARY_TAG}\nKey facts, decisions & open tasks:\n{body}"


def _default_local_summarize(prompt: str) -> str | None:
    """Summarize via local llama-server (if ready); returns None on failure."""
    try:
        from brain.local_llm import call_local_chat_completions, is_llama_ready
        if not is_llama_ready(timeout=2.0):
            return None
        resp = call_local_chat_completions(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Summarize the conversation into concise bullet points covering "
                        "key facts, decisions made, and open tasks. Plain text only."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            tools=None,
            max_tokens=512,
            timeout=120,
        )
        msg = (resp.get("choices") or [{}])[0].get("message") or {}
        content = (msg.get("content") or "").strip()
        return content or None
    except Exception:
        return None


def summarize_messages(
    old_messages: list[dict[str, Any]],
    summarize_fn: Callable[[str], str | None] | None = None,
) -> str:
    """Summarize ``old_messages`` into a single ``[Session Summary]`` block."""
    transcript = "\n\n".join(_entry_to_text(m) for m in old_messages if _entry_to_text(m).strip())
    prompt = (
        "Compress the following older conversation history into key facts, decisions, "
        "and open tasks:\n\n" + transcript
    )
    fn = summarize_fn if summarize_fn is not None else _default_local_summarize
    try:
        summary = fn(prompt)
    except Exception:
        summary = None
    if summary and summary.strip():
        clean = summary.strip()
        if not clean.startswith(SESSION_SUMMARY_TAG):
            clean = f"{SESSION_SUMMARY_TAG}\n{clean}"
        return clean
    return _build_extractive_summary(old_messages)


def compact_history(
    messages: list[dict[str, Any]],
    threshold_tokens: int = DEFAULT_TOKEN_THRESHOLD,
    compact_ratio: float = DEFAULT_COMPACT_RATIO,
    summarize_fn: Callable[[str], str | None] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Compact oldest ``compact_ratio`` of ``messages`` when over ``threshold_tokens``.

    Returns ``(new_messages, was_compacted)``. Preserves the message schema
    (OpenAI ``{role, content}`` vs bot ``{user, assistant, ts}``).
    """
    if not messages or len(messages) < 2:
        return list(messages or []), False

    if estimate_history_tokens(messages) <= threshold_tokens:
        return list(messages), False

    split_idx = max(1, int(len(messages) * compact_ratio))
    split_idx = min(split_idx, len(messages) - 1)  # Always keep at least the latest message intact

    older = messages[:split_idx]
    recent = messages[split_idx:]
    summary_text = summarize_messages(older, summarize_fn=summarize_fn)

    # Preserve caller's schema
    sample = messages[0]
    if "content" in sample:
        summary_entry: dict[str, Any] = {"role": "system", "content": summary_text}
    else:
        summary_entry = {
            "user": "[Session Context]",
            "assistant": summary_text,
            "ts": recent[0].get("ts", 0),
        }

    return [summary_entry, *recent], True
