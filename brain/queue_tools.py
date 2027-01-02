import json
import os
import uuid
from datetime import datetime
from typing import Any, Callable
from brain.config import LOCAL_TZ, TASK_QUEUE_FILE, TASK_QUEUE_LOCK
from brain.security import secure_write_text

MAX_HISTORY_ARCHIVE = 30


def with_queue_lock(fn: Callable[[dict], tuple[Any, bool]]) -> Any:
    TASK_QUEUE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(TASK_QUEUE_LOCK, "a+", encoding="utf-8") as lf:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            if TASK_QUEUE_FILE.exists():
                try:
                    data = json.loads(TASK_QUEUE_FILE.read_text(encoding="utf-8"))
                except Exception:
                    data = {"tasks": []}
            else:
                data = {"tasks": []}
            data.setdefault("tasks", [])
            result, modified = fn(data)
            if modified:
                secure_write_text(TASK_QUEUE_FILE, json.dumps(data, ensure_ascii=False, indent=2))
            return result
        finally:
            if os.name == "nt":
                import msvcrt
                lf.seek(0)
                msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def enqueue_system_task(
    title: str,
    instructions: str,
    context_files: str = "",
    tool_groups: str = "",
    notify_on_complete: bool = False,
    tainted_source: bool = False,
    dedupe_key: str = "",
    parent_id: str | None = None,
    step_index: int | None = None,
    subtask_prompt: str = "",
    output: str | None = None,
) -> str:
    """Accoda un task interno (es. da Heartbeat o orchestrator) con supporto sub-task map-reduce."""
    def _add(data: dict):
        if dedupe_key:
            for existing in data["tasks"]:
                if existing.get("status") in ("pending", "running") and existing.get("dedupe_key") == dedupe_key:
                    return f"Task equivalente già attivo/in attesa ([#{existing['id']}]), nessun duplicato creato.", False
        task_id = uuid.uuid4().hex[:8]
        now_iso = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
        data["tasks"].append({
            "id": task_id,
            "title": title.strip(),
            "instructions": instructions.strip(),
            "context_files": context_files.strip(),
            "tool_groups": tool_groups.strip().lower(),
            "status": "pending",
            "notify_on_complete": bool(notify_on_complete),
            "tainted_source": bool(tainted_source),
            "dedupe_key": dedupe_key.strip(),
            "parent_id": parent_id,
            "step_index": step_index,
            "subtask_prompt": subtask_prompt.strip(),
            "output": output,
            "created_at": now_iso,
            "started_at": None,
            "finished_at": None,
            "summary": None,
        })
        pending_count = sum(1 for t in data["tasks"] if t["status"] in ("pending", "running"))
        return (
            f"Comanda #{task_id} ('{title.strip()}') inserita nella coda del Cuoco AI locale. "
            f"Totale task attivi/in attesa: {pending_count}. Riceverai notifica nel Topic dedicato appena completata."
        ), True

    return with_queue_lock(_add)


def enqueue_local_task(title: str, instructions: str, context_files: str = "", tool_groups: str = "") -> str:
    """Accoda un compito complesso, lungo o multi-step all'AI locale (Qwen 3.5 9B) che lavora 24/7 in autonomia e avvisa nel Topic dedicato quando finisce.
    tool_groups: elenco separato da virgole tra 'web', 'gmail', 'calendar', 'drive_export', 'code', 'garmin', oppure 'all'.
    """
    return enqueue_system_task(
        title=title,
        instructions=instructions,
        context_files=context_files,
        tool_groups=tool_groups,
        notify_on_complete=True,
        tainted_source=False,
    )


def check_local_queue() -> str:
    """Controlla lo stato della coda di lavoro dell'AI locale (task in corso, in attesa e ultimi completati)."""
    def _read(data: dict):
        tasks = data["tasks"]
        if not tasks:
            return "La coda del Cuoco AI locale è completamente vuota.", False
        running = [t for t in tasks if t["status"] == "running"]
        pending = [t for t in tasks if t["status"] == "pending"]
        done = [t for t in tasks if t["status"] in ("done", "error")][-5:]
        lines = []
        if running:
            lines.append("🔥 IN LAVORAZIONE ORA:")
            for t in running:
                lines.append(f"  - [#{t['id']}] {t['title']} (avviato alle {t['started_at']})")
        if pending:
            lines.append(f"⏳ IN CODA ({len(pending)}):")
            for t in pending:
                lines.append(f"  - [#{t['id']}] {t['title']} (inserito {t['created_at']})")
        if done:
            lines.append("✅ ULTIMI COMPLETATI:")
            for t in done:
                icon = "✅" if t["status"] == "done" else "⚠️"
                lines.append(f"  - {icon} [#{t['id']}] {t['title']} ({t['finished_at']})")
        return "\n".join(lines) if lines else "Nessun task registrato.", False

    return with_queue_lock(_read)


