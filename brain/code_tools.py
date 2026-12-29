import os
import re
import subprocess
import sys
from pathlib import Path

from brain.config import (
    DRY_RUN,
    SANDBOX_DIR,
    SANDBOX_MAX_OUTPUT_CHARS,
    SANDBOX_TIMEOUT_SECONDS,
)

FORBIDDEN_CODE_PATTERNS: tuple[str, ...] = (
    "second-brain-config",
    ".env",
    "token",
    "credentials",
    "subprocess",
    "socket",
)
_FORBIDDEN_DOT_ENV_RE = re.compile(r"\.env(?![a-z])", re.IGNORECASE)

SANDBOX_FILE_LIMIT_BYTES = 10 * 1024 * 1024  # 10 MB
_SAFE_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.py$")


def _truncate_output(text: str, max_chars: int = SANDBOX_MAX_OUTPUT_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    marker = f"\n[... troncato a {max_chars} caratteri ...]"
    keep = max(0, max_chars - len(marker))
    return text[:keep] + marker


def _validate_script_name(script_name: str) -> str:
    raw = (script_name or "").strip()
    if not raw:
        raise ValueError("Nome script vuoto.")
    if "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError("Accesso negato: tentativo di Path Traversal nel nome script.")
    if not _SAFE_SCRIPT_NAME_RE.fullmatch(raw) or raw.startswith("."):
        raise ValueError(
            "Nome script non valido: usa solo lettere, numeri, '_', '-', '.' con estensione .py."
        )
    return raw


def _validate_code_safety(code: str) -> None:
    lowered = code.lower()
    for pattern in FORBIDDEN_CODE_PATTERNS:
        if pattern == ".env":
            matched = bool(_FORBIDDEN_DOT_ENV_RE.search(code))
        else:
            matched = pattern in lowered
        if matched:
            raise ValueError(
                f"Blocco sicurezza sandbox: riferimento non consentito rilevato ('{pattern}')."
            )


def _build_safe_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


def _make_posix_preexec(cpu_seconds: int, fsize_bytes: int):
    def _apply_limits() -> None:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize_bytes, fsize_bytes))

    return _apply_limits


def run_python_sandbox(code: str, script_name: str = "task_script.py") -> str:
    """Salva ed esegue uno script Python isolato in progetti/sandbox/ (timeout 15s, ambiente privo di segreti, limiti CPU/file su POSIX)."""
    clean_name = _validate_script_name(script_name)
    _validate_code_safety(code)

    sandbox_root = SANDBOX_DIR.resolve()
    script_path = (sandbox_root / clean_name).resolve()
    if not script_path.is_relative_to(sandbox_root) or script_path.parent != sandbox_root:
        raise ValueError("Accesso negato: il percorso script esce dalla cartella sandbox.")
    if script_path.exists() and script_path.is_symlink():
        raise ValueError("Accesso negato: symlink non consentito nella sandbox.")

    if DRY_RUN:
        return (
            f"[DRY-RUN SIMULATO] Esecuzione sandbox di '{clean_name}' "
            f"({len(code)} caratteri) in progetti/sandbox/ simulata."
        )

    sandbox_root.mkdir(parents=True, exist_ok=True)
    script_path.write_text(code, encoding="utf-8")

    safe_env = _build_safe_env()
    run_kwargs: dict = {
        "cwd": str(sandbox_root),
        "env": safe_env,
        "timeout": SANDBOX_TIMEOUT_SECONDS,
        "capture_output": True,
        "text": True,
        "errors": "replace",
    }
    if os.name != "nt":
        run_kwargs["preexec_fn"] = _make_posix_preexec(
            SANDBOX_TIMEOUT_SECONDS,
            SANDBOX_FILE_LIMIT_BYTES,
        )

    try:
        proc = subprocess.run([sys.executable, str(script_path)], **run_kwargs)
    except subprocess.TimeoutExpired as exc:
        out_raw = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
        err_raw = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
        parts = [
            f"Script '{clean_name}' interrotto per timeout ({SANDBOX_TIMEOUT_SECONDS}s)."
        ]
        if out_raw.strip():
            parts.append(f"STDOUT parziale:\n{_truncate_output(out_raw.strip())}")
        if err_raw.strip():
            parts.append(f"STDERR parziale:\n{_truncate_output(err_raw.strip())}")
        return "\n\n".join(parts)

    stdout = _truncate_output((proc.stdout or "").strip())
    stderr = _truncate_output((proc.stderr or "").strip())

    lines = [
        f"Script: progetti/sandbox/{clean_name}",
        f"Exit code: {proc.returncode}",
    ]
    if stdout:
        lines.append(f"STDOUT:\n{stdout}")
    if stderr:
        lines.append(f"STDERR:\n{stderr}")
    if not stdout and not stderr:
        lines.append("(Nessun output prodotto)")
    return "\n\n".join(lines)
