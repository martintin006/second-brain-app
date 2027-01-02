"""Lightweight JSONL telemetry collector for self-improvement diagnostics.

Records tool errors, user corrections, heartbeat phase outcomes, worker task
metrics, and user commands in ``CONFIG_DIR/telemetry.jsonl`` with automatic
size-based rotation. Never raises on logging failures.
"""
from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from brain.config import CONFIG_DIR, LOCAL_TZ

TELEMETRY_FILE = CONFIG_DIR / "telemetry.jsonl"
MAX_TELEMETRY_BYTES = 2 * 1024 * 1024  # 2 MB


def _resolve_path(telemetry_file: Path | str | None = None) -> Path:
    return Path(telemetry_file) if telemetry_file is not None else TELEMETRY_FILE


def _rotate_if_needed(path: Path, max_bytes: int = MAX_TELEMETRY_BYTES) -> None:
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            backup = path.with_name(f"{path.name}.1")
            if backup.exists():
                backup.unlink()
            path.rename(backup)
    except OSError:
        pass


def log_event(
    event_type: str,
    payload: dict[str, Any] | None = None,
    telemetry_file: Path | str | None = None,
    now_dt: datetime | None = None,
) -> bool:
    """Append a single JSONL telemetry record safely (never raises)."""
    try:
        path = _resolve_path(telemetry_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(path)
        ts = (now_dt or datetime.now(LOCAL_TZ)).isoformat(timespec="seconds")
        record: dict[str, Any] = {
            "ts": ts,
            "type": str(event_type).strip(),
            "data": dict(payload or {}),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return True
    except Exception:
        return False


def log_tool_error(tool_name: str, error_type: str, detail: str = "", telemetry_file: Path | None = None) -> bool:
    return log_event(
        "tool_error",
        {"tool": str(tool_name), "error_type": str(error_type), "detail": str(detail)[:240]},
        telemetry_file=telemetry_file,
    )


def log_correction(text: str, telemetry_file: Path | None = None) -> bool:
    return log_event(
        "user_correction",
        {"text": str(text).strip()[:280]},
        telemetry_file=telemetry_file,
    )


def log_heartbeat_phase(
    phase: str,
    changed: bool = False,
    detail: str = "",
    telemetry_file: Path | None = None,
) -> bool:
    return log_event(
        "heartbeat_phase",
        {"phase": str(phase), "changed": bool(changed), "detail": str(detail)[:200]},
        telemetry_file=telemetry_file,
    )


def log_worker_task(
    task_id: str,
    title: str,
    ok: bool,
    elapsed_sec: float = 0.0,
    error: str = "",
    telemetry_file: Path | None = None,
) -> bool:
    return log_event(
        "worker_task",
        {
            "task_id": str(task_id),
            "title": str(title)[:120],
            "ok": bool(ok),
            "elapsed_sec": round(float(elapsed_sec), 2),
            "error": str(error)[:200],
        },
        telemetry_file=telemetry_file,
    )


def log_user_command(command: str, telemetry_file: Path | None = None) -> bool:
    clean = str(command or "").strip().split()[0].lower()[:40] if str(command or "").strip() else ""
    if not clean:
        return False
    return log_event("user_command", {"command": clean}, telemetry_file=telemetry_file)


def read_events(
    since_days: int = 14,
    event_types: set[str] | None = None,
    telemetry_file: Path | str | None = None,
    now_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Read telemetry records within the last ``since_days`` days."""
    path = _resolve_path(telemetry_file)
    if not path.exists():
        return []
    now = now_dt or datetime.now(LOCAL_TZ)
    cutoff = now - timedelta(days=max(1, since_days))
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=LOCAL_TZ)

    events: list[dict[str, Any]] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if event_types and rec.get("type") not in event_types:
                continue
            ts_raw = str(rec.get("ts") or "")
            try:
                ts_dt = datetime.fromisoformat(ts_raw)
                if ts_dt.tzinfo is None:
                    ts_dt = ts_dt.replace(tzinfo=LOCAL_TZ)
                if ts_dt < cutoff:
                    continue
            except ValueError:
                pass
            events.append(rec)
    except OSError:
        return []
    return events


def summarize_telemetry(
    since_days: int = 14,
    telemetry_file: Path | str | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate recent telemetry into actionable counts for the evolvers."""
    events = read_events(since_days=since_days, telemetry_file=telemetry_file, now_dt=now_dt)
    tool_errors: Counter[str] = Counter()
    corrections: list[str] = []
    commands: Counter[str] = Counter()
    hb_stats: dict[str, dict[str, int]] = {}
    worker_ok = 0
    worker_err = 0
    worker_errors: list[str] = []

    for rec in events:
        etype = rec.get("type")
        data = rec.get("data") or {}
        if etype == "tool_error":
            key = f"{data.get('tool', '?')}:{data.get('error_type', '?')}"
            tool_errors[key] += 1
        elif etype == "user_correction":
            txt = str(data.get("text", "")).strip()
            if txt:
                corrections.append(txt)
        elif etype == "user_command":
            cmd = str(data.get("command", "")).strip()
            if cmd:
                commands[cmd] += 1
        elif etype == "heartbeat_phase":
            phase = str(data.get("phase", "?"))
            st = hb_stats.setdefault(phase, {"total": 0, "changed": 0})
            st["total"] += 1
            if data.get("changed"):
                st["changed"] += 1
        elif etype == "worker_task":
            if data.get("ok"):
                worker_ok += 1
            else:
                worker_err += 1
                err_txt = str(data.get("error", "")).strip()
                if err_txt:
                    worker_errors.append(err_txt)

    return {
        "total_events": len(events),
        "since_days": since_days,
        "tool_errors": dict(tool_errors.most_common(15)),
        "corrections": corrections[-30:],
        "correction_count": len(corrections),
        "commands": dict(commands.most_common(15)),
        "heartbeat_phases": hb_stats,
        "worker_ok": worker_ok,
        "worker_err": worker_err,
        "worker_errors": worker_errors[-15:],
    }
