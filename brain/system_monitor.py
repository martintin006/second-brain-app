import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable
import requests

from brain.config import (
    ALERT_CHAT_ID,
    ALERT_COOLDOWN_SECONDS,
    ALERT_STATE_FILE,
    ALERT_STATE_LOCK,
    ALERT_THREAD_ID,
    BATTERY_LOW_ALERT_PCT,
    BATTERY_TEMP_ALERT_C,
    CONFIG_DIR,
    LLAMA_HEALTH_URL,
    setup_logger,
)
from brain.queue_tools import get_queue_counts
from brain.security import secure_write_text

logger = setup_logger("system-monitor")

BATTERY_SYSFS_DIR = Path("/sys/class/power_supply/battery")
MEMINFO_PATH = Path("/proc/meminfo")
PROC_DIR = Path("/proc")
MONITORED_PROCESSES = ("bot.py", "local_worker.py", "llama-server", "crond")


def _read_text_safe(path: Path) -> str | None:
    try:
        if path.exists():
            return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return None


def _read_battery_via_termux_api() -> dict | None:
    """Fallback batteria via Termux:API (funziona su Android senza root)."""
    bin_path = shutil.which("termux-battery-status")
    if not bin_path:
        return None
    try:
        proc = subprocess.run(
            [bin_path],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
    except Exception:
        return None

    cap = data.get("percentage")
    temp = data.get("temperature")
    status = data.get("status")
    capacity = int(cap) if isinstance(cap, (int, float)) else None
    temp_c = float(temp) if isinstance(temp, (int, float)) else None
    if capacity is None and temp_c is None and not status:
        return None
    return {
        "available": True,
        "capacity_pct": capacity,
        "status": str(status or "N/D"),
        "temp_c": temp_c,
    }


def read_battery_status(base_dir: Path = BATTERY_SYSFS_DIR) -> dict:
    """Legge stato batteria da sysfs Android o via fallback Termux:API."""
    cap_raw = _read_text_safe(base_dir / "capacity")
    status_raw = _read_text_safe(base_dir / "status")
    temp_raw = _read_text_safe(base_dir / "temp")

    capacity: int | None = None
    if cap_raw is not None:
        try:
            capacity = int(cap_raw)
        except ValueError:
            capacity = None

    temp_c: float | None = None
    if temp_raw is not None:
        try:
            temp_c = int(temp_raw) / 10.0
        except ValueError:
            temp_c = None

    available = any(v is not None for v in (capacity, status_raw, temp_c))
    if not available:
        api_res = _read_battery_via_termux_api()
        if api_res is not None:
            return api_res

    return {
        "available": available,
        "capacity_pct": capacity,
        "status": status_raw or "N/D",
        "temp_c": temp_c,
    }


def read_ram_status(meminfo_path: Path = MEMINFO_PATH) -> dict:
    """Legge MemTotal e MemAvailable da /proc/meminfo."""
    raw = _read_text_safe(meminfo_path)
    if not raw:
        return {"available": False}

    values_kb: dict[str, int] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts:
            try:
                values_kb[key.strip()] = int(parts[0])
            except ValueError:
                continue

    total_kb = values_kb.get("MemTotal")
    avail_kb = values_kb.get("MemAvailable")
    if total_kb is None or avail_kb is None or total_kb <= 0:
        return {"available": False}

    total_mb = total_kb / 1024.0
    avail_mb = avail_kb / 1024.0
    used_mb = max(0.0, total_mb - avail_mb)
    used_pct = (used_mb / total_mb) * 100.0
    return {
        "available": True,
        "total_mb": total_mb,
        "avail_mb": avail_mb,
        "used_mb": used_mb,
        "used_pct": used_pct,
    }


def check_processes(
    names: tuple[str, ...] = MONITORED_PROCESSES,
    proc_dir: Path = PROC_DIR,
) -> dict[str, bool | None]:
    """Verifica i processi attivi ispezionando /proc/<pid>/cmdline in pure-Python."""
    if not proc_dir.exists():
        return {name: None for name in names}

    cmdlines: list[str] = []
    try:
        entries = list(proc_dir.iterdir())
    except OSError:
        return {name: None for name in names}

    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        cmd = raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
        if cmd:
            cmdlines.append(cmd)

    result: dict[str, bool | None] = {}
    for name in names:
        result[name] = any(name in cmd for cmd in cmdlines)
    return result


def check_llama_health(url: str = LLAMA_HEALTH_URL, timeout: float = 2.0) -> dict:
    """Esegue health check HTTP su llama-server."""
    try:
        resp = requests.get(url, timeout=timeout)
        if resp.status_code == 200:
            return {"ok": True, "status": "online", "status_code": 200}
        if resp.status_code == 503:
            return {"ok": False, "status": "in caricamento", "status_code": 503}
        return {"ok": False, "status": f"HTTP {resp.status_code}", "status_code": resp.status_code}
    except requests.RequestException:
        return {"ok": False, "status": "offline", "status_code": None}


def read_log_tail(log_path: Path, max_lines: int = 3, max_chars: int = 350) -> str:
    """Restituisce le ultime righe non vuote di un file di log in CONFIG_DIR."""
    if not log_path.exists():
        return "log non ancora presente"
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"errore lettura log ({type(exc).__name__})"

    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        return "log vuoto"
    tail = "\n".join(lines[-max_lines:])
    if len(tail) > max_chars:
        tail = "..." + tail[-(max_chars - 3):]
    return tail


def format_status_report() -> str:
    """Costruisce il cruscotto di stato dispositivo e servizi in testo semplice per Telegram."""
    bat = read_battery_status()
    ram = read_ram_status()
    procs = check_processes()
    llama = check_llama_health()
    counts = get_queue_counts()

    lines = ["STATO SISTEMA SECONDO CERVELLO", ""]

    if bat["available"]:
        cap_txt = f"{bat['capacity_pct']}%" if bat["capacity_pct"] is not None else "N/D"
        temp_txt = f"{bat['temp_c']:.1f} °C" if bat["temp_c"] is not None else "N/D"
        lines.append(f"Batteria: {cap_txt} ({bat['status']}) | Temp: {temp_txt}")
    else:
        lines.append("Batteria: N/D (sysfs non disponibile su questo OS)")

    if ram["available"]:
        lines.append(
            f"RAM: {ram['avail_mb']:.0f} MB liberi su {ram['total_mb']:.0f} MB "
            f"(usati {ram['used_pct']:.1f}%)"
        )
    else:
        lines.append("RAM: N/D (/proc/meminfo non disponibile)")

    lines.append("")
    lines.append("Processi e AI locale:")
    for pname, running in procs.items():
        if running is None:
            icon = "N/D"
        else:
            icon = "attivo" if running else "fermo"
        lines.append(f"• {pname}: {icon}")

    llama_code = f" (HTTP {llama['status_code']})" if llama["status_code"] is not None else ""
    lines.append(f"• llama-server health: {llama['status']}{llama_code}")

    lines.append("")
    lines.append(
        f"Coda Cuoco AI: in attesa {counts['pending']} | in corso {counts['running']} | "
        f"completati {counts['done']} | errori {counts['error']}"
    )

    lines.append("")
    lines.append("Ultimo nightly_tidy.log:")
    lines.append(read_log_tail(CONFIG_DIR / "nightly_tidy.log"))
    lines.append("")
    lines.append("Ultimo morning_brief.log:")
    lines.append(read_log_tail(CONFIG_DIR / "morning_brief.log"))

    return "\n".join(lines)


def _with_alert_state_lock(fn: Callable[[dict], tuple[list[tuple[str, str]], bool]]) -> list[tuple[str, str]]:
    ALERT_STATE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(ALERT_STATE_LOCK, "a+", encoding="utf-8") as lf:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            state: dict = {}
            if ALERT_STATE_FILE.exists():
                try:
                    loaded = json.loads(ALERT_STATE_FILE.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        state = loaded
                except Exception:
                    state = {}
            alerts, modified = fn(state)
            if modified:
                secure_write_text(ALERT_STATE_FILE, json.dumps(state, indent=2))
            return alerts
        finally:
            if os.name == "nt":
                import msvcrt
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def evaluate_health_alerts(
    battery_info: dict | None = None,
    now_ts: float | None = None,
    temp_threshold_c: float = BATTERY_TEMP_ALERT_C,
    low_pct_threshold: int = BATTERY_LOW_ALERT_PCT,
    cooldown_seconds: int = ALERT_COOLDOWN_SECONDS,
) -> list[tuple[str, str]]:
    """Valuta temperatura e carica batteria applicando il cooldown persistente per tipo di allerta."""
    bat = battery_info if battery_info is not None else read_battery_status()
    if not bat.get("available"):
        return []

    now = time.time() if now_ts is None else now_ts

    def _check(state: dict) -> tuple[list[tuple[str, str]], bool]:
        triggered: list[tuple[str, str]] = []
        modified = False

        temp_c = bat.get("temp_c")
        if temp_c is not None and temp_c > temp_threshold_c:
            last_sent = state.get("battery_temp")
            if last_sent is None or (now - float(last_sent) >= cooldown_seconds):
                msg = (
                    f"AVVISO TEMPERATURA BATTERIA\n"
                    f"• Temperatura rilevata: {temp_c:.1f} °C (soglia: {temp_threshold_c:.1f} °C)\n"
                    f"• Stato carica: {bat.get('capacity_pct', 'N/D')}% ({bat.get('status', 'N/D')})\n"
                    f"• Suggerimento: verifica ventilazione o sospendi carichi pesanti su llama-server."
                )
                triggered.append(("battery_temp", msg))
                state["battery_temp"] = now
                modified = True

        cap = bat.get("capacity_pct")
        if cap is not None and cap < low_pct_threshold:
            last_sent = state.get("battery_low")
            if last_sent is None or (now - float(last_sent) >= cooldown_seconds):
                msg = (
                    f"AVVISO BATTERIA SCARICA\n"
                    f"• Livello batteria: {cap}% (soglia: {low_pct_threshold}%)\n"
                    f"• Stato: {bat.get('status', 'N/D')}\n"
                    f"• Suggerimento: collega l'alimentazione per evitare lo spegnimento del nodo."
                )
                triggered.append(("battery_low", msg))
                state["battery_low"] = now
                modified = True

        return triggered, modified

    return _with_alert_state_lock(_check)


def maybe_send_health_alerts(
    send_fn: Callable,
    chat_id: int = ALERT_CHAT_ID,
    thread_id: int | None = ALERT_THREAD_ID,
) -> list[str]:
    """Controlla batteria/temperatura e invia notifiche Telegram rispettando il cooldown."""
    alerts = evaluate_health_alerts()
    sent_types: list[str] = []
    for alert_type, message in alerts:
        try:
            send_fn(chat_id, message, thread_id=thread_id)
            sent_types.append(alert_type)
            logger.warning(f"Allerta hardware inviata: {alert_type}")
        except Exception as exc:
            logger.error(f"Errore invio allerta {alert_type}: {type(exc).__name__}")
    return sent_types
