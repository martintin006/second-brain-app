"""Adaptive Self-Improvement Orchestrator (Qwen-only).

Schedule policy:
- First 30 days from initial activation: runs **daily**.
- After 30 days: switches automatically to **weekly** (every 7 days).

Behavior policy:
- Prompt tuning (`USER_RULES.md` / `SYSTEM_PROMPT.md`), automation tuning
  (`HEARTBEAT.md`), and validated code fixes (`py_compile` + `pytest` green)
  are **auto-applied without asking for confirmation**.
- New features are **always announced on Telegram first** with Approve/Skip
  buttons before any code is written.
- Uses **ONLY local Qwen** (`llama-server`); never calls Gemini Cloud.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import automation_tuner
import code_evolver
import feature_proposer
import prompt_evolver
import telemetry
from brain.config import CONFIG_DIR, LOCAL_TZ
from brain.security import atomic_write_text

STATE_FILE = CONFIG_DIR / "self_improve_state.json"
DAILY_PHASE_DAYS = 30
DAILY_INTERVAL_HOURS = 20
WEEKLY_INTERVAL_DAYS = 7


def _default_state(now_dt: datetime) -> dict[str, Any]:
    return {
        "started_at": now_dt.isoformat(timespec="seconds"),
        "last_run_at": None,
        "run_count": 0,
        "last_summary": "",
    }


def load_state(state_file: Path | None = None, now_dt: datetime | None = None) -> dict[str, Any]:
    now = now_dt or datetime.now(LOCAL_TZ)
    path = state_file or STATE_FILE
    if not path.exists():
        return _default_state(now)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            state = _default_state(now)
            state.update(raw)
            return state
    except Exception:
        pass
    return _default_state(now)


def save_state(state: dict[str, Any], state_file: Path | None = None) -> None:
    path = state_file or STATE_FILE
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2))


def get_current_cadence(state: dict[str, Any], now_dt: datetime | None = None) -> tuple[str, timedelta]:
    """Return ``(label, cooldown)``: daily during first 30 days, weekly afterwards."""
    now = now_dt or datetime.now(LOCAL_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=LOCAL_TZ)
    try:
        started = datetime.fromisoformat(str(state.get("started_at")))
        if started.tzinfo is None:
            started = started.replace(tzinfo=LOCAL_TZ)
    except Exception:
        started = now
    elapsed_days = (now - started).total_seconds() / 86400.0
    if elapsed_days < DAILY_PHASE_DAYS:
        return "daily (mese 1)", timedelta(hours=DAILY_INTERVAL_HOURS)
    return "weekly", timedelta(days=WEEKLY_INTERVAL_DAYS)


def should_run_self_improve(
    now_dt: datetime | None = None,
    force: bool = False,
    state_file: Path | None = None,
) -> tuple[bool, str]:
    now = now_dt or datetime.now(LOCAL_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=LOCAL_TZ)
    state = load_state(state_file=state_file, now_dt=now)
    cadence_label, cooldown = get_current_cadence(state, now_dt=now)
    if force:
        return True, cadence_label
    last_raw = state.get("last_run_at")
    if not last_raw:
        return True, cadence_label
    try:
        last_dt = datetime.fromisoformat(str(last_raw))
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=LOCAL_TZ)
        if (now - last_dt) >= cooldown:
            return True, cadence_label
        return False, cadence_label
    except ValueError:
        return True, cadence_label


def format_status(state_file: Path | None = None, now_dt: datetime | None = None) -> str:
    now = now_dt or datetime.now(LOCAL_TZ)
    state = load_state(state_file=state_file, now_dt=now)
    cadence, _ = get_current_cadence(state, now_dt=now)
    pending = feature_proposer.list_feature_proposals(status="pending")
    return (
        "STATO AUTO-MIGLIORAMENTO (solo Qwen locale)\n"
        f"• Cadenza attiva: {cadence}\n"
        f"• Avviato il: {state.get('started_at', '-')}\n"
        f"• Ultimo ciclo: {state.get('last_run_at') or 'mai'}\n"
        f"• Cicli eseguiti: {state.get('run_count', 0)}\n"
        f"• Proposte nuove feature in attesa: {len(pending)}\n\n"
        "Comandi: /evolve | /evolve now | /evolve proposals"
    )


def run_self_improve_cycle(
    app_dir: Path | str | None = None,
    repo_dir: Path | str | None = None,
    telemetry_file: Path | str | None = None,
    state_file: Path | None = None,
    now_dt: datetime | None = None,
    force: bool = False,
    run_code_tests: bool = True,
    commit_git: bool = False,
    send_fn: Callable | None = None,
    chat_id: int | None = None,
    thread_id: int | None = None,
    prompt_llm_fn: Callable[[str], str] | None = None,
    code_llm_fn: Callable[[str], str] | None = None,
    feature_llm_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Execute one Qwen-only self-improvement cycle respecting the adaptive schedule."""
    now = now_dt or datetime.now(LOCAL_TZ)
    due, cadence = should_run_self_improve(now_dt=now, force=force, state_file=state_file)
    if not due:
        return {"ok": True, "skipped": True, "cadence": cadence}

    state = load_state(state_file=state_file, now_dt=now)
    base_app = Path(app_dir) if app_dir is not None else Path(__file__).resolve().parent
    base_repo = Path(repo_dir) if repo_dir is not None else base_app

    summary = telemetry.summarize_telemetry(since_days=14, telemetry_file=telemetry_file, now_dt=now)

    # 1. Auto-apply prompt refinements ONLY to USER_RULES.md (SYSTEM_PROMPT.md stays proposal-only)
    p_res = prompt_evolver.evolve_prompts(
        summary,
        app_dir=base_app,
        repo_dir=base_repo,
        llm_fn=prompt_llm_fn,
        auto_apply=True,
    )

    # 2. Auto-apply safe HEARTBEAT.md tuning
    a_res = automation_tuner.tune_automations(
        summary,
        repo_dir=base_repo,
        proposals_dir=base_app / "proposals" / "automations",
        auto_apply=True,
    )

    # 3. Auto-apply code fixes ONLY if py_compile + pytest pass in isolated sandbox
    c_res = code_evolver.evolve_code(
        summary,
        app_dir=base_app,
        llm_fn=code_llm_fn,
        run_tests=run_code_tests,
        commit_git=commit_git,
    )

    # 4. Propose ONE new feature (ALWAYS announced on Telegram first before implementing!)
    f_res = feature_proposer.propose_new_feature(
        summary,
        features_dir=base_app / "proposals" / "features",
        llm_fn=feature_llm_fn,
        send_fn=send_fn,
        chat_id=chat_id,
        thread_id=thread_id,
    )

    lines: list[str] = []
    if p_res.get("changed"):
        lines.append(f"• Prompt aggiornati: {len(p_res.get('rules_added', []))} regole in USER_RULES.md")
    if p_res.get("system_proposal_saved"):
        lines.append("• Proposta per SYSTEM_PROMPT.md salvata in proposals/prompts/ (revisione manuale)")
    if a_res.get("changed"):
        lines.append(
            f"• Automazioni ottimizzate: {a_res.get('rationale', 'HEARTBEAT.md aggiornato')}"
        )
    if c_res.get("applied"):
        lines.append(f"• Codice migliorato (test verdi): {c_res.get('target_file')} — {c_res.get('summary')}")
    elif c_res.get("reason") == "validation_failed":
        lines.append(f"• Patch codice scartata automaticamente (test falliti): {c_res.get('detail', '')[:160]}")

    report_text = ""
    if lines:
        report_text = f"AUTO-MIGLIORAMENTO ({cadence})\n" + "\n".join(lines)
        if send_fn is not None and chat_id is not None:
            try:
                send_fn(chat_id, report_text, thread_id=thread_id, disable_notification=True)
            except Exception:
                pass

    state["last_run_at"] = now.isoformat(timespec="seconds")
    state["run_count"] = int(state.get("run_count", 0)) + 1
    state["last_summary"] = report_text or "nessuna modifica necessaria"
    save_state(state, state_file=state_file)

    return {
        "ok": True,
        "skipped": False,
        "cadence": cadence,
        "prompt": p_res,
        "automation": a_res,
        "code": c_res,
        "feature_proposal": f_res,
        "report": report_text,
    }