def clear_pending_tasks() -> int:
    def _clear(data: dict):
        before = len(data["tasks"])
        data["tasks"] = [t for t in data["tasks"] if t["status"] != "pending"]
        removed = before - len(data["tasks"])
        return removed, removed > 0

    return with_queue_lock(_clear)


def get_running_task() -> dict | None:
    """Restituisce una copia del task attualmente in stato 'running', oppure None se il Cuoco è libero."""
    def _find_running(data: dict):
        for t in data["tasks"]:
            if t.get("status") == "running":
                return dict(t), False
        return None, False

    return with_queue_lock(_find_running)


def get_queue_counts() -> dict[str, int]:
    """Restituisce i contatori per stato ('pending', 'running', 'done', 'error') senza modificare la coda."""
    def _count(data: dict):
        counts = {"pending": 0, "running": 0, "done": 0, "error": 0}
        for t in data["tasks"]:
            st = t.get("status", "")
            if st in counts:
                counts[st] += 1
        return counts, False

    return with_queue_lock(_count)


def claim_next_task() -> dict | None:
    def _claim(data: dict):
        for t in data["tasks"]:
            if t["status"] == "running":
                return dict(t), False
        for t in data["tasks"]:
            if t["status"] == "pending":
                t["status"] = "running"
                t["started_at"] = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
                return dict(t), True
        return None, False

    return with_queue_lock(_claim)


def complete_task(task_id: str, status: str, summary: str, output: str | None = None) -> int:
    def _done(data: dict):
        for t in data["tasks"]:
            if t["id"] == task_id:
                t["status"] = status
                t["finished_at"] = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
                t["summary"] = summary[:2000]
                t["output"] = (output if output is not None else summary)[:4000]
                break
        active = [t for t in data["tasks"] if t["status"] in ("pending", "running")]
        finished = [t for t in data["tasks"] if t["status"] in ("done", "error")][-MAX_HISTORY_ARCHIVE:]
        data["tasks"] = active + finished
        remaining = sum(1 for t in active if t["status"] == "pending")
        return remaining, True

    return with_queue_lock(_done)


def get_sibling_subtasks(parent_id: str) -> list[dict]:
    """Return all tasks belonging to ``parent_id`` sorted by ``step_index``."""
    if not parent_id:
        return []

    def _fetch(data: dict):
        siblings = [
            dict(t) for t in data["tasks"]
            if t.get("parent_id") == parent_id
        ]
        siblings.sort(key=lambda t: (t.get("step_index") is None, t.get("step_index") or 0))
        return siblings, False

    return with_queue_lock(_fetch)


def enqueue_subtask_batch(
    parent_id: str,
    title: str,
    subtask_prompts: list[str],
    context_files: str = "",
    tool_groups: str = "",
    tainted_source: bool = False,
) -> list[str]:
    """Enqueue an ordered sequence of atomic subtasks sharing ``parent_id``."""
    def _batch(data: dict):
        created_ids: list[str] = []
        now_iso = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
        for idx, prompt in enumerate(subtask_prompts, start=1):
            clean = (prompt or "").strip()
            if not clean:
                continue
            task_id = uuid.uuid4().hex[:8]
            data["tasks"].append({
                "id": task_id,
                "title": f"{title.strip()} [{idx}/{len(subtask_prompts)}]",
                "instructions": clean,
                "subtask_prompt": clean,
                "context_files": context_files.strip(),
                "tool_groups": tool_groups.strip().lower(),
                "status": "pending",
                "notify_on_complete": False,
                "tainted_source": bool(tainted_source),
                "dedupe_key": "",
                "parent_id": parent_id,
                "step_index": idx,
                "output": None,
                "created_at": now_iso,
                "started_at": None,
                "finished_at": None,
                "summary": None,
            })
            created_ids.append(task_id)
        return created_ids, bool(created_ids)

    return with_queue_lock(_batch)


def record_subtask_output(task_id: str, output: str) -> None:
    """Persist ``output`` on a subtask entry without altering its status."""
    def _upd(data: dict):
        for t in data["tasks"]:
            if t["id"] == task_id:
                t["output"] = (output or "")[:4000]
                return True, True
        return False, False

    with_queue_lock(_upd)
