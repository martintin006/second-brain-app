"""Autonomous Code Evolver (Qwen-only + isolated py_compile & pytest validation).

Generates targeted code fixes or approved new feature modules using ONLY local
Qwen, validates them inside an isolated temporary copy of the repository
(``python -m py_compile`` + ``python -m pytest``), and auto-applies them ONLY
when every check passes. Broken patches are automatically discarded without
touching the live repository. Never calls Gemini Cloud.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from brain.config import CONFIG_DIR

APP_DIR = Path(__file__).resolve().parent
BACKUPS_DIR = CONFIG_DIR / "backups" / "self_improve"

_EXCLUDED_COPY_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"})
_CORE_PROTECTED_FILES = frozenset({"bot.py", "local_worker.py", "heartbeat.py"})
_CORE_PROTECTED_DIRS = frozenset({"brain"})


def is_protected_core_path(app_dir: Path, rel_path: str) -> bool:
    """Return True if ``rel_path`` targets a protected core file or ``brain/``."""
    clean = (rel_path or "").strip().lstrip("/\\")
    if not clean:
        return True
    target = (app_dir / clean).resolve()
    if not target.is_relative_to(app_dir.resolve()):
        return True
    parts = target.relative_to(app_dir.resolve()).parts
    if not parts:
        return True
    if parts[0] in _CORE_PROTECTED_DIRS:
        return True
    if len(parts) == 1 and parts[0] in _CORE_PROTECTED_FILES:
        return True
    return False


def _default_qwen_code_call(prompt: str) -> str:
    """Strictly invoke local Qwen via llama-server. Never calls Gemini Cloud."""
    from brain.local_llm import call_local_chat_completions, is_llama_ready
    if not is_llama_ready(timeout=2.5):
        raise RuntimeError("Qwen locale (llama-server) non disponibile.")
    resp = call_local_chat_completions(
        messages=[
            {
                "role": "system",
                "content": (
                    "You write minimal, safe Python patches for second-brain-app. "
                    "Return strictly JSON: {\"target_file\": str, \"new_content\": str, \"summary\": str} "
                    "or {\"none\": true} if no safe fix is needed."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        tools=None,
        max_tokens=2048,
        timeout=300,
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


def _safe_target_rel(app_dir: Path, rel_path: str, allow_core: bool = False) -> Path | None:
    clean = (rel_path or "").strip().lstrip("/\\")
    if not clean or not clean.endswith(".py"):
        return None
    target = (app_dir / clean).resolve()
    if not target.is_relative_to(app_dir.resolve()):
        return None
    parts = target.relative_to(app_dir.resolve()).parts
    if any(p.startswith(".") or p in _EXCLUDED_COPY_DIRS for p in parts):
        return None
    if not allow_core and is_protected_core_path(app_dir, clean):
        return None
    return target


def _ignore_copy(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in _EXCLUDED_COPY_DIRS or n.endswith(".pyc")}


def validate_patch_in_sandbox(
    app_dir: Path,
    rel_path: str,
    new_content: str,
    run_tests: bool = True,
    pytest_args: list[str] | None = None,
    allow_core: bool = False,
) -> tuple[bool, str]:
    """Validate ``rel_path`` replacement in an isolated temp copy via py_compile + pytest."""
    with tempfile.TemporaryDirectory(prefix="sb_evolve_val_") as tmpdir:
        sandbox = Path(tmpdir) / "app"
        shutil.copytree(app_dir, sandbox, ignore=_ignore_copy)
        target = _safe_target_rel(sandbox, rel_path, allow_core=allow_core)
        if target is None:
            return False, f"Percorso target non valido o protetto: {rel_path}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new_content, encoding="utf-8")

        comp = subprocess.run(
            [sys.executable, "-m", "py_compile", str(target)],
            cwd=sandbox,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if comp.returncode != 0:
            err = (comp.stderr or comp.stdout or "syntax error").strip()
            return False, f"py_compile fallito: {err[:400]}"

        if run_tests and (sandbox / "tests").exists():
            cmd = [sys.executable, "-m", "pytest", "-q", *(pytest_args or [])]
            res = subprocess.run(
                cmd,
                cwd=sandbox,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if res.returncode != 0:
                err = (res.stdout or res.stderr or "pytest failed").strip()
                return False, f"pytest fallito: {err[-500:]}"

    return True, "py_compile e pytest superati."


def _backup_target(target: Path, backup_dir: Path | None = None) -> Path | None:
    if not target.exists():
        return None
    bdir = backup_dir or BACKUPS_DIR
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = bdir / f"{target.name}.{stamp}.bak"
    shutil.copy2(target, dest)
    return dest


def _commit_if_git(app_dir: Path, message: str) -> bool:
    if not (app_dir / ".git").exists():
        return False
    try:
        subprocess.run(["git", "add", "-A"], cwd=app_dir, check=True, capture_output=True)
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=app_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        if not status.stdout.strip():
            return False
        subprocess.run(["git", "commit", "-m", message], cwd=app_dir, check=True, capture_output=True)
        return True
    except Exception:
        return False


def apply_validated_patch(
    rel_path: str,
    new_content: str,
    summary: str = "auto-improvement",
    app_dir: Path | str | None = None,
    backup_dir: Path | None = None,
    run_tests: bool = True,
    pytest_args: list[str] | None = None,
    commit_git: bool = False,
    allow_core: bool = False,
) -> dict[str, Any]:
    """Validate ``new_content`` in sandbox; apply to ``app_dir`` ONLY if validation passes."""
    base = Path(app_dir) if app_dir is not None else APP_DIR
    if not allow_core and is_protected_core_path(base, rel_path):
        clean_check = (rel_path or "").strip().lstrip("/\\")
        if clean_check and clean_check.endswith(".py") and (base / clean_check).resolve().is_relative_to(base.resolve()):
            return {
                "ok": False,
                "applied": False,
                "reason": f"protected_core_file:{rel_path}",
                "detail": "Sovrascrittura automatica dei file core (bot.py, local_worker.py, heartbeat.py, brain/) bloccata.",
            }
    target = _safe_target_rel(base, rel_path, allow_core=allow_core)
    if target is None:
        return {"ok": False, "applied": False, "reason": f"invalid_target:{rel_path}"}

    valid, detail = validate_patch_in_sandbox(
        base,
        rel_path=rel_path,
        new_content=new_content,
        run_tests=run_tests,
        pytest_args=pytest_args,
        allow_core=allow_core,
    )
    if not valid:
        return {"ok": False, "applied": False, "reason": "validation_failed", "detail": detail}

    _backup_target(target, backup_dir=backup_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new_content, encoding="utf-8")

    committed = _commit_if_git(base, f"chore(self-improve): {summary}") if commit_git else False
    return {
        "ok": True,
        "applied": True,
        "target_file": rel_path,
        "summary": summary,
        "validation": detail,
        "committed": committed,
    }


def evolve_code(
    telemetry_summary: dict[str, Any],
    app_dir: Path | str | None = None,
    backup_dir: Path | None = None,
    llm_fn: Callable[[str], str] | None = None,
    run_tests: bool = True,
    commit_git: bool = False,
    allow_core: bool = False,
) -> dict[str, Any]:
    """Ask local Qwen to fix a recurring error, validate in sandbox, and auto-apply if green."""
    base = Path(app_dir) if app_dir is not None else APP_DIR
    tool_errors = telemetry_summary.get("tool_errors") or {}
    worker_errors = telemetry_summary.get("worker_errors") or []
    if not tool_errors and not worker_errors:
        return {"ok": True, "applied": False, "reason": "no_code_errors"}

    prompt = (
        "Inspect these recurring runtime errors and propose ONE minimal, safe Python fix.\n"
        f"Recurring tool errors: {json.dumps(tool_errors, ensure_ascii=False)}\n"
        f"Recent worker errors: {json.dumps(worker_errors[-8:], ensure_ascii=False)}\n"
        "Return strictly JSON: {\"target_file\": \"relative/path.py\", \"new_content\": \"...\", \"summary\": \"...\"} "
        "or {\"none\": true}."
    )
    fn = llm_fn if llm_fn is not None else _default_qwen_code_call
    try:
        raw = fn(prompt)
    except Exception as exc:
        return {"ok": False, "applied": False, "reason": "qwen_unavailable", "detail": str(exc)}

    parsed = _extract_json(raw)
    if not parsed or parsed.get("none"):
        return {"ok": True, "applied": False, "reason": "no_patch_suggested"}

    rel_path = str(parsed.get("target_file") or "").strip()
    new_content = str(parsed.get("new_content") or "")
    summary = str(parsed.get("summary") or "fix recurring error").strip()[:160]
    if not rel_path or not new_content.strip():
        return {"ok": False, "applied": False, "reason": "empty_patch"}

    result = apply_validated_patch(
        rel_path=rel_path,
        new_content=new_content,
        summary=summary,
        app_dir=base,
        backup_dir=backup_dir,
        run_tests=run_tests,
        commit_git=commit_git,
        allow_core=allow_core,
    )

    pdir = base / "proposals" / "code"
    pdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (pdir / f"code_{stamp}.json").write_text(
        json.dumps({"ts": stamp, "target_file": rel_path, "summary": summary, **result}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return result


def build_approved_feature(
    proposal: dict[str, Any],
    app_dir: Path | str | None = None,
    backup_dir: Path | None = None,
    llm_fn: Callable[[str], str] | None = None,
    run_tests: bool = True,
    commit_git: bool = False,
    allow_core: bool = False,
) -> dict[str, Any]:
    """Generate and validate an already-approved feature proposal using local Qwen."""
    base = Path(app_dir) if app_dir is not None else APP_DIR
    target_file = str(proposal.get("target_file") or "new_feature.py").strip()
    title = str(proposal.get("title") or "New feature").strip()
    plan = str(proposal.get("plan") or "").strip()

    prompt = (
        f"Implement the approved feature below as a clean standalone Python module at '{target_file}'.\n"
        f"Title: {title}\n"
        f"Plan: {plan}\n"
        "Return strictly JSON: {\"target_file\": \"" + target_file + "\", \"new_content\": \"...\", \"summary\": \"...\"}."
    )
    fn = llm_fn if llm_fn is not None else _default_qwen_code_call
    try:
        raw = fn(prompt)
    except Exception as exc:
        return {"ok": False, "applied": False, "reason": "qwen_unavailable", "detail": str(exc)}

    parsed = _extract_json(raw)
    if not parsed or not str(parsed.get("new_content") or "").strip():
        return {"ok": False, "applied": False, "reason": "invalid_feature_code"}

    return apply_validated_patch(
        rel_path=str(parsed.get("target_file") or target_file).strip(),
        new_content=str(parsed["new_content"]),
        summary=f"feature: {title}",
        app_dir=base,
        backup_dir=backup_dir,
        run_tests=run_tests,
        commit_git=commit_git,
        allow_core=allow_core,
    )
