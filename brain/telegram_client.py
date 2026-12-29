from pathlib import Path
import requests
from brain.config import OUTBOX_DIR, TG_API, TG_FILE_API, setup_logger

logger = setup_logger("telegram-client")


def tg_call(method: str, payload: dict) -> dict:
    clean_payload = {k: v for k, v in payload.items() if v is not None}
    resp = requests.post(f"{TG_API}/{method}", json=clean_payload, timeout=35)
    data = resp.json()
    if not data.get("ok"):
        logger.error(f"Errore API Telegram ({method}): code={data.get('error_code')}")
    return data


def send_typing(chat_id: int, thread_id: int | None = None) -> None:
    tg_call("sendChatAction", {
        "chat_id": chat_id,
        "message_thread_id": thread_id,
        "action": "typing",
    })


def send_message(
    chat_id: int,
    text: str,
    thread_id: int | None = None,
    reply_markup: dict | None = None,
    disable_notification: bool | None = None,
) -> dict:
    chunks = [text[i:i + 4000] for i in range(0, len(text), 4000)] or ["(Risposta vuota)"]
    last_res = {}
    for idx, chunk in enumerate(chunks):
        markup = reply_markup if idx == len(chunks) - 1 else None
        last_res = tg_call("sendMessage", {
            "chat_id": chat_id,
            "message_thread_id": thread_id,
            "text": chunk,
            "reply_markup": markup,
            "disable_notification": disable_notification,
            "link_preview_options": {"is_disabled": True},
        })
    return last_res


def send_document_file(chat_id: int, file_path: Path, thread_id: int | None = None) -> None:
    form_data: dict[str, str] = {"chat_id": str(chat_id)}
    if thread_id is not None:
        form_data["message_thread_id"] = str(thread_id)
    with open(file_path, "rb") as fh:
        resp = requests.post(
            f"{TG_API}/sendDocument",
            data=form_data,
            files={"document": (file_path.name, fh)},
            timeout=60,
        )
    data = resp.json()
    if not data.get("ok"):
        logger.error(f"Errore invio documento Telegram: code={data.get('error_code')}")


def flush_outbox_files(chat_id: int, thread_id: int | None = None) -> None:
    if not OUTBOX_DIR.exists():
        return
    for fpath in sorted(OUTBOX_DIR.iterdir()):
        if fpath.is_file():
            try:
                send_document_file(chat_id, fpath, thread_id=thread_id)
            finally:
                fpath.unlink(missing_ok=True)


def clear_outbox_files() -> None:
    if not OUTBOX_DIR.exists():
        return
    for fpath in OUTBOX_DIR.iterdir():
        if fpath.is_file():
            fpath.unlink(missing_ok=True)


def download_telegram_file_to_ram(file_id: str) -> bytes:
    info = tg_call("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    resp = requests.get(f"{TG_FILE_API}/{file_path}", timeout=60)
    resp.raise_for_status()
    return resp.content
