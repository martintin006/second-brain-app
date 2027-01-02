"""Autonomous Feature Proposer (Qwen-only, always announces before building).

Analyzes recurring user commands, corrections, and workflow gaps in telemetry
and proposes concrete new features on Telegram **before** implementing them,
with Approve / Skip inline buttons. Never calls Gemini Cloud.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

APP_DIR = Path(__file__).resolve().parent
DEFAULT_FEATURES_DIR = APP_DIR / "proposals" / "features"


def _default_qwen_propose(prompt: str) -> str:
    from brain.local_llm import call_local_chat_completions, is_llama_ready
    if not is_llama_ready(timeout=2.5):
        raise RuntimeError("Qwen locale (llama-server) non disponibile.")
    resp = call_local_chat_completions(
        messages=[
            {
                "role": "system",
                "content": (
                    "You propose ONE high-value new automation feature for a personal second-brain bot. "
                    "Return strictly JSON: {\"title\": str, \"rationale\": str, \"target_file\": str, \"plan\": str} "
                    "or {\"none\": true} if no strong feature is warranted."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        tools=None,
        max_tokens=512,
        timeout=180,
    )
    msg = (resp.get("choices") or [{}])[0].get("message") or {}
    return (msg.get("content") or "").strip()


def _extract_json(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    s = raw.find("{")
    e = raw.rfind("}")
    if s == -1 or e <= s:
        return None
    try:
        obj = json.loads(raw[s : e + 1])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _features_dir(features_dir: Path | str | None = None) -> Path:
    d = Path(features_dir) if features_dir is not None else DEFAULT_FEATURES_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_feature_proposals(
    status: str | None = "pending",
    features_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    fdir = _features_dir(features_dir)
    items: list[dict[str, Any]] = []
    for p in sorted(fdir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if status is None or data.get("status") == status:
            items.append(data)
    return items


def propose_new_feature(
    telemetry_summary: dict[str, Any],
    features_dir: Path | str | None = None,
    llm_fn: Callable[[str], str] | None = None,
    send_fn: Callable | None = None,
    chat_id: int | None = None,
    thread_id: int | None = None,
) -> dict[str, Any] | None:
    """Ask local Qwen to propose a new feature and announce it on Telegram first."""
    if telemetry_summary.get("total_events", 0) < 3:
        return None

    existing = list_feature_proposals(status=None, features_dir=features_dir)
    existing_titles = {str(x.get("title", "")).strip().lower() for x in existing}

    prompt = (
        "Based on this user telemetry, propose ONE useful new feature for second-brain-app.\n"
        f"Commands used: {json.dumps(telemetry_summary.get('commands', {}), ensure_ascii=False)}\n"
        f"Corrections: {json.dumps((telemetry_summary.get('corrections') or [])[-10:], ensure_ascii=False)}\n"
        f"Tool errors: {json.dumps(telemetry_summary.get('tool_errors', {}), ensure_ascii=False)}\n"
        f"Already proposed titles (do not repeat): {sorted(existing_titles)[:15]}\n\n"
        "Return JSON: {\"title\": str, \"rationale\": str, \"target_file\": str, \"plan\": str} "
        "or {\"none\": true}."
    )
    fn = llm_fn if llm_fn is not None else _default_qwen_propose
    try:
        raw = fn(prompt)
    except Exception:
        return None

    parsed = _extract_json(raw)
    if not parsed or parsed.get("none"):
        return None

    title = str(parsed.get("title") or "").strip()[:120]
    rationale = str(parsed.get("rationale") or "").strip()[:400]
    target_file = str(parsed.get("target_file") or "").strip()[:80]
    plan = str(parsed.get("plan") or "").strip()[:800]
    if not title or title.lower() in existing_titles:
        return None

    pid = f"feat-{uuid.uuid4().hex[:8]}"
    proposal = {
        "id": pid,
        "title": title,
        "rationale": rationale,
        "target_file": target_file or "new_feature.py",
        "plan": plan,
        "status": "pending",
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    path = _features_dir(features_dir) / f"{pid}.json"
    path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")

    # ALWAYS announce the proposed feature to the user first!
    if send_fn is not None and chat_id is not None:
        msg = (
            f"PROPOSTA NUOVA FEATURE [{pid}]\n"
            f"• Titolo: {title}\n"
            f"• File previsto: {proposal['target_file']}\n"
            f"• Perché: {rationale}\n"
            f"• Piano: {plan[:500]}"
        )
        markup = {
            "inline_keyboard": [[
                {"text": "✅ Approva e costruisci", "callback_data": f"approve_feature:{pid}"},
                {"text": "❌ Salta", "callback_data": f"reject_feature:{pid}"},
            ]]
        }
        try:
            send_fn(chat_id, msg, thread_id=thread_id, reply_markup=markup)
        except Exception:
            pass

    return proposal


def update_feature_status(
    proposal_id: str,
    new_status: str,
    features_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    path = _features_dir(features_dir) / f"{proposal_id}.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = new_status
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data
