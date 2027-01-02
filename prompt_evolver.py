"""Autonomous Prompt Evolver (Qwen-only).

Analyzes telemetry (recurring corrections, repeated tool errors) and refines
``USER_RULES.md`` and ``SYSTEM_PROMPT.md`` safely with automatic timestamped
backups so every change is instant to roll back. Never calls Gemini Cloud.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from brain.config import CONFIG_DIR

APP_DIR = Path(__file__).resolve().parent
PROPOSALS_DIR = APP_DIR / "proposals" / "prompts"
BACKUPS_DIR = CONFIG_DIR / "backups" / "self_improve"


def _default_qwen_call(prompt: str) -> str:
    """Strictly invoke local Qwen via llama-server. Never calls Gemini Cloud."""
    from brain.local_llm import call_local_chat_completions, is_llama_ready
    if not is_llama_ready(timeout=2.5):
        raise RuntimeError("Qwen locale (llama-server) non disponibile.")
    resp = call_local_chat_completions(
        messages=[
            {
                "role": "system",
                "content": (
                    "You improve an AI assistant's prompt rules concisely based on telemetry. "
                    "Return strictly plain JSON: {\"rules_to_add\": [str], \"system_addendum\": str, \"rationale\": str}."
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


def _extract_json_dict(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(raw[start : end + 1])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _backup_file(target: Path, backup_dir: Path | None = None) -> Path | None:
    if not target.exists():
        return None
    bdir = backup_dir or BACKUPS_DIR
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = bdir / f"{target.name}.{stamp}.bak"
    shutil.copy2(target, dest)
    return dest


def rollback_last_backup(filename: str, app_dir: Path | None = None, backup_dir: Path | None = None) -> bool:
    """Restore the most recent backup for ``filename``."""
    base = app_dir or APP_DIR
    bdir = backup_dir or BACKUPS_DIR
    if not bdir.exists():
        return False
    backups = sorted(bdir.glob(f"{filename}.*.bak"), reverse=True)
    if not backups:
        return False
    shutil.copy2(backups[0], base / filename)
    return True


def _append_system_addendum(system_prompt_path: Path, addendum: str, backup_dir: Path | None = None) -> bool:
    clean = (addendum or "").strip()
    if not clean or len(clean) < 10 or len(clean) > 600:
        return False
    if not system_prompt_path.exists():
        return False
    current = system_prompt_path.read_text(encoding="utf-8", errors="replace")
    if clean.lower() in current.lower():
        return False
    _backup_file(system_prompt_path, backup_dir=backup_dir)
    header = "\n\n## Regole Auto-Migliorate\n"
    bullet = f"- {clean.lstrip('-*• ').strip()}\n"
    if "## Regole Auto-Migliorate" in current:
        updated = current.rstrip() + "\n" + bullet
    else:
        updated = current.rstrip() + header + bullet
    system_prompt_path.write_text(updated, encoding="utf-8")
    return True


def evolve_prompts(
    telemetry_summary: dict[str, Any],
    app_dir: Path | str | None = None,
    repo_dir: Path | str | None = None,
    backup_dir: Path | None = None,
    llm_fn: Callable[[str], str] | None = None,
    auto_apply: bool = True,
) -> dict[str, Any]:
    """Analyze telemetry with Qwen and auto-apply safe refinements to USER_RULES.md only.

    Any suggested ``SYSTEM_PROMPT.md`` addendum is NEVER applied automatically; it is
    saved strictly as a proposal in ``proposals/prompts/`` for manual review.
    """
    base = Path(app_dir) if app_dir is not None else APP_DIR
    corrections = telemetry_summary.get("corrections") or []
    tool_errors = telemetry_summary.get("tool_errors") or {}
    if not corrections and not tool_errors:
        return {
            "ok": True,
            "changed": False,
            "rules_added": [],
            "system_updated": False,
            "system_proposal_saved": False,
            "reason": "no_signals",
        }

    from user_rules import apply_user_rule, resolve_user_rules_path

    rules_path = resolve_user_rules_path(repo_dir=repo_dir, for_write=True) if repo_dir is not None else (base / "USER_RULES.md")
    existing_rules = rules_path.read_text(encoding="utf-8", errors="replace") if rules_path.exists() else ""

    prompt = (
        "Analyze these recent user corrections and recurring tool errors.\n"
        f"Existing USER_RULES.md:\n{existing_rules[:1500]}\n\n"
        f"Corrections ({len(corrections)}):\n" + "\n".join(f"- {c}" for c in corrections[-12:]) + "\n\n"
        f"Recurring tool errors:\n{json.dumps(tool_errors, ensure_ascii=False)}\n\n"
        "Return strict JSON with:\n"
        "- rules_to_add: up to 2 short new behavioral rules (strings)\n"
        "- system_addendum: one short guardrail sentence for SYSTEM_PROMPT.md (or empty string)\n"
        "- rationale: brief explanation"
    )
    fn = llm_fn if llm_fn is not None else _default_qwen_call
    try:
        raw = fn(prompt)
    except Exception as exc:
        return {"ok": False, "changed": False, "rules_added": [], "system_updated": False, "error": str(exc)}

    parsed = _extract_json_dict(raw)
    if not parsed:
        return {"ok": False, "changed": False, "rules_added": [], "system_updated": False, "error": "invalid_json"}

    rules_to_add = [str(r).strip() for r in (parsed.get("rules_to_add") or []) if str(r).strip()][:3]
    system_addendum = str(parsed.get("system_addendum") or "").strip()
    rationale = str(parsed.get("rationale") or "").strip()[:300]

    # Save record of proposal
    pdir = base / "proposals" / "prompts"
    pdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    proposal_file = pdir / f"prompt_{stamp}.json"
    proposal_record = {
        "ts": stamp,
        "rules_to_add": rules_to_add,
        "system_addendum": system_addendum,
        "system_auto_applied": False,
        "rationale": rationale,
        "auto_applied": bool(auto_apply),
    }
    proposal_file.write_text(json.dumps(proposal_record, ensure_ascii=False, indent=2), encoding="utf-8")

    rules_added: list[str] = []
    # Never auto-modify SYSTEM_PROMPT.md: proposals stay in proposals/prompts/ for manual review.
    system_updated = False
    if auto_apply and rules_to_add:
        _backup_file(rules_path, backup_dir=backup_dir)
        for rule in rules_to_add:
            res = apply_user_rule(rule, rules_path=rules_path, llm_fn=None)
            if res.get("added"):
                rules_added.append(res["added"])

    return {
        "ok": True,
        "changed": bool(rules_added),
        "rules_added": rules_added,
        "system_updated": system_updated,
        "system_proposal_saved": bool(system_addendum),
        "rationale": rationale,
        "proposal_path": str(proposal_file),
    }
