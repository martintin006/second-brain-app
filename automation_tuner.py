"""Autonomous Automation Tuner for HEARTBEAT.md.

Monitors heartbeat telemetry (empty vs useful cycles) and safely tunes
``daytime_interval_minutes`` in ``HEARTBEAT.md`` within strict bounds
``[30, 360]`` to save battery/CPU when checks are mostly idle or increase
responsiveness when checks frequently detect changes.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

_INTERVAL_RE = re.compile(r"^(\s*-\s*daytime_interval_minutes\s*:\s*)(\d+)(\s*)$", re.MULTILINE)
MIN_DAYTIME_INTERVAL = 30
MAX_DAYTIME_INTERVAL = 360


def _compute_recommended_interval(current: int, total: int, changed: int) -> tuple[int, str] | None:
    if total < 6:
        return None
    hit_rate = changed / max(1, total)
    if hit_rate <= 0.15 and current < MAX_DAYTIME_INTERVAL:
        new_val = min(MAX_DAYTIME_INTERVAL, current + 30)
        if new_val != current:
            return new_val, f"Hit rate daytime_check basso ({changed}/{total}): intervallo alzato da {current} a {new_val} min."
    if hit_rate >= 0.70 and current > MIN_DAYTIME_INTERVAL:
        new_val = max(MIN_DAYTIME_INTERVAL, current - 30)
        if new_val != current:
            return new_val, f"Hit rate daytime_check alto ({changed}/{total}): intervallo ridotto da {current} a {new_val} min."
    return None


def tune_automations(
    telemetry_summary: dict[str, Any],
    repo_dir: Path | str,
    proposals_dir: Path | str | None = None,
    auto_apply: bool = True,
) -> dict[str, Any]:
    """Inspect heartbeat phase metrics and safely adjust ``HEARTBEAT.md``."""
    base = Path(repo_dir)
    hb_path = base / "HEARTBEAT.md"
    if not hb_path.exists():
        return {"ok": True, "changed": False, "reason": "no_heartbeat_md"}

    phases = telemetry_summary.get("heartbeat_phases") or {}
    daytime = phases.get("daytime_check") or {}
    total = int(daytime.get("total", 0))
    changed_count = int(daytime.get("changed", 0))

    raw = hb_path.read_text(encoding="utf-8", errors="replace")
    m = _INTERVAL_RE.search(raw)
    if not m:
        return {"ok": True, "changed": False, "reason": "no_interval_line"}

    current = int(m.group(2))
    rec = _compute_recommended_interval(current, total, changed_count)
    if rec is None:
        return {"ok": True, "changed": False, "current_interval": current, "reason": "already_optimal"}

    new_val, rationale = rec
    if auto_apply:
        updated = _INTERVAL_RE.sub(rf"\g<1>{new_val}\g<3>", raw, count=1)
        hb_path.write_text(updated, encoding="utf-8")

    if proposals_dir is not None:
        pdir = Path(proposals_dir)
        pdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        (pdir / f"auto_{stamp}.json").write_text(
            json.dumps(
                {
                    "ts": stamp,
                    "old_interval": current,
                    "new_interval": new_val,
                    "rationale": rationale,
                    "auto_applied": bool(auto_apply),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    return {
        "ok": True,
        "changed": bool(auto_apply),
        "old_interval": current,
        "new_interval": new_val,
        "rationale": rationale,
    }
